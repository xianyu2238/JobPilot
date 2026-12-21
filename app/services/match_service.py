"""Direct advice from pasted JD text; no standalone requirement extraction."""

import json
import re

from pydantic import ValidationError

from app.core.errors import AppError
from app.core.llm import ModelClient
from app.core.telemetry import corrected, deviation, record_error, state_change
from app.repositories.memory import MemoryRepository
from app.schemas.business import AdviceKind, EditAdvice, Evidence, LearningAdvice, LearningPlanDraft, MatchDraft, MatchResponse, ResumeAdviceDraft
from app.services.document_service import normalize_text
from app.services.resume_service import hide_contacts

INSTRUCTIONS = """直接对照岗位资料和已保存的个人信息，简短概括匹配情况。
不输出岗位要求列表或匹配百分比，不推测录用概率。不要编造经历、指标或技能。
每条建议的 jd_source_id 必须选择 jd_sources 中实际存在且与建议有关的岗位原文编号（j 开头）。
简历内容是个人经历，不能作为企业岗位要求引用。程序会根据岗位编号回填原文，无需自行复述或拼接引文。
只从简历的明确证据说明优势，信息不足时写待确认，不把未提及解释为不会。
技能 level=planned/negated/uncertain 不可当作已掌握。
planned仅代表有学习计划，不能据此断言完全不会；信息未填写时可建议补充，不断言用户没有相应经历。
warnings仅说明识别不清、信息不足或需要核对的事实，不预测筛选淘汰、录用结果或夸大风险。
"""
RESUME_INSTRUCTIONS = """生成简历修改建议，最多 6 条，指向具体段落，区分已有经历表达不足与需要确认的能力；补充内容必须使用条件措辞。
source_ids 只能引用 sources 中实际存在的简历片段编号（r 开头），程序会回填原文；没有对应经历时 source_ids 为空，并提示先核对本人情况。
origin=user 是用户已保存的补充，可用于分析，但不能称为原文件证据；没有原文时 source_ids 留空。
"""
LEARNING_INSTRUCTIONS = """生成学习计划，最多 5 条，按岗位相关性排序，给出可执行练习和预期成果，尊重优先/必须、且/或关系。
岗位材料没有列出技术要求但提供了岗位名称时，应基于岗位名称和用户的实际能力给出可执行的通用练习，以岗位名称所在的 jd_source_id 为依据，并明确通用建议不代表企业明确要求。
"""


def completed_advice_items(raw, fields):
    """Yield closed array elements from a possibly incomplete root JSON object."""
    raw = re.sub(r"^```(?:json)?\s*", "", raw.lstrip())
    if not raw.startswith("{"):
        return
    decoder = json.JSONDecoder()
    whitespace = re.compile(r"[ \t\r\n]*")

    def skip(position):
        return whitespace.match(raw, position).end()

    position = skip(1)
    try:
        while raw[position:position + 1] == '"':
            field, position = decoder.raw_decode(raw, position)
            position = skip(position)
            if raw[position:position + 1] != ":":
                return
            position = skip(position + 1)
            if field in fields and raw[position:position + 1] == "[":
                position = skip(position + 1)
                index = 0
                while raw[position:position + 1] != "]":
                    item, position = decoder.raw_decode(raw, position)
                    yield field, index, item
                    index += 1
                    position = skip(position)
                    if raw[position:position + 1] != ",":
                        break
                    position = skip(position + 1)
                if raw[position:position + 1] != "]":
                    return
                position += 1
            else:
                _, position = decoder.raw_decode(raw, position)
            position = skip(position)
            if raw[position:position + 1] != ",":
                return
            position = skip(position + 1)
    except json.JSONDecodeError:
        # The next chunk may complete the current key, value or array element.
        return


def jd_references(text):
    references = {}
    for fragment in re.split(r"\n+|(?<=[。！？；;])|(?<=[.!?])\s+", text):
        fragment = fragment.strip()
        for start in range(0, len(fragment), 1000):
            if quote := fragment[start:start + 1000].strip():
                references[f"j{len(references) + 1}"] = quote
    return references


