"""The Interview Coach's durable LangGraph workflow."""

from datetime import datetime
from functools import wraps
from typing import TypedDict
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from app.core.telemetry import observe, trace_content
from app.services.interview.evaluation import evaluate_answer
from app.services.interview.followup import generate_followup
from app.services.interview.questions import analyze_resume, generate_questions, key, question_counts, retrieval_queries
from app.services.interview.report import assemble_report
from app.services.interview.retrieval import retrieve_questions


class InterviewState(TypedDict, total=False):
    role: str
    jd: str
    topic: str | None
    resume: dict
    mode: str
    interview_type: str
    question_count: int
    profile: dict
    retrieved: list[dict]
    questions: list[dict]
    turns: list[dict]
    position: int
    followup: dict | None
    followup_index: int
    question_review: dict | None
    status: str
    token: str
    action: dict | None
    started_at: str
    active_since: str | None
    elapsed_seconds: int
    ended_at: str
    report: dict


def question_at(state):
    questions = state.get("questions", [])
    position = state.get("position", 0)
    return questions[position] if position < len(questions) else None


def active_prompt(state):
    return state.get("followup") or question_at(state)


def elapsed(state, moment):
    duration = state.get("elapsed_seconds", 0)
    if start := state.get("active_since"):
        duration += max(0, int((moment - datetime.fromisoformat(start)).total_seconds()))
    return duration


def present(_state):
    return {"token": uuid4().hex, "action": None}


def await_input(state):
    command = interrupt({"token": state["token"]})
    return {"action": command}


def record_turn(state, action, outcome):
    prompt = active_prompt(state)
    turn = {
        "id": state["token"], "position": state["position"], "followup_index": state.get("followup_index", 0),
        "followup_kind": prompt.get("followup_kind"), "prompt": prompt["prompt"],
        "reference_answer": prompt["reference_answer"], "answer": action.get("answer"),
        "evaluation": None, "outcome": outcome, "submitted_at": action["now"],
    }
    return {"turns": [*state.get("turns", []), turn]}


def apply_action(state):
    action = state["action"]
    kind, now = action["kind"], action["now"]
    if kind in {"start", "resume"}:
        return {"status": "in_progress", "active_since": now, "started_at": state.get("started_at", now)}
    if kind in {"end", "pause"}:
        fields = {"status": "completed" if kind == "end" else "paused",
                  "elapsed_seconds": elapsed(state, datetime.fromisoformat(now)), "active_since": None}
        if kind == "end":
            fields["ended_at"] = now
            if state.get("followup"):
                fields.update(record_turn(state, action, "unanswered"))
        return fields
    if kind == "next":
        return {}
    return record_turn(state, action, "answered" if kind == "answer" else "skipped")


def advance(state):
    return {"position": state["position"] + 1, "followup": None, "followup_index": 0,
            "question_review": None}


def finish_question(state):
    position = state["position"]
    evaluations = [turn["evaluation"] for turn in state["turns"]
                   if turn["position"] == position and turn["evaluation"]]
    if not evaluations:
        return advance(state)
    covered = list(dict.fromkeys(point[:65] for item in evaluations for point in item["covered"]))[:2]
    improvement = next((item["improvements"][0] for item in reversed(evaluations) if item["improvements"]), None)
    if not improvement:
        missing = next((item["missing"][0] for item in reversed(evaluations) if item["missing"]), None)
        improvement = f"可以再补充{missing}" if missing else None
    summary = f"你讲到了{'、'.join(covered)}。" if covered else "本题的回答已记录。"
    return {"followup": None, "followup_index": 0,
            "question_review": {"question_number": position + 1, "summary": summary,
                                "improvement": improvement[:120] if improvement else None}}


def traced(name, node):
    @wraps(node)
    def run(state):
        with observe(f"interview.{name}", specialist="interview_coach_agent"):
            return node(state)
    return run


