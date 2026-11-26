"""What JiuwenSwarm sends with no turn of the host reaches Slack: where it goes, and what is posted."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from jiuwenswarm.extensions.sdk.channel_runtime import SlackDeliveryTarget
from jiuwenswarm.extensions.sdk.host_types import EventType, Message

from belle_agent.backend import TurnRequest
from belle_agent.integrations.jiuwenswarm.channel_turns import REQUEST_ID_KEY, JiuwenSwarmTurns
from belle_agent.integrations.jiuwenswarm.conversation_channel import ConversationChannel
from belle_agent.integrations.jiuwenswarm.slack_push import SlackPushes, parse_slack_session, resolve_delivery
from belle_agent.platforms.slack.delivery import SlackDeliveryError
from belle_agent.platforms.slack.push import Push

SESSION = "slack_T0TEAM_C0ROOM_1710000000.000100"


def event(kind, payload: dict, *, request_id: str = "hb-1", session_id: str | None = SESSION, metadata=None) -> Message:
    return Message(id=request_id, type="event", channel_id="slack", session_id=session_id, params={},
                   timestamp=time.time(), ok=True, payload=payload, event_type=kind, metadata=metadata or {})


class Platform:
    """What the pushes ask the Slack platform for, in order."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def push_text(self, push, delta, *, stepped=False, workspace=""):
        self.calls.append(("text", push, delta, stepped, workspace))

    async def push_final(self, push, text, *, workspace=""):
        self.calls.append(("final", push, text, workspace))

    async def push_files(self, push, files, *, workspace=""):
        self.calls.append(("files", push, files, workspace))


@pytest.fixture
def platform() -> Platform:
    return Platform()


def test_a_push_goes_by_its_target_then_its_metadata_then_its_session_then_the_default() -> None:
    target = SlackDeliveryTarget(target_channel_id="C0TARGET", thread_ts="1.2")
    meta = {"slack_channel_id": "C0META", "slack_thread_ts": "3.4"}
    assert resolve_delivery(delivery=target, metadata=meta, session_id=SESSION) == ("C0TARGET", "1.2")
    assert resolve_delivery(metadata=meta, session_id=SESSION) == ("C0META", "3.4")
    assert resolve_delivery(session_id=SESSION, default_channel_id="C0DEF") == ("C0ROOM", "1710000000.000100")
    assert resolve_delivery(session_id="slack_T0TEAM_D0DM_U0USER", default_channel_id="C0DEF") == ("D0DM", "")
    assert resolve_delivery(session_id="web_1", default_channel_id="C0DEF") == ("C0DEF", "")
    assert parse_slack_session("slack_default_C0ROOM") == ("", "C0ROOM", "")


async def test_a_heartbeat_is_written_as_it_comes_with_a_paragraph_after_each_tool_and_ends_as_its_final(platform) -> None:
    pushes = SlackPushes(lambda: platform)
    for msg in (
        event(EventType.CHAT_DELTA, {"content": "thinking", "source_chunk_type": "llm_reasoning"}),
        event(EventType.CHAT_DELTA, {"content": "Checked."}),
        event(EventType.CHAT_TOOL_RESULT, {"tool_result": {"tool_name": "search", "tool_call_id": "t1"}}),
        event(EventType.CHAT_DELTA, {"content": "All quiet."}),
        event(EventType.CHAT_FINAL, {"content": "Checked.All quiet."}),
    ):
        assert await pushes.push(msg, None)
    push = Push("C0ROOM", "1710000000.000100", key="hb-1")
    assert platform.calls == [
        ("text", push, "Checked.", False, "T0TEAM"),
        ("text", push, "All quiet.", True, "T0TEAM"),
        ("final", push, "Checked.\n\nAll quiet.", "T0TEAM"),
    ]
    assert not await pushes.push(event(EventType.TODO_UPDATED, {"todos": []}), None)


