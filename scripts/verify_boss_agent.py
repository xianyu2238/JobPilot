"""Real-model plus real-browser smoke check; blocked access is reported honestly."""

import asyncio
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.graph import chat
from app.core.agent_model import AgentModel
from app.core.config import Settings
from app.repositories.agent_memory import AgentMemory
from app.repositories.memory import MemoryRepository
from app.schemas.agent import AgentInput
from app.services.boss_service import BossJobService


async def main():
    settings = Settings()
    model, store = AgentModel(settings), MemoryRepository()
    sessions, boss = AgentMemory(3, 600), BossJobService(settings)
    clarification = await chat(AgentInput(message="我想了解一下后端工程师岗位薪资"), settings, model, store, sessions, boss)
    assert not clarification.tool_steps, "Missing city/type must be clarified before searching"
    result = await chat(AgentInput(message="上海，全职，后端工程师", session_id=clarification.session_id), settings, model, store, sessions, boss)
    assert any(step.tool == "search_boss_jobs" for step in result.tool_steps), "Expected dynamic BOSS tool selection"
    assert len(result.job_cards) <= 3
    print(json.dumps({"clarification": clarification.answer,
                      "status": "collected" if result.job_cards else "no_cards",
                      "answer": result.answer,
                      "tool_steps": [step.model_dump() for step in result.tool_steps],
                      "job_cards": [job.model_dump(mode="json") for job in result.job_cards]}, ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(main())
