"""Bind Belle tool definitions to OpenJiuwen tools."""

from collections.abc import Callable
from typing import Any

from openjiuwen.core.foundation.tool import LocalFunction, Tool, ToolCard

#: Binds one of Belle's tools for its host: takes the tool's card and method, returns the method the agent calls.
Bind = Callable[[ToolCard, Callable[..., Any]], Callable[..., Any]]


def bind_tool(card: ToolCard, method: Callable[..., Any], bind: Bind | None = None) -> Tool:
    return LocalFunction(card=card, func=method if bind is None else bind(card, method))


def bind_tool_definitions(toolkit: Any, bind: Bind | None = None) -> list[Tool]:
    return [
        bind_tool(ToolCard(**definition), getattr(toolkit, definition["name"]), bind)
        for definition in toolkit.get_tool_definitions()
    ]


class OpenJiuwenToolMixin:
    def get_tools(self, bind: Bind | None = None) -> list[Tool]:
        return bind_tool_definitions(self, bind)
