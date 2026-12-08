"""Assemble the interview report and render its complete transcript to PDF."""

from collections import defaultdict
from datetime import datetime
from io import BytesIO
import json
from threading import Lock
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import pymupdf
from reportlab.lib import colors
from reportlab.lib.enums import TA_LEFT
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from app.schemas.interview import ReportNarrative

DIMENSIONS = {
    "correctness": "正确性", "completeness": "完整性", "logic": "逻辑性",
    "clarity": "表达清晰度", "technical_depth": "技术深度", "personal_contribution": "个人贡献",
}
MODES = {"simulation": "真实模拟", "practice": "辅导练习"}
TYPES = {"mixed": "综合", "technical": "技术", "project": "项目"}
FOLLOWUPS = {"supplement": "补充追问", "technical_depth": "技术深度追问", "project_experience": "项目经历追问"}
FONT = "JobPilotCJK"
_font_lock = Lock()


def mean(values):
    return round(sum(values) / len(values)) if values else None


def aggregate(turns):
    by_question = defaultdict(lambda: defaultdict(list))
    for turn in turns:
        if evaluation := turn["evaluation"]:
            dimension_scores = {key: score for key, score in evaluation["dimensions"].items() if score is not None}
            for key, score in {**dimension_scores, "score": evaluation["score"]}.items():
                by_question[turn["position"]][key].append(score)
    overall = {}
    for key in (*DIMENSIONS, "score"):
        values = [mean(item[key]) for item in by_question.values() if key in item]
        overall[key] = mean(values)
    return overall


def assemble_report(model, state, *, deadline):
    turns = state.get("turns", [])
    evaluations = [
        {"question": turn["prompt"], **turn["evaluation"]}
        for turn in turns if turn["evaluation"]
    ]
    totals = aggregate(turns)
    if evaluations:
        narrative = model.extract(
            ReportNarrative,
            "为候选人整理面试综合反馈。仅依据给定逐题评价归纳优势、薄弱点和优先复习计划。"
            "区分已评估与未作答内容，不为未评估能力下结论。推荐可直接练习的面试题。",
            json.dumps({"role": state["role"], "scores": totals,
                        "evaluations": [{key: value for key, value in item.items() if key != "reference_answer"}
                                        for item in evaluations]}, ensure_ascii=False),
            deadline=deadline, generative=True, sensitive=True,
        ).model_dump()
    else:
        narrative = {"overview": "本场没有已评估的回答，无法给出总分。", "strengths": [],
                     "weak_points": [], "next_steps": ["选一道题练习完整作答，再对照参考答案复盘。"],
                     "review_questions": [item["prompt"][:300] for item in state["questions"][:3]]}
    return {
        **narrative, "score": totals["score"], "dimensions": {key: totals[key] for key in DIMENSIONS},
        "role": state["role"], "mode": state["mode"], "interview_type": state["interview_type"],
        "started_at": state.get("started_at"), "ended_at": state["ended_at"],
        "elapsed_seconds": state.get("elapsed_seconds", 0),
        "question_count": len(state["questions"]),
        "answered_count": len({turn["position"] for turn in turns if turn["answer"] is not None}),
    }


def register_font():
    with _font_lock:
        if FONT not in pdfmetrics.getRegisteredFontNames():
            # ReportLab embeds and subsets the CJK TrueType font supplied by PyMuPDF.
            pdfmetrics.registerFont(TTFont(FONT, BytesIO(pymupdf.Font("china-s").buffer)))


def display_time(value):
    if not value:
        return "未开始"
    return datetime.fromisoformat(value).astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")


