"""Belle's JiuwenSwarm Slack channel: its factory, its settings, and a turn from a Slack message to its answer."""

import asyncio
import logging
import re
import sys
import time
from pathlib import Path

import pytest
from jiuwenswarm.extensions.sdk.host_types import EventType, Message, ReqMethod
from jiuwenswarm.gateway.channel_manager.base import RobotMessageRouter

sys.path.append(str(Path(__file__).resolve().parents[1] / "conformance"))

from slack_kit import SlackKit  # noqa: E402
from slack_transport import APP_TOKEN, SECOND_APP_TOKEN, SECOND_BOT_TOKEN, TEAM  # noqa: E402

from belle_agent.config import BelleConfigError  # noqa: E402
from belle_agent.integrations.jiuwenswarm import slack_gateway  # noqa: E402
from belle_agent.integrations.jiuwenswarm.slack_gateway import SlackChannel, create_slack_channels  # noqa: E402
from belle_agent.platforms.slack.connector import SlackPlatform  # noqa: E402

ROOM = "C0ROOM0001"
ASKER = "U0ASKER001"


#: Two workspace entries, each a Slack app of its own. Their tokens come from the environment, as Belle requires.
WORKSPACES = (
    "{bot_token: '${SLACK_BOT_TOKEN}', app_token: '${SLACK_APP_TOKEN}'},"
    " {bot_token: '${SECOND_BOT_TOKEN}', app_token: '${SECOND_APP_TOKEN}'}"
)


def belle_file(tmp_path: Path, monkeypatch, text: str) -> None:
    path = tmp_path / "belle.yaml"
    path.write_text(text, encoding="utf-8")
    monkeypatch.setenv("BELLE_AGENT_CONFIG_FILE", str(path))
    monkeypatch.setenv("BELLE_AGENT_STATE_DIR", str(tmp_path / "state"))


@pytest.fixture
def slack(monkeypatch) -> SlackKit:
    kit = SlackKit(monkeypatch)
    monkeypatch.setenv("SECOND_BOT_TOKEN", SECOND_BOT_TOKEN)
    monkeypatch.setenv("SECOND_APP_TOKEN", SECOND_APP_TOKEN)
    return kit


def test_the_channel_serves_belle_s_slack_connector_with_the_host_s_connection_keys(slack, tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("SLACK_APP_TOKEN")
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true, bot_token: '${SLACK_BOT_TOKEN}'}}\n")
    (channel,) = create_slack_channels(
        {"enabled": True, "app_token": APP_TOKEN, "allow_from": [ASKER], "default_channel_id": "C0FALLBACK"},
        RobotMessageRouter(),
    )
    assert isinstance(channel, SlackChannel)
    assert isinstance(channel.host.platform, SlackPlatform)
    assert channel.host._sender_allowed(ASKER) and not channel.host._sender_allowed("U0OTHER")
    assert channel._default_channel("") == "C0FALLBACK"
    assert channel.im_platform_adapter is None
    # The card shows each subagent from the roster, not from the call that starts it.
    assert channel.turns._subagent_tools is False
    # The second brain is on by default, and ingests through the AgentServer.
    assert channel.ingests is not None


def test_a_host_that_turns_its_slack_channel_off_gets_none(tmp_path, monkeypatch) -> None:
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true}}\n")
    assert create_slack_channels({"enabled": False}, RobotMessageRouter()) == []


def test_the_avatar_and_the_sdk_log_level_are_jiuwenswarm_s_and_the_connector_does_not_see_them(
    slack, tmp_path, monkeypatch, caplog,
) -> None:
    belle_file(tmp_path, monkeypatch, (
        "platforms: {slack: {enforce_audience: true, group_digital_avatar: true, my_user_id: U0LEAD, "
        "principal_name: Lead, enable_memory: true, bot_name: Belle, sdk_log_level: debug}}\n"
    ))
    with caplog.at_level(logging.WARNING):
        (channel,) = create_slack_channels({"enabled": True}, RobotMessageRouter())
    assert "does not act on it" not in caplog.text
    assert channel.im_platform_adapter.get_principal_user_id() == "U0LEAD"
    assert channel.im_platform_adapter.get_principal_display_name() == "Lead"
    assert logging.getLogger("slack_bolt").level == logging.DEBUG


def test_an_avatar_with_no_person_or_over_two_workspaces_is_refused(slack, tmp_path, monkeypatch, caplog) -> None:
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true, group_digital_avatar: true}}\n")
    with pytest.raises(BelleConfigError, match=r"group_digital_avatar is true, and platforms\.slack\.my_user_id is empty"):
        create_slack_channels({"enabled": True}, RobotMessageRouter())

    belle_file(tmp_path, monkeypatch, (
        "platforms: {slack: {enforce_audience: true, group_digital_avatar: true, my_user_id: U1, workspaces: ["
        + WORKSPACES + "]}}\n"
    ))
    with pytest.raises(ValueError, match="group_digital_avatar supports one workspace"):
        create_slack_channels({"enabled": True}, RobotMessageRouter())


