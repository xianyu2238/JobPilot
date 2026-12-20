"""Recognize explicit chat requests for an independent mock interview."""

import re

from app.agents.job_search_agent import number_value
from app.agents.planner import REFERENCE, supplied_jd
from app.schemas.interview import InterviewOffer

REQUEST = re.compile(
    r"(?:^|[，,。；;\s]|请|帮我|想|开始|来|安排|进行|做)"
    r"模拟(?:一场|一次|一下|个)?[ \t]*(?P<role>[^。\n，,！!？?：:]{0,150}?)面试(?:练习)?"
)
PRACTICE = re.compile(r"^(?:请|帮我|我想)?(?:开始|进行|来一次|做一次)面试练习[。！!]?$")


def interview_offer(body, previous_jobs):
    match = REQUEST.search(body.message)
    if not match and not PRACTICE.fullmatch(body.message.strip()):
        return None
    role = match["role"].strip(" ，,的") if match else ""
    jd = body.jd_text or supplied_jd(body.message)
    if reference := REFERENCE.search(body.message):
        index = number_value(reference[1])
        if 1 <= index <= len(previous_jobs):
            card = previous_jobs[index - 1]
            role = card["title"]
            jd = jd or "\n".join((card["title"], card.get("job_description") or card["requirements"]))
    topic = body.knowledge_scope.topic if body.knowledge_scope is not None else body.knowledge_topic
    return InterviewOffer(role=role[:160], jd_text=jd[:15000], topic=topic)
