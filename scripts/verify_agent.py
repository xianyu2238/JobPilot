"""Opt-in real-model smoke check using synthetic resume data only."""

import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.graph import chat
from app.core.agent_model import AgentModel
from app.core.config import Settings
from app.repositories.agent_memory import AgentMemory
from app.repositories.memory import MemoryRepository, ResumeRecord
from app.schemas.agent import AgentInput
from app.schemas.business import ParsedResume, ResumeItem, ResumeResponse, Skill


async def main():
    settings = Settings()
    store = MemoryRepository()
    sessions = AgentMemory(3, 600)
    model = AgentModel(settings)
    resume = ResumeResponse(
        resume_id="", filename="synthetic-agent-check.pdf", pages=[], warnings=[], confirmed=True,
        parsed_data=ParsedResume(
            projects=[ResumeItem(title="合成任务管理 API", description="使用 Python 和 FastAPI 实现任务创建与查询接口，编写 pytest 测试。", origin="user")],
            skills=[Skill(name="Python", level="applied", origin="user"), Skill(name="Redis", level="planned", origin="user")],
        ),
    )
    resume_id = store.add("resume", ResumeRecord(resume, []))
    greeting = await chat(AgentInput(message="你好，介绍一下你能做什么。"), settings, model, store, sessions)
    assert greeting.answer and not greeting.tool_steps, "Greeting should not require a tool"
    summary = await chat(AgentInput(message="请先读取我的简历，再总结我的项目经历。", resume_id=resume_id, resume_revision=1), settings, model, store, sessions)
    assert summary.answer and any(step.tool == "read_resume" and step.status == "success" for step in summary.tool_steps), "Expected a successful resume read"
    followup = await chat(AgentInput(message="再读取技能部分，区分我已经使用过的技术和计划学习的技术。", resume_id=resume_id, resume_revision=1, session_id=summary.session_id), settings, model, store, sessions)
    print(json.dumps({"model": settings.llm_model, "greeting_without_tools": True,
                      "resume_read": True, "followup_read": any(step.status == "success" for step in followup.tool_steps),
                      "summary": summary.answer, "followup": followup.answer,
                      "followup_steps": [step.model_dump() for step in followup.tool_steps]}, ensure_ascii=True))
    assert followup.answer and any(step.status == "success" for step in followup.tool_steps), "Expected a tool-backed follow-up"
    assert "Redis" in followup.answer and "Docker" not in followup.answer and "Git" not in followup.answer, "Follow-up must use synthetic skill facts"


if __name__ == "__main__":
    asyncio.run(main())