def build_interview_graph(checkpointer, database, settings, model, user_id, deadline):
    def analyze(state):
        technical, project = question_counts(state["interview_type"], state["question_count"])
        trace_content(input_data={"role": state["role"], "jd": state["jd"], "resume": state["resume"],
                                  "technical_count": technical, "project_count": project})
        profile = analyze_resume(model, role=state["role"], jd=state["jd"], resume=state["resume"],
                                 technical_count=technical, deadline=deadline)
        trace_content(output_data={"profile": profile})
        return {"profile": profile}

    def retrieve(state):
        technical, _ = question_counts(state["interview_type"], state["question_count"])
        profile = state["profile"]
        if len(profile.get("retrieval_topics", [])) != technical:
            with observe("interview.replan_topics"):
                profile = analyze(state)["profile"]
        queries = retrieval_queries(profile)
        trace_content(input_data={"queries": queries, "topic": state["topic"]})
        retrieved = retrieve_questions(database, settings, user_id, state["topic"], queries, deadline) if queries else []
        trace_content(output_data={"retrieved": retrieved})
        return {"profile": profile, "retrieved": retrieved}

    def prepare_questions(state):
        technical, _ = question_counts(state["interview_type"], state["question_count"])
        # Older paused preparations may resume here with the original
        # ungrouped retrieval result. Replan only before generating questions.
        if technical and (len(state["profile"].get("retrieval_topics", [])) != technical
                          or any("topic_number" not in item for item in state["retrieved"])):
            with observe("interview.retrieve_questions"):
                refreshed = retrieve(state)
            state = {**state, **refreshed}
        trace_content(input_data={
            "role": state["role"], "jd": state["jd"], "interview_type": state["interview_type"],
            "profile": state["profile"], "retrieved": state["retrieved"], "count": state["question_count"],
        })
        questions = generate_questions(
            model, role=state["role"], jd=state["jd"], interview_type=state["interview_type"],
            resume=state["resume"], profile=state["profile"], retrieved=state["retrieved"],
            count=state["question_count"], deadline=deadline,
        )
        trace_content(output_data={"questions": questions})
        return {"questions": questions, "position": 0, "followup_index": 0, "turns": [],
                "profile": state["profile"], "retrieved": state["retrieved"] if technical else []}

    def evaluate(state):
        turn = state["turns"][-1]
        result = evaluate_answer(
            model, role=state["role"], question=question_at(state), current=active_prompt(state),
            answer=turn["answer"], deadline=deadline,
        )
        return {"turns": [*state["turns"][:-1], {**turn, "evaluation": result}]}

    def follow_up(state):
        last = state["turns"][-1]
        kind = last["evaluation"]["followup_kind"]
        question = question_at(state)
        history = [turn for turn in state["turns"] if turn["position"] == state["position"]]
        prompt = generate_followup(model, role=state["role"], question=question, turns=history,
                                   kind=kind, deadline=deadline)
        if key(prompt["prompt"]) in {key(turn["prompt"]) for turn in history}:
            return finish_question(state)
        return {"followup": {**prompt, "followup_kind": kind}, "followup_index": state.get("followup_index", 0) + 1}

    def report(state):
        return {"report": assemble_report(model, state, deadline=deadline), "action": None}

    def next_action(state):
        return {"answer": "evaluate", "skip": "finish_question", "next": "advance",
                "end": "report"}.get(state["action"]["kind"], "present")

    def after_evaluate(state):
        needs_followup = state["turns"][-1]["evaluation"]["followup_kind"]
        return "follow_up" if needs_followup and state.get("followup_index", 0) < 2 else "finish_question"

    graph = StateGraph(InterviewState)
    for name, node in {
        "analyze_resume": analyze, "retrieve_questions": retrieve, "prepare_questions": prepare_questions,
        "present": present, "apply_action": apply_action, "evaluate": evaluate, "follow_up": follow_up,
        "finish_question": finish_question, "advance": advance, "report": report,
    }.items():
        graph.add_node(name, traced(name, node))
    graph.add_node("await_input", await_input)
    for source, target in (
        (START, "analyze_resume"), ("analyze_resume", "retrieve_questions"), ("retrieve_questions", "prepare_questions"),
        ("prepare_questions", "present"), ("present", "await_input"), ("await_input", "apply_action"),
        ("follow_up", "present"), ("finish_question", "present"), ("advance", "present"), ("report", END),
    ):
        graph.add_edge(source, target)
    graph.add_conditional_edges("apply_action", next_action, ["evaluate", "finish_question", "advance", "report", "present"])
    graph.add_conditional_edges("evaluate", after_evaluate, ["follow_up", "finish_question"])
    return graph.compile(checkpointer=checkpointer, name="interview_session")
