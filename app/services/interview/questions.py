"""Resume analysis and grounded, deduplicated interview questions."""

from difflib import SequenceMatcher
import json
import re

from app.schemas.interview import AnswerFusion, InterviewProfile, QuestionDraft

DIFFICULTY = {"basic": 0, "medium": 1, "advanced": 2}


def question_counts(interview_type, count):
    if interview_type == "technical":
        technical = count
    elif interview_type == "project":
        technical = 0
    else:
        technical = (count + 1) // 2
    return technical, count - technical


def analyze_resume(model, *, role, jd, resume, technical_count, deadline):
    def validate(profile):
        topics = profile.retrieval_topics
        if len(topics) != technical_count or len({key(topic.name) for topic in topics}) != technical_count:
            raise ValueError(f"Return exactly {technical_count} distinct technical topics.")

    return model.extract(
        InterviewProfile,
        "为模拟面试提炼岗位要求、技术栈和项目经历。区分团队成果与个人贡献，根据简历原文提取项目难点。"
        "没有明确证据的贡献和难点填写空字符串。JD 缺失时，role_requirements 留空。"
        f"根据 JD 和简历中的技术关键词规划恰好 {technical_count} 个不同的基础知识检索主题，"
        "填写 retrieval_topics，每个主题包含一个明确的技术方向和检索关键词，优先覆盖 JD 核心要求，"
        "同类技术可以拆成不同的原理或机制，但不要虚构候选人经历，也不要生成同义重复主题。"
        "technical_topic_count 为 0 时返回空 retrieval_topics。",
        json.dumps({"role": role, "jd": jd, "resume": resume, "technical_topic_count": technical_count},
                   ensure_ascii=False),
        deadline=deadline, sensitive=True, validate=validate,
    ).model_dump()


def retrieval_queries(profile):
    return [
        {"topic_number": number, "name": topic["name"],
         "query": " ".join(dict.fromkeys([topic["name"], *topic["keywords"]]))}
        for number, topic in enumerate(profile.get("retrieval_topics", []), 1)
    ]


def key(prompt):
    return re.sub(r"[\W_]+", "", prompt.casefold())


def group_questions(draft, interview_type):
    related = {}
    for group in draft.related_answers:
        if len(set(group)) != len(group) or any(number > len(draft.questions) or number in related for number in group):
            raise ValueError("Related answer groups must contain valid, distinct question numbers.")
        if len({(draft.questions[number - 1].kind, draft.questions[number - 1].topic_number) for number in group}) != 1:
            raise ValueError("Only questions of the same type and topic can share an answer.")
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
                          and first.topic_number == item.topic_number
                          and SequenceMatcher(None, normalized, key(first.prompt)).ratio() >= 0.86), None)
        if group is None:
            group = {}
            groups.append(group)
        group[number] = item
    return groups


def question_candidates(draft, candidates, interview_type):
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
    return unique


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


def generate_technical_questions(model, *, role, jd, profile, retrieved, deadline):
    topics = retrieval_queries(profile)
    candidates = {item["id"]: item for item in retrieved}
    sources_by_topic = {
        topic["topic_number"]: [item for item in retrieved if item["topic_number"] == topic["topic_number"]]
        for topic in topics
    }
    selected = []

    def validate(draft):
        nonlocal selected
        for item in draft.questions:
            if item.kind != "technical" or item.topic_number not in sources_by_topic:
                raise ValueError("Technical questions must cite a valid planned topic.")
            if item.source_id is not None and (
                item.source_id not in candidates or candidates[item.source_id]["topic_number"] != item.topic_number
            ):
                raise ValueError("A cited question must reference a retrieved source from its own topic.")
        unique = question_candidates(draft, candidates, "technical")
        selected = []
        for topic in topics:
            number = topic["topic_number"]
            matching = [pair for pair in unique if pair[0]["topic_number"] == number]
            grounded = next((pair for pair in matching if pair[0]["source"] == "RAG"), None)
            if not matching or (any(source.get("relevance_score") is not None for source in sources_by_topic[number])
                                and grounded is None):
                raise ValueError("Return a grounded technical question for each topic with relevant evidence.")
            selected.append(grounded or matching[0])
            selected[-1][0]["topic_name"] = topic["name"]
        if len({key(question["prompt"]) for question, _ in selected}) != len(topics):
            raise ValueError("Each topic needs a distinct technical question.")

    model.extract(
        QuestionDraft,
        f"为每个检索主题生成一道不同的基础知识面试题，共 {len(topics)} 道主问题。"
        "所有题目的 kind=technical，topic_number 必须对应输入主题编号。"
        "有相关题库资料时优先直接基于该主题的资料出题并填写对应 source_id，"
        "没有相关资料时可以结合该主题的通用技术知识出题，此时 source_id 填 null。"
        "着重考察概念、原理、机制及技术应用，避免针对候选人项目经历出题，难度从基础到进阶。"
        f"如同一主题存在同义题或互补答案，可额外生成候选，总共最多 {min(len(topics) + 2, 10)} 道，"
        "通过 related_answers 标记同一主题内适合合并的候选题编号。"
        "每题提供可核对的参考答案、关键知识点和评分标准。",
        json.dumps({"role": role, "jd": jd, "topics": [
            {**topic, "sources": sources_by_topic[topic["topic_number"]]} for topic in topics
        ]}, ensure_ascii=False),
        deadline=deadline, validate=validate, max_tokens=10000, generative=True, sensitive=True,
    )
    fuse_answers(model, selected, candidates, deadline)
    return [question for question, _ in selected]


def generate_project_questions(model, *, role, jd, resume, profile, count, deadline):
    selected = []

    def validate(draft):
        nonlocal selected
        if any(item.kind != "project" or item.source_id is not None or item.topic_number is not None
               for item in draft.questions):
            raise ValueError("Project questions must come from resume experience, without question-bank sources.")
        unique = question_candidates(draft, {}, "project")
        if len(unique) < count:
            raise ValueError("Return enough distinct project questions.")
        selected = unique[:count]

    model.extract(
        QuestionDraft,
        f"根据候选人简历中的项目和经历生成 {count} 道不同的项目面试题，"
        f"最多生成 {min(count + 2, 10)} 道候选题。所有题目 kind=project，source_id 和 topic_number 均填 null。"
        "结合目标岗位，深入考察项目实际实现、技术选型、问题解决、难点及个人贡献。"
        "不同问题应考察不同实现细节；参考答案说明优秀回答应包含的真实证据和评分标准。"
        "不得假定候选人使用过简历中没有依据的技术，也不得编造项目事实。"
        "如果项目材料有限，围绕已有经历提问或请候选人解释实际取舍。",
        json.dumps({"role": role, "jd": jd, "resume": resume, "projects": profile["projects"],
                    "technical_focus": profile["technical_focus"], "count": count}, ensure_ascii=False),
        deadline=deadline, validate=validate, max_tokens=10000, generative=True, sensitive=True,
    )
    fuse_answers(model, selected, {}, deadline)
    return [question for question, _ in selected]


def generate_questions(model, *, role, jd, interview_type, resume, profile, retrieved, count, deadline):
    technical, project = question_counts(interview_type, count)
    questions = []
    if technical:
        questions.extend(generate_technical_questions(
            model, role=role, jd=jd, profile=profile, retrieved=retrieved, deadline=deadline,
        ))
    if project:
        questions.extend(generate_project_questions(
            model, role=role, jd=jd, resume=resume, profile=profile, count=project, deadline=deadline,
        ))
    return sorted(questions, key=lambda question: DIFFICULTY[question["difficulty"]])
