"""Run each Belle tool call on the AgentServer only for the request that made it, while that request runs.

The AgentServer runs Belle's tools apart from the Gateway's host and its tool binding, in tasks that do not
get the request's context. So each request stamps its id on the run context of the rounds that it starts,
and a rail reads it back before the other rails of the call. A call whose request has ended, or is being
cancelled, runs nothing. ``ToolHost.authorize`` does the same for the other harnesses.
"""

import asyncio
import weakref
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from typing import Any

from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext
from openjiuwen.harness.rails.interrupt.interrupt_base import ApproveResult, BaseInterruptRail, InterruptDecision

from belle_agent.integrations.openjiuwen.agent_plugin.load import load_plugin
from belle_agent.integrations.openjiuwen.rails.run_context import with_run_context_extra
from belle_agent.tools.host import refusal

TURN_ENDED = "turn_ended"
GOAL_ROUND = "goal_round"
DELEGATED_AGENT = "delegated_agent"
#: The run-context key of the id of the request that started the agent's round.
REQUEST_KEY = "belle.request_id"
#: The agent-session state key of the ids of the tool calls that the rail refused.
REFUSED_KEY = "belle.refused_tool_calls"
#: Before every rail that asks a person: the permission rail (90) and Belle's write confirmation (95).
RAIL_PRIORITY = 100

#: The task of each running request, by request id. The AgentServer runs its adapters on one event loop.
_RUNNING: dict[str, asyncio.Task[Any] | None] = {}
_REQUEST: ContextVar[str] = ContextVar("belle_jiuwenswarm_request", default="")
#: The ids of the cards of Belle's tools: an operator's tool of the same name is not bound.
_OWNED: set[str] = set()
#: The tool that the rail admitted, for the length of its call.
_ADMITTED: ContextVar[str] = ContextVar("belle_jiuwenswarm_admitted", default="")
#: The tool and the reason of the call that the rail refused, for the rails after it.
_REFUSED: ContextVar[tuple[str, str]] = ContextVar("belle_jiuwenswarm_refused", default=("", ""))
_STAMPED: "weakref.WeakSet[Any]" = weakref.WeakSet()


def bind_call(card: ToolCard, method: Callable[..., Any]) -> Callable[..., Any]:
    """Make ``method`` one of Belle's bound tools: it runs only when the request rail admitted its call."""
    _OWNED.add(card.id)

    @wraps(method)
    async def call(**arguments: Any) -> Any:
        if _ADMITTED.get() != card.name:
            # The agent that called it has no request rail: a subagent or a team member that copied the card.
            return refusal(DELEGATED_AGENT, f"{card.name} ran nothing: Belle's tools run only in the agent of a"
                                            " request, not in a subagent or a team member")
        return await method(**arguments)

    return call


@contextmanager
def running_request(request: Any) -> Iterator[None]:
    """Hold the request open to Belle's tool calls while JiuwenSwarm handles it. A nested entry changes nothing."""
    request_id = str(request.request_id or "").strip()
    if not request_id or request_id in _RUNNING:
        yield
        return
    _RUNNING[request_id] = asyncio.current_task()
    token = _REQUEST.set(request_id)
    try:
        yield
    finally:
        del _RUNNING[request_id]
        try:
            _REQUEST.reset(token)
        except ValueError:  # Left from another context, such as a stream the collector closed: it never saw the id.
            pass


def register_stamp(registry: Any) -> None:
    """Stamp each round with its request. Each extension registry gets the stamp once."""
    if registry not in _STAMPED:
        _STAMPED.add(registry)
        registry.register_agent_input_transform(stamp_request)


def stamp_request(_agent: Any, _params: dict[str, Any], inputs: dict[str, Any]) -> dict[str, Any]:
    """Put the running request's id on the round that its inputs start."""
    request_id = _REQUEST.get()
    return with_run_context_extra(inputs, REQUEST_KEY, request_id) if request_id else inputs


