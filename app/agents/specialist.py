"""Run the tools owned by a specialist in its own LangGraph."""

import json

from langchain_core.messages import AIMessage
from langgraph.graph import END, START, MessagesState, StateGraph
from langgraph.prebuilt import ToolNode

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
        message = AIMessage(content="", tool_calls=[call])
        with observe(f"agent.{self.name}", specialist=self.name) as observation:
            trace_content(observation, input_data={"tool": call["name"], "arguments": call["args"]})
            result = await self.graph.ainvoke({"messages": [message]})
            output = result["messages"][-1]
            try:
                content = json.loads(output.content)
            except (TypeError, ValueError):
                content = output.content
            trace_content(observation, output_data={"status": output.status, "content": content,
                                                    "artifact": output.artifact})
        return output