async def test_a_silent_push_written_in_pieces_shows_nothing_and_text_that_looked_like_it_shows_once_it_cannot(platform) -> None:
    pushes = SlackPushes(lambda: platform)
    for msg in (
        event(EventType.CHAT_DELTA, {"content": "NO_R"}),
        event(EventType.CHAT_DELTA, {"content": "EPLY"}),
        event(EventType.CHAT_FINAL, {"content": "NO_REPLY"}),
    ):
        await pushes.push(msg, None)
    push = Push("C0ROOM", "1710000000.000100", key="hb-1")
    assert platform.calls == [("final", push, "", "T0TEAM")]

    platform.calls.clear()
    for msg in (
        event(EventType.CHAT_DELTA, {"content": "No"}, request_id="hb-2"),
        event(EventType.CHAT_DELTA, {"content": "thing waits."}, request_id="hb-2"),
    ):
        await pushes.push(msg, None)
    assert [call[2] for call in platform.calls] == ["Nothing waits."]


async def test_a_cron_result_carries_its_run_and_post_as_root_leaves_the_thread(platform) -> None:
    pushes = SlackPushes(lambda: platform)
    run = {"run_id": "r1", "job_name": "digest", "is_placeholder": False, "status": "succeeded"}
    await pushes.push(event(EventType.CHAT_FINAL, {"content": "Done.", "cron": run}, request_id="cron-push-r1-slack",
                            metadata={"post_as_root": True, "slack_team_id": "T0OTHER"}), None)
    assert platform.calls == [("final", Push("C0ROOM", "", key="cron-push-r1-slack", run=run), "Done.", "T0OTHER")]


async def test_a_silent_run_posts_nothing_and_a_push_with_nowhere_to_go_fails_for_the_gateway(platform) -> None:
    pushes = SlackPushes(lambda: platform)
    await pushes.push(event(EventType.CHAT_FINAL, {"content": " NO_REPLY "}), None)
    assert [call[2] for call in platform.calls] == [""]
    with pytest.raises(SlackDeliveryError, match="no target channel"):
        await pushes.push(event(EventType.CHAT_FINAL, {"content": "hi"}, session_id=None), None)
    defaulted = SlackPushes(lambda: platform, default_channel_id=lambda workspace: "C0DEF")
    await defaulted.push(event(EventType.CHAT_FINAL, {"content": "hi"}, session_id=None), None)
    assert platform.calls[-1][1].conversation == "C0DEF"


async def test_the_channel_pushes_files_and_turnless_events_and_drops_a_late_event_of_its_own_turn() -> None:
    pushed: list[Message] = []

    class Channel(ConversationChannel):
        name = "slack"

        async def push(self, msg, routing_target):
            pushed.append(msg)
            return True

    channel = Channel(SimpleNamespace(route_user_message=AsyncMock()))
    channel.turns = JiuwenSwarmTurns(channel._route, channel="slack", chat_key="slack_channel_id", user_key="slack_user_id")
    # The Gateway gives each event of a request that request's metadata, which names the request.
    own = {REQUEST_ID_KEY: "turn-1"}
    await channel.send(event(EventType.CHAT_FINAL, {"content": "late"}, request_id="turn-1", metadata=own))
    assert pushed == []
    files = event(EventType.CHAT_FILE, {"files": [{"path": "/tmp/a"}]}, request_id="turn-1", metadata=own)
    await channel.send(files)
    heartbeat = event(EventType.CHAT_FINAL, {"content": "beat"}, request_id="hb-9")
    await channel.send(heartbeat)
    # A cron run whose job kept the metadata of the turn that made it is a push: it names another request.
    cron = event(EventType.CHAT_FINAL, {"content": "digest"}, request_id="cron-push-r1-slack", metadata=own)
    await channel.send(cron)
    assert pushed == [files, heartbeat, cron]


def test_the_pinned_gateway_gives_an_event_the_metadata_of_its_request() -> None:
    from jiuwenswarm.common.schema.agent import AgentResponseChunk
    from jiuwenswarm.gateway.message_handler.message_handler import MessageHandler

    turns = JiuwenSwarmTurns(AsyncMock(), channel="slack", chat_key="slack_channel_id", user_key="slack_user_id")
    request = turns.request_message(TurnRequest(conversation=SESSION, request_id="turn-1", text="hi"))
    chunk = AgentResponseChunk(request_id="turn-1", channel_id="slack", is_complete=False,
                               payload={"event_type": "chat.delta", "content": "late"})
    relayed = MessageHandler._chunk_to_message(chunk, session_id=SESSION, metadata=request.metadata)
    assert turns.routed(relayed)
