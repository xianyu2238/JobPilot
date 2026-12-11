"""Resume analysis and grounded, deduplicated interview questions."""

from difflib import SequenceMatcher
import json
import re

from app.schemas.interview import AnswerFusion, InterviewProfile, QuestionDraft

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


def group_questions(draft, interview_type):
    related = {}
    for group in draft.related_answers:
        if len(set(group)) != len(group) or any(number > len(draft.questions) or number in related for number in group):
            raise ValueError("Related answer groups must contain valid, distinct question numbers.")
        if len({draft.questions[number - 1].kind for number in group}) != 1:
            raise ValueError("Only questions of the same type can share an answer.")
        related.update(dict.fromkeys(group, min(group)))

    groups = []
    for number, item in enumerate(draft.questions, start=1):
        if interview_type != "mixed" and item.kind != interview_type:
            continue
        normalized = key(item.prompt)
        if not normalized:
            continue
        group = next((members for members in groups if number in related and any(
            related.get(member) == related[number] for member in members
        )), None)
        if group is None:
            group = next((members for members in groups if
                          (first := next(iter(members.values()))).kind == item.kind
                          and SequenceMatcher(None, normalized, key(first.prompt)).ratio() >= 0.86), None)
        if group is None:
            group = {}
            groups.append(group)
        group[number] = item
    return groups


def select_questions(draft, candidates, count, interview_type):
    unique = []
    for group in group_questions(draft, interview_type):
        question = next(iter(group.values())).model_dump()
        source_ids = list(dict.fromkeys(
            item.source_id for item in group.values() if item.source_id in candidates
        ))
        citations = [candidates[source_id] for source_id in source_ids]
        source = citations[0] if citations else None
        question.update(source_id=source_ids[0] if source_ids else None,
                        source="RAG" if source else "LLM", citation=source)
        if len(group) > 1:
            question["citations"] = citations
        unique.append((question, group))
    chosen = []
    for predicate in (lambda pair: pair[0]["source"] == "RAG",
                      lambda pair: pair[0]["kind"] == "project" and pair[0]["source"] == "LLM",
                      lambda pair: pair[0]["source"] == "LLM"):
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
        seen_difficulty = {question["difficulty"] for question, _ in chosen}
        chosen.append(next((pair for pair in remaining if pair[0]["difficulty"] not in seen_difficulty), remaining[0]))
    return sorted(chosen, key=lambda pair: DIFFICULTY[pair[0]["difficulty"]])


def citation_label(source):
    label = " · ".join([source["filename"], *source.get("section_path", [])])
    start, end = source.get("page_start"), source.get("page_end")
    if start:
        label += f" · 第 {start} 页" if not end or start == end else f" · 第 {start}–{end} 页"
    elif source.get("line_start"):
        label += f" · 第 {source['line_start']} 行"
    return label


def fuse_answers(model, selected, candidates, deadline):
    groups = {next(iter(group)): group for _, group in selected if len(group) > 1}
    if not groups:
        return

    def validate(result):
        numbers = [answer.question_number for answer in result.answers]
        if len(numbers) != len(groups) or set(numbers) != set(groups):
            raise ValueError("Return one fused answer for each requested question group.")
        for answer in result.answers:
            for conflict in answer.conflicts:
                positions = {position.question_number for position in conflict.positions}
                if len(positions) != len(conflict.positions) or not positions <= groups[answer.question_number].keys():
                    raise ValueError("Conflict positions must cite distinct questions in their own group.")

    result = model.extract(
        AnswerFusion,
        "融合每组围绕同一问题的参考答案。只使用组内答案与题库摘录，提炼核心知识点，合并同义信息，"
        "保留每份答案独有且与保留题干有关的有效信息。适用条件不同时分别写清楚。"
        "同一条件下存在冲突或无法确定能否调和时，把各方说法列在 conflicts 中，"
        "每一方使用对应的组内 question_number，reference_answer 只写无争议内容或提示参见分歧。"
        "同步更新 key_points 和 rubric。合理替代方案可以任选，冲突观点按适用条件和理由评分，不要求同时认同。"
        "每组返回一项，question_number 使用该组的保留题编号。不得编造事实、来源或条件。",
        json.dumps({"groups": [
            {"question_number": number, "questions": [
                {**item.model_dump(), "question_number": index, "citation": candidates.get(item.source_id)}
                for index, item in group.items()
            ]}
            for number, group in groups.items()
        ]}, ensure_ascii=False),
        deadline=deadline, generative=True, sensitive=True, validate=validate,
    )
    answers = {answer.question_number: answer for answer in result.answers}
    for question, group in selected:
        answer = answers.get(next(iter(group)))
        if answer is None:
            continue
        conflicts = []
        for conflict in answer.conflicts:
            positions = []
            for position in conflict.positions:
                source = candidates.get(group[position.question_number].source_id)
                origin = citation_label(source) if source else f"候选题 {position.question_number} 的模型答案"
                positions.append({**position.model_dump(), "source": origin})
            conflicts.append({"point": conflict.point, "positions": positions})
        reference = answer.reference_answer
        if conflicts:
            lines = ["存在分歧的知识点"]
            for conflict in conflicts:
                lines.append(conflict["point"])
                lines.extend(f'• {position["statement"]}（来源：{position["source"]}）'
                             for position in conflict["positions"])
            reference += "\n\n" + "\n".join(lines)
        question.update(reference_answer=reference, key_points=list(dict.fromkeys(answer.key_points)),
                        rubric=list(dict.fromkeys(answer.rubric)), answer_conflicts=conflicts)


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
        "若候选中有同义题或适合共用一道题的互补答案，用 related_answers 标出每组候选在 questions 中从 1 开始的编号，"
        "每个编号最多出现一次。只因技术主题相近、但考查目标不同的题不分到一组。"
        "为每题提供可核对的参考答案、关键知识点和评分标准。项目题参考答案说明优秀回答应包含的证据，避免编造候选人经历。",
        json.dumps({"role": role, "jd": jd, "type": interview_type, "profile": profile, "sources": retrieved}, ensure_ascii=False),
        deadline=deadline, validate=validate, max_tokens=10000, generative=True, sensitive=True,
    )
    fuse_answers(model, selected, candidates, deadline)
    return [question for question, _ in selected]
