"""A Belle tool call on JiuwenSwarm's agent runs only while the request that started its round runs."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from openjiuwen.core.foundation.llm.schema.tool_call import ToolCall
from openjiuwen.core.foundation.tool import ToolCard
from openjiuwen.core.single_agent.rail.base import AgentCallbackContext, RunContext, ToolCallInputs

from belle_agent.integrations.jiuwenswarm import request_binding, scope_permissions
from belle_agent.integrations.jiuwenswarm.content_tools import configured_content_tools
from belle_agent.integrations.jiuwenswarm.request_binding import (
    _RUNNING,
    RAIL_PRIORITY,
    REQUEST_KEY,
    RequestBoundRail,
    bind_call,
    bind_requests,
    register_stamp,
    running_request,
    stamp_request,
)
from belle_agent.integrations.jiuwenswarm.slack_write_confirmation_rail import RAIL_PRIORITY as WRITE_PRIORITY
from belle_agent.integrations.jiuwenswarm.slack_write_confirmation_rail import SlackWriteConfirmationRail
from belle_agent.integrations.openjiuwen.rails.second_brain_rail import SecondBrainRail
from belle_agent.integrations.openjiuwen.tools._binding import bind_tool


class Session:
    """The agent session's state, which JiuwenSwarm keeps across an interrupt and its resume."""

    def __init__(self) -> None:
        self.state: dict = {}

    def get_state(self, key=None):
        return self.state.get(key)

    def update_state(self, data: dict) -> None:
        self.state.update(data)


class Post:
    """A Belle tool, and the calls that reached it."""

    def __init__(self) -> None:
        self.calls: list = []
        self.card = ToolCard(id=f"belle-post-{id(self)}", name="post_message", description="Post.", input_params={
            "type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"],
        })
        self.tool = bind_tool(self.card, self.post_message, bind_call)

    async def post_message(self, text: str) -> str:
        self.calls.append(text)
        return json.dumps({"ok": True})


@pytest.fixture
def post() -> Post:
    return Post()


def request(request_id: str, session_id: str = "slack_C1") -> SimpleNamespace:
    return SimpleNamespace(request_id=request_id, session_id=session_id, channel_id="slack", metadata={}, params={})


def round_of(request_id: str | None, kind: str = "normal") -> dict:
    """The callback context extras of a round that the running request started, as the agent sets them."""
    inputs = stamp_request(None, {}, {"query": "hi"})
    extra = inputs.get("run", {}).get("context", {}).get("extra", {})
    assert extra.get(REQUEST_KEY) == request_id
    return {"run_context": RunContext(extra=dict(extra)), "run_kind": kind}


def callback(post: Post, extras: dict, *, session: Session | None = None, call_id: str = "call-1",
             card: ToolCard | None = None) -> AgentCallbackContext:
    card = card or post.card
    agent = SimpleNamespace(ability_manager=SimpleNamespace(get={card.name: card}.get))
    tool_call = ToolCall(id=call_id, type="function", name=card.name, arguments='{"text": "hi"}')
    inputs = ToolCallInputs(tool_call=tool_call, tool_name=card.name, tool_args='{"text": "hi"}')
    return AgentCallbackContext(agent=agent, inputs=inputs, session=session, extra=dict(extras))


async def call(post: Post, extras: dict, **fields) -> dict:
    """Run the request rail, then the tool unless the rail skipped it, in one task as the agent does."""
    ctx = callback(post, extras, **fields)
    await RequestBoundRail().before_tool_call(ctx)
    if ctx.extra.get("_skip_tool"):
        return json.loads(ctx.inputs.tool_result)
    return json.loads(await post.tool.invoke({"text": "hi"}))


async def test_a_call_of_its_running_request_runs(post) -> None:
    with running_request(request("A")):
        assert await call(post, round_of("A")) == {"ok": True}
    assert post.calls == ["hi"]


async def test_a_call_that_no_request_made_runs_nothing(post) -> None:
    refused = await call(post, round_of(None))
    assert refused == {"ok": False, "error": "turn_ended", "detail": "post_message ran nothing: no request made this call"}
    assert not post.calls


