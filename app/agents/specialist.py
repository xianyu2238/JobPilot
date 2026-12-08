"""Run the tools owned by a specialist in its own LangGraph."""

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from app.core.telemetry import observe


class ToolAgent:
    def __init__(self, name, tools, *, wrap_tool_call=None, handle_tool_errors=False):
        self.name = name
        self.tools = tuple(tools)
        graph = StateGraph(MessagesState)
        graph.add_node("tools", ToolNode(self.tools, handle_tool_errors=handle_tool_errors,
                                        awrap_tool_call=wrap_tool_call))
        graph.add_edge(START, "tools")
        graph.add_edge("tools", END)
        self.graph = graph.compile(name=name)

    async def run(self, call):
        message = AIMessage(content="", tool_calls=[call])
        with observe(f"agent.{self.name}", specialist=self.name):
            result = await self.graph.ainvoke({"messages": [message]})
        return result["messages"][-1]
