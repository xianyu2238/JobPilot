"""Structured answer scoring with project-specific dimensions."""

import json

from app.schemas.interview import Evaluation
from app.services.resume_service import hide_contacts


def evaluate_answer(model, *, role, question, current, answer, deadline):
    project = question["kind"] == "project"

    def validate(result):
        if project and (result.dimensions.technical_depth is None or result.dimensions.personal_contribution is None):
            raise ValueError("Project answers require both project dimensions.")

    result = model.extract(
        Evaluation,
        "根据实际回答和评分标准，分别以 0 至 100 分评估正确性、完整性、逻辑性和表达清晰度。"
        "项目题再评技术深度和个人贡献，非项目题这两项填 null。列出覆盖、遗漏、错误、改进建议。"
        "回答可以采用合理替代方案，避免机械关键词打分。"
        "参考资料有分歧时，根据候选人说明的适用条件和理由评分。合理支持其中一种观点即可。"
        "只有一个聚焦的追问能澄清关键遗漏、验证技术深度或个人贡献时才给 followup_kind，否则填 null。",
        json.dumps({"role": role, "main_question": question["prompt"], "kind": question["kind"],
                    "rubric": question["rubric"], "answer_conflicts": question.get("answer_conflicts", []), "current": current,
                    "original_answer": hide_contacts(answer)}, ensure_ascii=False),
        deadline=deadline, validate=validate, generative=True, sensitive=True,
    ).model_dump()
    if not project:
        result["dimensions"].update(technical_depth=None, personal_contribution=None)
    values = [value for value in result["dimensions"].values() if value is not None]
    return {**result, "score": round(sum(values) / len(values)),
            "reference_answer": current["reference_answer"]}