def render_report(report, questions, turns):
    register_font()
    output = BytesIO()
    document = SimpleDocTemplate(output, pagesize=A4, rightMargin=48, leftMargin=48, topMargin=42, bottomMargin=48,
                                 title="JobPilot 模拟面试报告")
    body = ParagraphStyle("Body", fontName=FONT, fontSize=10.5, leading=15.5, alignment=TA_LEFT,
                          wordWrap="CJK", textColor=colors.HexColor("#243446"), spaceAfter=3,
                          splitLongWords=True)
    title = ParagraphStyle("Title", parent=body, fontSize=22, leading=29, spaceAfter=13)
    heading = ParagraphStyle("Heading", parent=body, fontSize=14, leading=21, spaceBefore=10,
                             spaceAfter=5, keepWithNext=True)
    label = ParagraphStyle("Label", parent=body, fontSize=10, leading=15.5, keepWithNext=True)
    story = []

    def write(text, style=body):
        for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            safe = "".join(char for char in line if char == "\t" or ord(char) >= 32)
            story.append(Paragraph(escape(safe).replace("\t", "&#160;" * 4).replace(" ", "&#160;"), style)
                         if safe.strip() else Spacer(1, 8))

    def listing(title_text, values):
        if values:
            write(title_text, label)
            for value in values:
                write("• " + value)

    write("JobPilot 模拟面试报告", title)
    write("面试岗位  " + report["role"])
    write(f'{TYPES[report["interview_type"]]}面试 · {MODES[report["mode"]]}')
    write(f'开始 {display_time(report["started_at"])}    结束 {display_time(report["ended_at"])}（北京时间）')
    minutes, seconds = divmod(report["elapsed_seconds"], 60)
    write(f'有效时长 {minutes} 分 {seconds} 秒 · 共 {report["question_count"]} 题 · 已回答 {report["answered_count"]} 题')

    write("整体面试评价", heading)
    score = report["score"]
    write("总分 " + (f"{score} / 100" if score is not None else "未评分"))
    write(" · ".join(f"{label_name} {report['dimensions'][key] if report['dimensions'][key] is not None else '未评分'}"
                     for key, label_name in DIMENSIONS.items()))
    write(report["overview"])
    listing("优势", report["strengths"])
    listing("薄弱知识点与改进方向", report["weak_points"])
    listing("后续学习建议", report["next_steps"])
    listing("建议复习的题目", report["review_questions"])

    write("面试记录与逐题评价", heading)
    by_question = defaultdict(list)
    for turn in turns:
        by_question[turn["position"]].append(turn)
    for position, question in enumerate(questions):
        write(f'{position + 1}. {question["prompt"]}', heading)
        source = question.get("citation")
        source_text = question["source"]
        difficulty = {"basic": "基础", "medium": "中等", "advanced": "进阶"}[question["difficulty"]]
        if source:
            source_text += " · " + source["filename"] + " · " + " / ".join(source["section_path"])
            if source["page_start"]:
                source_text += f' · 第 {source["page_start"]} 页'
            elif source.get("line_start"):
                source_text += f' · 第 {source["line_start"]} 行'
        write(f"来源 {source_text} · 难度 {difficulty}")
        listing("关键知识点", question["key_points"])
        listing("评分标准", question["rubric"])
        if not by_question[position]:
            write("未作答")
        for turn in by_question[position]:
            if turn["followup_index"]:
                category = FOLLOWUPS.get(turn["followup_kind"], "追问")
                write(f'{category} {turn["followup_index"]}  {turn["prompt"]}', label)
            if turn["answer"] is None:
                write("已跳过" if turn["outcome"] == "skipped" else "未作答")
            else:
                write("用户原始回答", label)
                write(turn["answer"])
            evaluation = turn["evaluation"]
            if evaluation:
                values = " · ".join(f"{DIMENSIONS[key]} {value}" for key, value in evaluation["dimensions"].items()
                                    if value is not None)
                write(f'本次回答评分 {evaluation["score"]} / 100  {values}')
                write(evaluation["summary"])
                listing("已覆盖知识点", evaluation["covered"])
                listing("遗漏知识点", evaluation["missing"])
                listing("回答错误或不足", evaluation["errors"])
                listing("改进建议", evaluation["improvements"])
            if turn["followup_index"]:
                write("追问参考答案", label)
                write(turn["reference_answer"])
        write("主问题参考答案", label)
        write(question["reference_answer"])

    def footer(canvas, doc):
        canvas.setStrokeColor(colors.HexColor("#d7dde4"))
        canvas.line(48, 34, A4[0] - 48, 34)
        canvas.setFont(FONT, 9)
        canvas.setFillColor(colors.HexColor("#465567"))
        canvas.drawString(48, 21, "JobPilot · 面试报告")
        canvas.drawRightString(A4[0] - 48, 21, f"第 {doc.page} 页")

    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return output.getvalue()