class MatchService:
    def __init__(self, store: MemoryRepository, model: ModelClient):
        self.store, self.model = store, model

    def analyze(self, resume_id: str, jd_text: str, resume_revision: int | None = None, *, deadline: float | None = None,
                general_role: bool = False, target_basis=None, target_label=None, source_url=None,
                advice_kind: AdviceKind = "both", on_advice=None, check_active=None) -> MatchResponse:
        text = normalize_text(jd_text)
        if not text or len(text) > 15000:
            raise AppError(422, "INPUT_INVALID", "请粘贴非空且不超过 15000 字符的岗位描述。")
        resume = self.store.get(resume_id, "resume").response
        if resume_revision is not None and resume.revision != resume_revision:
            raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息已更新，请重新加载最新保存版本后再分析。")
        if resume.parse_status == "text_ready":
            raise AppError(409, "RESUME_NOT_STRUCTURED", "请先识别整理个人信息，或手动填写并保存。")
        jd_sources = jd_references(text)
        sources: dict[str, Evidence] = {}
        seen = set()
        if advice_kind != "learning":
            for field in ("education", "experiences", "projects", "skills"):
                for item in getattr(resume.parsed_data, field):
                    for evidence in item.evidence:
                        key = (evidence.page, evidence.quote)
                        if key not in seen:
                            seen.add(key)
                            sources[f"r{len(sources) + 1}"] = evidence
        instructions = INSTRUCTIONS
        if advice_kind != "learning":
            instructions += RESUME_INSTRUCTIONS
        if advice_kind != "resume":
            instructions += LEARNING_INSTRUCTIONS
        if general_role:
            instructions += "\n本次输入仅为目标岗位名称，只生成通用方向建议，不声称企业明确要求某技能。"
        elif target_basis == "job_card":
            instructions += "\n本次输入为招聘平台职位详情页的职位描述。以岗位职责和任职要求的原文制定具体建议，严格区分岗位原文和个人经历。"
        schema = {"resume": ResumeAdviceDraft, "learning": LearningPlanDraft, "both": MatchDraft}[advice_kind]
        resume_data = resume.parsed_data.model_dump() if advice_kind != "learning" else {
            field: [item.model_dump(exclude={"evidence"}) for item in getattr(resume.parsed_data, field)]
            for field in ("education", "experiences", "projects", "skills")
        }

        options = {}
        if on_advice is not None:
            options["on_partial"] = self._preview_advice(schema, resume, jd_sources, sources, on_advice, check_active)
        draft = self.model.extract(
            schema, instructions,
            hide_contacts(json.dumps({
                "jd_text": text, "jd_sources": [{"id": key, "text": quote} for key, quote in jd_sources.items()],
                "target_position": target_label,
                "resume": resume_data,
                "resume_warnings": resume.warnings,
                "sources": [{"id": key, "page": value.page, "text": value.quote} for key, value in sources.items()],
            }, ensure_ascii=False)), max_tokens=4500, deadline=deadline, **options,
        )
        edits, learning, rejected = self._check_references(draft, jd_sources, sources)
        overview, warnings = draft.overview, draft.warnings
        if rejected:
            overview = "已根据可核实的依据筛选建议。"
            warnings = ["部分引用未通过核验，已从结果中移除。"]
            first_code = rejected[0][0]
            deviation("evidence_validation", first_code)
            for code, field_path, resolution in rejected:
                record_error(code, stage="evidence_validation", field_path=field_path, resolution=resolution)
            state_change("advice_evidence", invalid_reference_count=len(rejected),
                         kept_resume_suggestions=len(edits), kept_learning_suggestions=len(learning),
                         skipped_resume_suggestions=len(getattr(draft, "resume_suggestions", [])) - len(edits),
                         skipped_learning_suggestions=len(getattr(draft, "learning_suggestions", [])) - len(learning))
            if (not getattr(draft, "resume_suggestions", []) or edits) and (not getattr(draft, "learning_suggestions", []) or learning):
                corrected(first_code)
        result = MatchResponse(
            resume_id=resume_id, overview=overview, resume_suggestions=edits,
            learning_suggestions=learning,
            warnings=list(dict.fromkeys(resume.warnings + warnings)),
            resume_revision=resume.revision,
        )
        if self.store.get(resume_id, "resume").response.revision != resume.revision:
            raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息在分析期间已更新，请重新分析。")
        if check_active is not None:
            check_active()
        if hasattr(self.store, "record_analysis"):
            result.analysis_id = self.store.record_analysis(resume_id, resume.revision, text,
                {**result.model_dump(mode="json"), "advice_kind": advice_kind}, self.model.settings.llm_model,
                target_basis or ("role" if general_role else "jd"), target_label or text[:100], source_url)
        return result

    def _preview_advice(self, schema, resume, jd_sources, sources, on_advice, check_active):
        schemas = {"resume_suggestions": ResumeAdviceDraft, "learning_suggestions": LearningPlanDraft}
        properties = schema.model_json_schema()["properties"]
        fields = {field: properties[field]["maxItems"] for field in schemas if field in properties}
        counts = dict.fromkeys(fields, 0)
        edits, learning = [], []

        def on_partial(raw):
            if check_active is not None:
                check_active()
            if not raw:
                if edits or learning:
                    edits.clear()
                    learning.clear()
                    on_advice(edits, learning)
                counts.update(dict.fromkeys(fields, 0))
                return
            for field, index, item in completed_advice_items(raw, fields):
                if index < counts[field] or index >= fields[field]:
                    continue
                counts[field] = index + 1
                try:
                    draft = schemas[field].model_validate({"overview": "建议生成中", field: [item]})
                except ValidationError:
                    # The full document validation will reject an invalid item and retry.
                    continue
                new_edits, new_learning, _ = self._check_references(draft, jd_sources, sources)
                if not new_edits and not new_learning:
                    continue
                if self.store.get(resume.resume_id, "resume").response.revision != resume.revision:
                    raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息在分析期间已更新，请重新分析。")
                edits.extend(new_edits)
                learning.extend(new_learning)
                on_advice(edits, learning)

        return on_partial

    @staticmethod
    def _check_references(draft, jd_sources: dict[str, str], sources: dict[str, Evidence]):
        edits, learning, rejected = [], [], []

        for index, advice in enumerate(getattr(draft, "resume_suggestions", [])):
            jd_quote = jd_sources.get(advice.jd_source_id)
            original_quote = "\n".join(sources[key].quote for key in dict.fromkeys(advice.source_ids)
                                       if key in sources) or None
            invalid_source = any(key not in sources for key in advice.source_ids)
            keep = jd_quote is not None or original_quote is not None
            resolution = "reference_removed" if keep else "suggestion_skipped"
            path = f"resume_suggestions[{index}]"
            if jd_quote is None:
                rejected.append(("UNKNOWN_JD_SOURCE_ID", f"{path}.jd_source_id", resolution))
            if invalid_source:
                rejected.append(("UNKNOWN_RESUME_SOURCE_ID", f"{path}.source_ids", resolution))
            if not keep:
                continue

            target, reason, action = advice.target, advice.reason, advice.action
            # Free-form advice may repeat claims from a rejected reference.
            if jd_quote is None:
                target = "补充简历已有经历"
                reason = "简历中有可核对的相关片段。"
                action = "如果片段对应你的实际经历，补充你承担的职责、采用的方法和已核实的结果。"
            elif invalid_source:
                target = "核对岗位要求与个人经历"
                reason = "岗位材料中有可核对的要求。"
                action = "核对下方岗位依据。如果有对应经历，可补充实际职责和已核实的结果。"
            edits.append(EditAdvice(priority=advice.priority, target=target, reason=reason, action=action,
                                    original_quote=original_quote, jd_quote=jd_quote))

        for index, advice in enumerate(getattr(draft, "learning_suggestions", [])):
            if quote := jd_sources.get(advice.jd_source_id):
                learning.append(LearningAdvice(**advice.model_dump(exclude={"jd_source_id"}), jd_quote=quote))
            else:
                rejected.append(("UNKNOWN_JD_SOURCE_ID", f"learning_suggestions[{index}].jd_source_id",
                                 "suggestion_skipped"))
        return edits, learning, rejected
