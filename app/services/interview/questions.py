"""Resume analysis and grounded, deduplicated interview questions."""

from difflib import SequenceMatcher
import json
import re

from app.schemas.interview import InterviewProfile, QuestionDraft

DIFFICULTY = {"basic": 0, "medium": 1, "advanced": 2}


def analyze_resume(model, *, role, jd, resume, deadline):
    return model.extract(
        InterviewProfile,
        "为模拟面试提炼岗位要求、技术栈和项目经历。区分团队成果与个人贡献，根据简历原文提取项目难点。"
        "没有明确证据的贡献和难点填写空字符串。JD 缺失时，role_requirements 留空。",
        json.dumps({"role": role, "jd": jd, "resume": resume}, ensure_ascii=False),
        deadline=deadline, sensitive=True,
    ).model_dump()


def retrieval_query(role, jd, profile):
    projects = " ".join(" ".join([item["title"], *item["technologies"]]) for item in profile["projects"])
    return " ".join([role, *profile["technical_focus"], projects, *profile["role_requirements"], jd[:700]])[:2200]


def key(prompt):
    return re.sub(r"[\W_]+", "", prompt.casefold())


def select_questions(draft, candidates, count, interview_type):
    unique, keys = [], []
    for item in draft.questions:
        if interview_type != "mixed" and item.kind != interview_type:
            continue
        normalized = key(item.prompt)
        if not normalized or any(SequenceMatcher(None, normalized, previous).ratio() >= 0.86 for previous in keys):
            continue
        keys.append(normalized)
        source = candidates.get(item.source_id)
        unique.append({**item.model_dump(), "source": "RAG" if source else "LLM", "citation": source})
    chosen = []
    for predicate in (lambda item: item["source"] == "RAG",
                      lambda item: item["kind"] == "project" and item["source"] == "LLM",
                      lambda item: item["source"] == "LLM"):
        if len(chosen) == count:
            break
        if not any(predicate(item) for item in chosen):
            candidate = next((item for item in unique if predicate(item)), None)
            if candidate:
                chosen.append(candidate)
    while len(chosen) < count:
        remaining = [item for item in unique if item not in chosen]
        if not remaining:
            break
        seen_difficulty = {item["difficulty"] for item in chosen}
        chosen.append(next((item for item in remaining if item["difficulty"] not in seen_difficulty), remaining[0]))
    return sorted(chosen, key=lambda item: DIFFICULTY[item["difficulty"]])


def generate_questions(model, *, role, jd, interview_type, profile, retrieved, count, deadline):
    candidates = {item["id"]: item for item in retrieved}
    selected = []

    def validate(draft):
        nonlocal selected
        if any(item.source_id is not None and item.source_id not in candidates for item in draft.questions):
            raise ValueError("A cited question must reference a retrieved source.")
        selected = select_questions(draft, candidates, count, interview_type)
        if len(selected) != count:
            raise ValueError("Return enough distinct questions matching the interview type.")

    model.extract(
        QuestionDraft,
        f"生成至少 {count} 道彼此不同的中文面试题，最多 {min(count + 2, 10)} 道。"
        "从基础到进阶，平衡难度。优先考察技术选型、架构设计、故障处理和工程取舍。混合类型应兼顾技术题和项目题。"
        "优先出适合目标岗位的题库题，只有问题确实基于该段原文时才填 source_id。"
        "同时根据简历实际项目生成个性化题，source_id 填 null，询问实现细节、难点和个人贡献，避免假定简历中不存在的事实。"
        "为每题提供可核对的参考答案、关键知识点和评分标准。项目题参考答案说明优秀回答应包含的证据，避免编造候选人经历。",
        json.dumps({"role": role, "jd": jd, "type": interview_type, "profile": profile, "sources": retrieved}, ensure_ascii=False),
        deadline=deadline, validate=validate, max_tokens=10000, generative=True, sensitive=True,
    )
    return selected