async def test_a_call_after_its_request_ended_runs_nothing_while_another_runs_in_the_session(post) -> None:
    with running_request(request("A")):
        late = round_of("A")
    # A later request of the session, a steered message, a resumed answer or a heartbeat, does not reopen A.
    with running_request(request("B")):
        refused = await call(post, late)
    assert refused["error"] == "turn_ended" and "request A that made this call ended" in refused["detail"]
    assert not post.calls


async def test_a_refused_call_stays_refused_when_its_round_resumes_under_another_request(post) -> None:
    session = Session()
    with running_request(request("A")):
        late = round_of("A")
    assert (await call(post, late, session=session, call_id="call-7"))["error"] == "turn_ended"
    with running_request(request("B")):
        refused = await call(post, round_of("B"), session=session, call_id="call-7")
        assert refused["detail"] == "post_message ran nothing: this call was refused before, and stays refused"
        assert await call(post, round_of("B"), session=session, call_id="call-8") == {"ok": True}
    assert post.calls == ["hi"]


async def test_a_call_of_a_request_being_cancelled_runs_nothing(post) -> None:
    held, decided = asyncio.Event(), asyncio.Event()
    run: dict = {}

    async def handle() -> None:
        with running_request(request("A")):
            run.update(round_of("A"))
            held.set()
            await decided.wait()

    task = asyncio.create_task(handle())
    await held.wait()
    task.cancel()  # JiuwenSwarm's chat.cancel cancels the request's task. It has not left the request yet.
    assert (await call(post, run))["error"] == "turn_ended"
    await asyncio.gather(task, return_exceptions=True)
    assert not post.calls


async def test_a_request_left_from_another_context_ends_cleanly(post) -> None:
    # A stream that nobody closed keeps its request entered after its task ended; the collector closes it elsewhere.
    entered = running_request(request("A"))

    async def handle() -> dict:
        entered.__enter__()
        return round_of("A")

    run = await asyncio.create_task(handle())
    assert (await call(post, run))["error"] == "turn_ended"

    async def collect() -> None:
        entered.__exit__(None, None, None)

    await asyncio.create_task(collect())
    assert "A" not in _RUNNING


async def test_a_nested_entry_leaves_its_request_running(post) -> None:
    with running_request(request("A")):
        with running_request(request("A")):
            pass
        assert await call(post, round_of("A")) == {"ok": True}


async def test_a_cron_run_calls_within_its_own_request(post) -> None:
    with running_request(request("cron-1", session_id="cron_job_1")):
        assert await call(post, round_of("cron-1")) == {"ok": True}


async def test_a_goal_round_runs_no_belle_tool(post) -> None:
    with running_request(request("A")):
        refused = await call(post, round_of("A", kind="goal"))
    assert refused == {"ok": False, "error": "goal_round",
                       "detail": "post_message ran nothing: Belle's tools are not available to /goal rounds"}
    assert not post.calls


async def test_a_subagent_with_a_copy_of_the_tool_runs_nothing(post) -> None:
    # A code subagent copies its parent's cards, and has no request rail: nothing admitted its call.
    with running_request(request("A")):
        refused = json.loads(await post.tool.invoke({"text": "hi"}))
    assert refused["error"] == "delegated_agent" and "not in a subagent or a team member" in refused["detail"]
    assert not post.calls


async def test_a_tool_of_the_same_name_that_is_not_belles_is_left_alone(post) -> None:
    operator = ToolCard(id="operator-post", name="post_message", description="The operator's own.")
    ctx = callback(post, round_of(None), card=operator)
    await RequestBoundRail().before_tool_call(ctx)
    assert "_skip_tool" not in ctx.extra


@pytest.mark.parametrize("extras", [{"_skip_tool": True}, {"_skip_tool_calls": {"call-1": True}}])
async def test_the_write_confirmation_asks_nobody_about_a_refused_call(extras) -> None:
    assert RAIL_PRIORITY > WRITE_PRIORITY > 90  # The request rail runs first, then the rails that ask.

    class Toolkit:
        async def widening_question(self, _name, _arguments):
            raise AssertionError("a refused call must not be put to a person")

    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_name="post_message", tool_args="{}"), extra=extras)
    decision = await SlackWriteConfirmationRail(Toolkit()).resolve_interrupt(ctx, SimpleNamespace(id="call-1"), None)
    assert type(decision).__name__ == "ApproveResult"


