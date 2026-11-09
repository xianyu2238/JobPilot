"""Explicitly create a synthetic demo account/profile/history; never call real models."""

import argparse
import getpass
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langchain_core.messages import AIMessage, HumanMessage
from pydantic import ValidationError

from app.core.config import Settings
from app.core.database import Database
from app.core.errors import AppError
from app.repositories.memory import ResumeRecord
from app.repositories.sql_resume import ResumeRepository
from app.repositories.sql_history import AgentSessions
from app.schemas.auth import RegisterInput
from app.schemas.business import ParsedResume, ResumeItem, ResumeResponse, Skill
from app.services.auth_service import AuthService


def main():
    parser = argparse.ArgumentParser(description="创建独立合成演示账户，已有邮箱不会覆盖")
    parser.add_argument("--email", default="demo@example.com")
    args = parser.parse_args()
    password = getpass.getpass("为演示账户设置密码（至少8字符，仅在本机输入）：")
    confirmation = getpass.getpass("再次输入密码：")
    if password != confirmation:
        print("密码不一致，未创建数据。")
        return 1
    try:
        body = RegisterInput(email=args.email, password=password, display_name="合成演示用户")
    except ValidationError:
        print("请输入有效邮箱及8–128字符的密码，未创建数据。")
        return 1
    settings = Settings()
    database = Database(settings)
    try:
        user = AuthService(database, settings).register(body)
        store = ResumeRepository(database, user.id, settings.data_directory)
        resume = store.save_upload(ResumeRecord(ResumeResponse(resume_id="", filename="合成演示资料", pages=[],
            warnings=["合成演示数据，不代表真实个人经历。"], parse_status="edited", parsed_data=ParsedResume(
                personal_info={"name": "演示候选人", "job_intention": "Python 后端实习"},
                projects=[ResumeItem(title="合成任务管理 API", description="使用 Python、FastAPI 实现任务创建与查询，编写 pytest 测试。", origin="user")],
                skills=[Skill(name="Python", level="applied", origin="user")],
            )), []))
        result = {"resume_id": resume.resume_id, "resume_revision": resume.revision,
            "overview": "合成演示：已有 Python 项目描述，可进一步说明实际职责。",
            "resume_suggestions": [{"priority": "高", "target": "项目经历", "reason": "需要明确个人贡献。",
                "action": "根据真实情况补充接口实现与测试职责。", "original_quote": None, "jd_quote": "Python"}],
            "learning_suggestions": [], "warnings": ["固定演示结果，未调用模型。"]}
        analysis_id = store.record_analysis(resume.resume_id, resume.revision, "Python 后端实习，熟悉接口开发与测试。",
            result, "synthetic-demo", "jd", "合成 Python 后端实习岗位", None)
        sessions = AgentSessions(database, user.id, 120)
        key, _, _ = sessions.begin(None, (resume.resume_id, resume.revision, (resume.revision, resume.parse_status), ""))
        sessions.finish(key, (resume.resume_id, resume.revision, (resume.revision, resume.parse_status), ""), [
            HumanMessage(content="我应该如何准备 Python 后端实习？"),
            AIMessage(content="这是合成演示对话：先整理项目职责，再围绕岗位要求安排练习。", additional_kwargs={"resume_backed": True, "analysis_id": analysis_id}),
        ])
        print("演示账户与合成资料已创建，可用刚设置的邮箱、密码登录。")
        return 0
    except AppError as exc:
        print(exc.code + ": " + exc.message)
        return 1
    finally:
        database.dispose()


if __name__ == "__main__":
    sys.exit(main())
