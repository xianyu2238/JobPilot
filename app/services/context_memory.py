"""Select explicit session facts and bound the chat provider payload."""

import json
import re

from app.core.errors import AppError


FACT = re.compile(
    r"(?:^|[，。；,;\n])\s*(?P<field>求职城市|目标城市|城市|岗位方向|目标岗位|求职类型|技术方向)"
    r"\s*(?:改成|改为|定为|是|为|[:：])\s*(?P<value>[^，。；,;\n？！!?]{1,80})"
)
FACT_KEYS = {
    "求职城市": "city", "目标城市": "city", "城市": "city",
    "岗位方向": "keyword", "目标岗位": "keyword", "求职类型": "job_type", "技术方向": "skills",
}
CLEAR = re.compile(r"(?:不再限制|取消)(?:了)?(?:求职)?(城市|岗位方向|目标岗位|求职类型|技术方向)(?:限制)?")


def session_facts(previous, text):
    facts = dict(previous)
    events = sorted([*FACT.finditer(text), *CLEAR.finditer(text)], key=lambda match: match.start())
    for match in events:
        if match.re is CLEAR:
            facts[FACT_KEYS[match[1]]] = ""
            continue
        key, value = FACT_KEYS[match["field"]], match["value"].strip()
        if key == "job_type":
            value = {"实习": "internship", "全职": "fulltime"}.get(value)
        if value and "已隐藏" not in value:
            facts[key] = value[:30] if key == "city" else value
    return facts


def fit_chat_messages(messages, tools, limit):
    # Byte length provides a conservative estimate for byte-based tokenizers.
    def cost(value):
        return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())

    fixed = cost(tools) + 64
    weights = [cost(item) + 8 for item in messages]
    total = sum(weights) + fixed
    current = [index for index, item in enumerate(messages) if item["role"] == "user"]
    if not current or total <= limit:
        if total > limit:
            raise AppError(422, "AGENT_CONTEXT_TOO_LARGE", "必要上下文超过模型输入预算，请缩短岗位描述或本轮资料。")
        return messages, total, 0
    first = current[0]
    kept = messages[:first]
    dropped = 0
    for start, end in zip(current, current[1:]):
        if total <= limit:
            break
        total -= sum(weights[start:end])
        first = end
        dropped += 1
    if total > limit:
        raise AppError(422, "AGENT_CONTEXT_TOO_LARGE", "必要上下文超过模型输入预算，请缩短岗位描述或本轮资料。")
    return kept + messages[first:], total, dropped
