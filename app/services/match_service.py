"""Direct advice from pasted JD text; no standalone requirement extraction."""

import json

from app.core.errors import AppError
from app.core.llm import ModelClient
from app.core.telemetry import corrected, deviation, record_error, state_change
from app.repositories.memory import MemoryRepository
from app.schemas.business import EditAdvice, Evidence, MatchDraft, MatchResponse
from app.services.document_service import compact, normalize_text
from app.services.resume_service import hide_contacts

INSTRUCTIONS = """直接对照用户提供的 JD 和已保存的个人信息，简短概括匹配程度，重点给出简历修改建议和学习任务。
不输出岗位要求列表或匹配百分比，不推测录用概率。不要编造经历、指标或技能。
修改建议应指向具体段落，区分已有经历表达不足与需要确认的能力；补充内容必须使用条件措辞。
学习任务按岗位相关性排序，给出可执行练习和预期成果，尊重优先/必须、且/或关系。
每条建议的 jd_quote 必须是输入 JD 的连续原文。source_ids 引用给定简历片段编号，
程序会回填原文；没有对应经历时 source_ids 为空，并明确提示先核对本人情况。
只从简历的明确证据说明优势，信息不足时写待确认，不把未提及解释为不会。
技能 level=planned/negated/uncertain 不可当作已掌握。修改建议最多 6 条，学习任务最多 5 条。
planned仅代表有学习计划，不能据此断言完全不会；信息未填写时可建议补充，不断言用户没有相应经历。
warnings仅说明识别不清、信息不足或需要核对的事实，不预测筛选淘汰、录用结果或夸大风险。
origin=user 是用户已保存的补充，可用于分析，但不能称为原文件证据；没有原文时 source_ids 留空。
"""


class MatchService:
    def __init__(self, store: MemoryRepository, model: ModelClient):
        self.store, self.model = store, model

    def analyze(self, resume_id: str, jd_text: str, resume_revision: int | None = None, *, deadline: float | None = None, general_role: bool = False, target_basis=None, target_label=None, source_url=None) -> MatchResponse:
        text = normalize_text(jd_text)
        if not text or len(text) > 15000:
            raise AppError(422, "INPUT_INVALID", "请粘贴非空且不超过 15000 字符的岗位描述。")
        resume = self.store.get(resume_id, "resume").response
        if resume_revision is not None and resume.revision != resume_revision:
            raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息已更新，请重新加载最新保存版本后再分析。")
        if resume.parse_status == "text_ready":
            raise AppError(409, "RESUME_NOT_STRUCTURED", "请先识别整理个人信息，或手动填写并保存。")
        sources: dict[str, Evidence] = {}
        seen = set()
        for field in ("education", "experiences", "projects", "skills"):
            for item in getattr(resume.parsed_data, field):
                for evidence in item.evidence:
                    key = (evidence.page, evidence.quote)
                    if key not in seen:
                        seen.add(key)
                        sources[f"r{len(sources) + 1}"] = evidence

        draft = self.model.extract(
            MatchDraft, INSTRUCTIONS + ("\n本次输入仅为目标岗位名称。只能生成该方向的通用建议，不能声称企业明确要求某技能；jd_quote 只能引用目标方向原文，不编造JD。" if general_role else ""),
            hide_contacts(json.dumps({
                "jd_text": text, "resume": resume.parsed_data.model_dump(),
                "resume_warnings": resume.warnings,
                "sources": [{"id": key, "page": value.page, "text": value.quote} for key, value in sources.items()],
            }, ensure_ascii=False)), max_tokens=4500, deadline=deadline,
        )
        edits, learning, rejected = self._check_references(draft, text, sources)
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
                         skipped_resume_suggestions=len(draft.resume_suggestions) - len(edits),
                         skipped_learning_suggestions=len(draft.learning_suggestions) - len(learning))
            corrected(first_code)
        result = MatchResponse(
            resume_id=resume_id, overview=overview, resume_suggestions=edits,
            learning_suggestions=learning,
            warnings=list(dict.fromkeys(resume.warnings + warnings)),
            resume_revision=resume.revision,
        )
        if self.store.get(resume_id, "resume").response.revision != resume.revision:
            raise AppError(409, "RESUME_VERSION_CONFLICT", "个人信息在分析期间已更新，请重新分析。")
        if hasattr(self.store, "record_analysis"):
            result.analysis_id = self.store.record_analysis(resume_id, resume.revision, text,
                result.model_dump(mode="json"), self.model.settings.llm_model,
                target_basis or ("role" if general_role else "jd"), target_label or text[:100], source_url)
        return result

    @staticmethod
    def _check_references(draft: MatchDraft, text: str, sources: dict[str, Evidence]):
        jd = compact(text)
        edits, learning, rejected = [], [], []

        def supported(quote: str) -> bool:
            normalized = compact(quote)
            return bool(normalized and normalized in jd)

        for index, advice in enumerate(draft.resume_suggestions):
            jd_quote = advice.jd_quote if supported(advice.jd_quote) else None
            original_quote = "\n".join(sources[key].quote for key in dict.fromkeys(advice.source_ids)
                                       if key in sources) or None
            invalid_source = any(key not in sources for key in advice.source_ids)
            keep = jd_quote is not None or original_quote is not None
            resolution = "reference_removed" if keep else "suggestion_skipped"
            path = f"resume_suggestions[{index}]"
            if jd_quote is None:
                rejected.append(("UNSUPPORTED_JD_QUOTE", f"{path}.jd_quote", resolution))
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

        for index, advice in enumerate(draft.learning_suggestions):
            if supported(advice.jd_quote):
                learning.append(advice)
            else:
                rejected.append(("UNSUPPORTED_JD_QUOTE", f"learning_suggestions[{index}].jd_quote",
                                 "suggestion_skipped"))
        return edits, learning, rejected
