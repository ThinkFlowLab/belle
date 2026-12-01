"""Expose second-brain actions as OpenJiuwen tools."""

from openjiuwen.core.foundation.tool import Tool, ToolCard

from belle_agent.integrations.openjiuwen.tools._binding import Bind, bind_tool
from belle_agent.second_brain.tools import SecondBrainToolContext, second_brain_actions, second_brain_tool_definitions


def create_second_brain_tools(ctx: SecondBrainToolContext, bind: Bind | None = None) -> list[Tool]:
    return [
        bind_tool(ToolCard(**definition), action, bind)
        for definition, action in zip(second_brain_tool_definitions(), second_brain_actions(ctx), strict=True)
    ]
