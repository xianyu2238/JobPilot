"""Run the tools owned by a specialist in its own LangGraph."""

import time

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

from app.agents.results import elapsed_ms, result_from_message, tool_message
from app.core.telemetry import observe, trace_content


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
        started = time.monotonic()
        message = AIMessage(content="", tool_calls=[call])
        with observe(f"agent.{self.name}", specialist=self.name) as observation:
            trace_content(observation, input_data={"tool": call["name"], "arguments": call["args"]})
            result = await self.graph.ainvoke({"messages": [message]})
            output = result["messages"][-1]
            agent_result = result_from_message(output, call["name"])
            agent_result.duration_ms = elapsed_ms(started)
            output = tool_message(agent_result, call["id"], original=output)
            trace_content(observation, output_data=agent_result)
        return output
