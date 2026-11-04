"""Real-model advice smoke check using a synthetic, automatically saved profile."""

import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.graph import chat
from app.core.agent_model import AgentModel
from app.core.config import Settings
from app.core.llm import ModelClient
from app.repositories.agent_memory import AgentMemory
from app.repositories.memory import MemoryRepository, ResumeRecord
from app.schemas.agent import AgentInput
from app.schemas.business import ParsedResume, ResumeItem, ResumeResponse, Skill


async def main():
    settings = Settings()
    store, sessions = MemoryRepository(), AgentMemory(3, 600)
    resume = ResumeResponse(resume_id="", filename="synthetic-profile.pdf", pages=[], warnings=[],
        parsed_data=ParsedResume(
            projects=[ResumeItem(title="任务管理接口", description="使用Python和FastAPI实现任务创建与查询接口，编写pytest测试。", origin="user")],
            skills=[Skill(name="Python", level="applied", origin="user"), Skill(name="SQL", level="planned", origin="user")],
        ))
    resume_id = store.add("resume", ResumeRecord(resume, []))
    result = await chat(AgentInput(
        message="针对Python后端工程师这个通用岗位方向，请分别调用工具给我简历修改建议和学习计划。没有具体企业JD，不需要搜索招聘网站。",
        resume_id=resume_id, resume_revision=1,
    ), settings, AgentModel(settings), store, sessions, analysis_model=ModelClient(settings))
    kinds = {item.kind for item in result.advice_results}
    print(json.dumps({"model": settings.llm_model, "advice_kinds": sorted(kinds),
                      "tool_steps": [step.model_dump() for step in result.tool_steps],
                      "results": [{"kind": item.kind, "basis": item.basis,
                                   "resume_suggestions": len(item.resume_suggestions),
                                   "learning_tasks": len(item.learning_suggestions),
                                   "warnings": item.warnings} for item in result.advice_results]}, ensure_ascii=True))
    assert kinds == {"resume", "learning"}, "Expected both advice tools to succeed"
    assert all(item.basis == "role" for item in result.advice_results)
    assert store.get(resume_id, "resume").response.confirmed is False


if __name__ == "__main__":
    asyncio.run(main())
