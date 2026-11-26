"""A Slack channel turn on the host path joins JiuwenSwarm's group avatar pipeline, where the operator turns it on."""

import asyncio
import time

from jiuwenswarm.extensions.sdk.host_types import Message

from belle_agent.backend import TurnRequest
from belle_agent.integrations.jiuwenswarm.channel_turns import JiuwenSwarmTurns
from belle_agent.integrations.jiuwenswarm.slack_im_adapter import apply_avatar_context


class Adapter:
    def __init__(self) -> None:
        self.observed: list[dict] = []
        self.bot = ""

    def set_bot_user_id(self, bot_user_id: str) -> None:
        self.bot = bot_user_id

    async def observe_message(self, **fields) -> None:
        self.observed.append(fields)


def request(channel_type: str) -> Message:
    metadata = {"slack_channel_id": "C0ROOM", "slack_user_id": "U0ASKER", "slack_message_ts": "1710000000.000100",
                "slack_channel_type": channel_type}
    return Message(id="r1", type="req", channel_id="slack", session_id="s", params={"content": "hi <@U0LEAD>"},
                   timestamp=time.time(), ok=True, metadata=metadata)


async def test_a_channel_request_carries_the_avatar_fields_and_a_direct_message_none() -> None:
    adapter = Adapter()
    msg = request("channel")
    assert await apply_avatar_context(adapter, msg, principal_user_id="U0LEAD", enable_memory=True, bot_user_id="U0BOT")
    assert adapter.bot == "U0BOT"
    assert adapter.observed == [{"channel_id": "C0ROOM", "channel_type": "channel", "user_id": "U0ASKER",
                                 "text": "hi <@U0LEAD>", "message_ts": "1710000000.000100"}]
    assert (msg.group_digital_avatar, msg.enable_memory) == (True, True)
    assert {key: msg.metadata[key] for key in ("chat_type", "im_thread_id", "principal_user_id", "im_mentioned_user_ids",
                                               "timestamp_ms")} == {
        "chat_type": "group", "im_thread_id": "C0ROOM", "principal_user_id": "U0LEAD",
        "im_mentioned_user_ids": ["U0LEAD"], "timestamp_ms": 1710000000000}

    direct = request("im")
    assert not await apply_avatar_context(adapter, direct, principal_user_id="U0LEAD", enable_memory=True)
    assert "avatar_mode" not in direct.metadata and len(adapter.observed) == 1


async def test_a_channel_prepares_each_turn_request_before_it_is_routed() -> None:
    routed: list[Message] = []

    async def route(msg: Message) -> None:
        routed.append(msg)

    async def prepare(msg: Message) -> None:
        msg.metadata["prepared"] = True

    turns = JiuwenSwarmTurns(route, channel="slack", chat_key="slack_channel_id", user_key="slack_user_id", prepare=prepare)
    events = turns.run_turn(TurnRequest(conversation="c", request_id="r1", text="hi", metadata={}))
    pending = asyncio.ensure_future(events.__anext__())
    while not routed:
        await asyncio.sleep(0)
    assert routed[0].metadata["prepared"] is True
    pending.cancel()
    await asyncio.gather(pending, return_exceptions=True)
    await events.aclose()
