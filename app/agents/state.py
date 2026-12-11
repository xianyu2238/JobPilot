"""Request-local graph state; conversation history is stored separately."""

from langgraph.graph import MessagesState


class AgentState(MessagesState):
    tool_call_count: int
    tool_steps: list[dict]
    deadline: float
    stop_reason: str
    job_cards: list[dict]
    job_search_performed: bool
    job_search_condition: dict | None
    advice_results: list[dict]
