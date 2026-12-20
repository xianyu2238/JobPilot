"""Career Agent for saved profiles, resume advice, and learning plans."""

import json

from app.agents.advice_tools import make_advice_tools
from app.agents.specialist import ToolAgent
from app.agents.tools import make_read_resume
from app.core.errors import AppError
from app.repositories.memory import MemoryRepository
from app.schemas.interview import InterviewLearningPlan
from app.services.resume_service import ResumeService


class CareerAgent(ToolAgent):
    def __init__(self, store, model, resume_id, revision, *, get_jobs, jd_context,
                 user_materials, deadline, get_job_detail=None, **execution):
        self.combine_advice = False
        tools = [make_read_resume(store, resume_id, revision)]
        if model is not None:
            tools.extend(make_advice_tools(
                store, model, resume_id, revision, get_jobs=get_jobs, jd_context=jd_context,
                user_materials=user_materials, deadline=deadline, combine_advice=lambda: self.combine_advice,
                get_job_detail=get_job_detail,
            ))
        super().__init__("career_agent", tools, **execution)

    def set_advice_batch(self, calls):
        resume = [call for call in calls if call["name"] == "suggest_resume_changes"]
        learning = [call for call in calls if call["name"] == "create_learning_plan"]
        self.combine_advice = (
            len(resume) == len(learning) == 1
            and resume[0]["args"] == learning[0]["args"]
            and resume[0].get("depends_on") == learning[0].get("depends_on")
        )

    @staticmethod
    def prepare_resume(settings, model, repository, ocr, content, filename, recognition_mode,
                       *, expected_revision=None, save_text_only=False):
        if not hasattr(repository, "save_upload"):
            return ResumeService(settings, model, repository, ocr).upload(content, filename, recognition_mode)

        temporary = MemoryRepository()
        service = ResumeService(settings, model, temporary, ocr)
        parsed = service.upload(content, filename, recognition_mode)
        if not save_text_only:
            try:
                parsed = service.structure(parsed.resume_id, parsed.revision)
            except AppError as exc:
                raise AppError(exc.status, "RESUME_STRUCTURE_FAILED", exc.message + " 原有资料已保留；也可选择仅保存识别原文后手动填写。") from None
        record = temporary.get(parsed.resume_id, "resume")
        return repository.save_upload(record, expected_revision)

    @staticmethod
    def plan_from_interview(model, report, *, deadline):
        payload = {key: report[key] for key in ("role", "score", "dimensions", "weak_points", "next_steps", "review_questions")}
        return model.extract(
            InterviewLearningPlan,
            "作为求职学习顾问，根据岗位和本场已评估的薄弱点设计按优先级排序的学习计划。"
            "每项包含学习主题、具体练习和可验收成果。空分数表示没有评估该能力。",
            json.dumps(payload, ensure_ascii=False), deadline=deadline, generative=True, sensitive=True,
        )