def test_a_workspace_entry_names_the_fallback_channel_of_its_own_pushes(slack, tmp_path, monkeypatch) -> None:
    belle_file(tmp_path, monkeypatch, (
        "platforms: {slack: {enforce_audience: true, workspaces: ["
        + WORKSPACES.replace("}, {", ", default_channel_id: C0A}, {", 1) + "]}}\n"
    ))
    (channel,) = create_slack_channels({"enabled": True, "default_channel_id": "C0ALL"}, RobotMessageRouter())
    members = channel.host.platform.members
    first, second = members.values()
    first._identity.team_id = "T0A"
    second._identity.team_id = "T0B"
    channel.host.platform._serving.update(members)
    assert [channel._default_channel(team) for team in ("T0A", "T0B", "")] == ["C0A", "C0ALL", "C0ALL"]
    # With one workspace served, a push that names none has that workspace's fallback.
    del channel.host.platform._serving[next(name for name in members if members[name] is second)]
    assert channel._default_channel("") == "C0A"


def test_the_second_brain_ingests_through_the_agent_server(slack, tmp_path, monkeypatch) -> None:
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true}}\nsecond_brain: {enabled: true}\n")
    (channel,) = create_slack_channels({"enabled": True}, RobotMessageRouter())
    bound = []
    monkeypatch.setattr(channel.ingests, "bind_agent_client", bound.append)
    channel.bind_agent_client("client")
    assert bound == ["client"]
    # The host's own second brain stays off: the AgentServer owns the corpus.
    assert channel.host._second_brain is None


async def test_a_mention_is_one_chat_send_and_its_final_is_the_reply_in_its_thread(slack, tmp_path, monkeypatch) -> None:
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true, acknowledge_mode: 'off'}}\n")
    (channel,) = create_slack_channels({"enabled": True}, RobotMessageRouter())
    routed: list[Message] = []
    channel.on_message(routed.append)
    started = asyncio.create_task(channel.start())
    while not slack.sockets or channel.host.platform._client is None:
        await asyncio.sleep(0.01)
    socket = slack.sockets[-1]
    try:
        await socket.app.deliver({
            "type": "app_mention", "channel": ROOM, "channel_type": "channel", "user": ASKER,
            "text": f"<@{socket.web.bot_user}> how are the builds?", "ts": "1710000001.000100",
        }, event_id="Ev0001")
        for _ in range(500):
            if routed:
                break
            await asyncio.sleep(0.01)
        (sent,) = routed
        assert (sent.req_method, sent.channel_id, sent.session_id) == (
            ReqMethod.CHAT_SEND, "slack", f"slack_{TEAM}_{ROOM}_1710000001.000100")
        assert "how are the builds?" in sent.params["query"]
        await channel.send(Message(id=sent.id, type="event", channel_id="slack", session_id=sent.session_id,
                                   params={}, timestamp=time.time(), ok=True, payload={"content": "All green."},
                                   event_type=EventType.CHAT_FINAL))
        for _ in range(500):
            if "All green." in socket.web.shown(ROOM):
                break
            await asyncio.sleep(0.01)
        assert "All green." in socket.web.shown(ROOM)
    finally:
        await channel.stop()
        await started


def test_a_channel_wide_session_in_channels_slack_is_refused_with_the_scope_key(tmp_path, monkeypatch) -> None:
    belle_file(tmp_path, monkeypatch, "platforms: {slack: {enforce_audience: true}}\n")
    with pytest.raises(BelleConfigError) as raised:
        create_slack_channels({"enabled": True, "session": "channel"}, RobotMessageRouter())
    assert str(raised.value) == (
        "JiuwenSwarm channels.slack.session is 'channel', and Belle reads only 'thread' there. Set it to thread,"
        " and set delivery.session in a scope instead: thread or channel. For example:"
        " scopes: [{match: {channel: slack}, delivery: {session: channel}}]"
    )


@pytest.mark.parametrize(("belle", "host", "where"), [
    ("group_chat_mode: all", {}, "Belle config platforms.slack.group_chat_mode"),
    ("session: channel", {}, "Belle config platforms.slack.session"),
    ("", {"optional_reply_mode": "sentinel"}, "JiuwenSwarm channels.slack.optional_reply_mode"),
])
def test_a_setting_that_a_scope_holds_is_refused_on_either_side(tmp_path, monkeypatch, belle, host, where) -> None:
    belle_file(tmp_path, monkeypatch, f"platforms: {{slack: {{enforce_audience: true, {belle}}}}}\n".replace(", }", "}"))
    with pytest.raises(BelleConfigError, match=rf"^{re.escape(where)} is not a setting\. Set delivery\."):
        create_slack_channels({"enabled": True, **host}, RobotMessageRouter())


def test_the_factory_reads_the_selected_belle_file(monkeypatch) -> None:
    monkeypatch.setattr(slack_gateway, "load_belle_config", lambda: {"platforms": {"slack": {"enabled": False}}})
    with pytest.raises(ValueError, match="serves Slack only"):
        create_slack_channels({"enabled": True}, RobotMessageRouter())
