"""Generate a single next prompt from the latest assessment."""

import json

from app.schemas.interview import Followup
from app.services.resume_service import hide_contacts


def generate_followup(model, *, role, question, turns, kind, deadline):
    return model.extract(
        Followup,
        "根据指定追问类型生成一个短问题。围绕本题未验证的知识点、技术取舍或个人贡献，"
        "避免重复已有问题或泄露参考答案；同时返回参考答案及新的评价要点。",
        json.dumps({"role": role, "main_question": question["prompt"], "type": kind,
                    "turns": [{"prompt": item["prompt"], "answer": hide_contacts(item["answer"] or ""),
                               "missing": (item["evaluation"] or {}).get("missing", [])}
                              for item in turns]}, ensure_ascii=False),
        deadline=deadline, generative=True, sensitive=True,
    ).model_dump()