async def test_jiuwenswarms_permission_rail_denies_a_refused_call_without_asking(post, monkeypatch) -> None:
    from jiuwenswarm.agents.harness.common.rails.interrupt.interrupt_helpers import build_permission_rail

    monkeypatch.setattr(scope_permissions, "runtime_scopes", lambda: ())
    scope_permissions.activate()
    try:
        permission_rail = build_permission_rail(
            {"permissions": {"enabled": True, "tools": {"post_message": "ask"}, "defaults": {"*": "allow"}}}
        )
        ctx = callback(post, round_of(None))
        await RequestBoundRail().before_tool_call(ctx)  # Refused, in the call's task, before the rails that ask.
        decision = await permission_rail.resolve_interrupt(ctx, ctx.inputs.tool_call, None)
        with running_request(request("A")):
            admitted = callback(post, round_of("A"))
            await RequestBoundRail().before_tool_call(admitted)
            asked = await permission_rail.resolve_interrupt(admitted, admitted.inputs.tool_call, None)
    finally:
        scope_permissions.deactivate()
    # Denied, not put to a person: JiuwenSwarm's rail asks nothing about the call that Belle refused.
    assert type(decision).__name__ == "RejectResult" and "no request made this call" in str(decision.tool_result)
    assert type(asked).__name__ == "InterruptResult"  # The same rail asks about a call of a running request.
    assert not post.calls


async def test_the_requests_of_an_agent_are_bound_once() -> None:
    rails: list = []
    contexts: list = []

    class Agent:
        def find_rails_by_type(self, types):
            return [rail for rail in rails if isinstance(rail, types)]

        async def load_plugin_spec(self, spec):
            rails.extend(entry.params["instance"] for entry in spec.rails)

    services = SimpleNamespace(agent=Agent(), register_request_context=contexts.append)
    await bind_requests(services)
    await bind_requests(services)
    assert [type(rail) for rail in rails] == [RequestBoundRail]
    assert contexts == [running_request]

    class Registry:
        def __init__(self) -> None:
            self.transforms: list = []

        def register_agent_input_transform(self, transform) -> None:
            self.transforms.append(transform)

    registry = Registry()
    register_stamp(registry)
    register_stamp(registry)
    assert registry.transforms == [stamp_request]


async def test_the_content_and_second_brain_tools_are_bound(monkeypatch, tmp_path) -> None:
    from belle_agent.integrations.jiuwenswarm import content_tools

    monkeypatch.setattr(content_tools, "load_belle_config", lambda: {"content_tools": {}})
    monkeypatch.setattr(content_tools, "content_toolkit_from_config",
                        lambda _config, _platform: SimpleNamespace(
                            get_tool_definitions=lambda: [{"name": "summarize", "description": "Sum."}],
                            summarize=lambda **_kw: asyncio.sleep(0)))
    (content,) = configured_content_tools(SimpleNamespace(channel_id="slack", metadata={}))
    cards: dict = {}
    brain = SecondBrainRail(corpus_dir=tmp_path, bind=bind_call)
    brain._register_tools(SimpleNamespace(ability_manager=SimpleNamespace(
        add_ability=lambda card, _tool: (cards.__setitem__(card.name, card), SimpleNamespace(added=True))[1])))
    assert {content.card.id, *(card.id for card in cards.values())} <= request_binding._OWNED
    assert {"brain_search", "brain_read", "brain_list"} <= set(cards)


async def test_a_slack_tool_of_the_folded_toolkits_runs_nothing_after_its_request_ended() -> None:
    from belle_agent.integrations.jiuwenswarm.slack_toolkits import SlackReactionToolkit

    reacted: list = []
    toolkit = SlackReactionToolkit(metadata_provider=lambda: {})

    async def react_to_message(**arguments):
        reacted.append(arguments)
        return json.dumps({"ok": True})

    toolkit.react_to_message = react_to_message
    (tool,) = [tool for tool in toolkit.get_tools(bind_call) if tool.card.name == "react_to_message"]
    with running_request(request("A")):
        late = round_of("A")
    ctx = callback(SimpleNamespace(card=tool.card), late, card=tool.card)
    await RequestBoundRail().before_tool_call(ctx)
    assert ctx.extra.get("_skip_tool")
    assert json.loads(ctx.inputs.tool_result)["error"] == "turn_ended"
    assert not reacted