def is_running(request_id: str) -> bool:
    """Whether the request runs and nothing cancels it."""
    if request_id not in _RUNNING:
        return False
    task = _RUNNING[request_id]
    return task is None or not (task.done() or task.cancelling())


def refused_now(tool_name: str) -> str | None:
    """Why the request rail refused the call in flight, for the permission policy to deny it too, or ``None``."""
    name, reason = _REFUSED.get()
    return reason if name and name == tool_name else None


def _call_request(ctx: Any) -> str:
    """The request id on the run context of the call's round, or nothing."""
    extra = getattr(ctx.extra.get("run_context"), "extra", None)
    return str(extra.get(REQUEST_KEY) or "") if isinstance(extra, Mapping) else ""


def _run_kind(ctx: Any) -> str:
    kind = ctx.extra.get("run_kind")
    return str(getattr(kind, "value", kind) or "")


class RequestBoundRail(BaseInterruptRail):
    """Refuse a call of a Belle tool unless the request that started its round runs."""

    priority: int = RAIL_PRIORITY

    async def before_tool_call(self, ctx: AgentCallbackContext) -> None:
        _ADMITTED.set("")
        _REFUSED.set(("", ""))
        name = str(ctx.inputs.tool_name or "")
        manager = getattr(getattr(ctx, "agent", None), "ability_manager", None)
        card = manager.get(name) if manager is not None else None
        if getattr(card, "id", None) not in _OWNED:
            return
        tool_call = ctx.inputs.tool_call
        decision = await self.resolve_interrupt(ctx, tool_call, None)
        if isinstance(decision, ApproveResult):
            _ADMITTED.set(name)
        self._apply_decision(ctx, tool_call, name, decision)

    async def after_tool_call(self, ctx: AgentCallbackContext) -> None:
        _ADMITTED.set("")
        _REFUSED.set(("", ""))

    on_tool_exception = after_tool_call

    async def resolve_interrupt(
        self, ctx: AgentCallbackContext, tool_call: Any, user_input: Any, auto_confirm_config: dict | None = None,
    ) -> InterruptDecision:
        """Approve a call of a running request. Refuse any other call, and that call again when it comes back."""
        name = str(ctx.inputs.tool_name or "")
        call_id = str(getattr(tool_call, "id", "") or "")
        session = getattr(ctx, "session", None)
        refused = list(session.get_state(REFUSED_KEY) or []) if session is not None else []
        request_id = _call_request(ctx)
        if call_id and call_id in refused:
            code, detail = TURN_ENDED, f"{name} ran nothing: this call was refused before, and stays refused"
        elif _run_kind(ctx) == "goal":
            code, detail = GOAL_ROUND, f"{name} ran nothing: Belle's tools are not available to /goal rounds"
        elif request_id and is_running(request_id):
            return self.approve()
        elif request_id:
            code, detail = TURN_ENDED, f"{name} ran nothing: the request {request_id} that made this call ended or is being stopped"
        else:
            code, detail = TURN_ENDED, f"{name} ran nothing: no request made this call"
        if call_id and session is not None and call_id not in refused:
            # Kept with the agent's session: JiuwenSwarm may resume the call's round under another request.
            session.update_state({REFUSED_KEY: [*refused, call_id]})
        _REFUSED.set((name, f"[PERMISSION_DENIED] {detail}"))
        return self.reject(tool_result=refusal(code, detail))


def new_request_rail(agent: Any) -> RequestBoundRail | None:
    """A request rail for the agent to mount, or nothing where one is mounted. Mount it, then ``track_requests``."""
    return None if agent.find_rails_by_type((RequestBoundRail,)) else RequestBoundRail()


def track_requests(services: Any) -> None:
    """Track the agent's requests. Call it once per agent: with the request rail that it mounts."""
    services.register_request_context(running_request)


async def bind_requests(services: Any) -> None:
    """Mount the request rail on the agent and track its requests, unless they are bound already."""
    rail = new_request_rail(services.agent)
    if rail is not None:
        await load_plugin(services.agent, rails=(rail,), skills=False)
        track_requests(services)
