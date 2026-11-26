"""Deliver to Slack what JiuwenSwarm sends with no turn of the host: cron runs, heartbeats and files.

A push is a Gateway event whose request no turn of the host routed. Its
destination comes from the routing target, then the request metadata, then
the cron session id, then ``default_channel_id``.
"""

import logging
from collections import OrderedDict
from collections.abc import Callable, Mapping
from typing import Any

from jiuwenswarm.extensions.sdk.channel_runtime import RoutingTarget, SlackDeliveryTarget
from jiuwenswarm.extensions.sdk.host_types import EventType, Message

from belle_agent.integrations.jiuwenswarm.channel_turns import _content
from belle_agent.integrations.jiuwenswarm.slack_routing import parse_slack_cron_session
from belle_agent.integrations.jiuwenswarm.step_text import StepText
from belle_agent.platforms.slack.activity import tool_result_event
from belle_agent.platforms.slack.cron import cron_payload
from belle_agent.platforms.slack.delivery import SlackDeliveryError
from belle_agent.platforms.slack.file_transfer import outgoing_files
from belle_agent.platforms.slack.history_policy import METADATA_TEAM_KEY
from belle_agent.platforms.slack.identity import slack_team_id_from_session
from belle_agent.platforms.slack.push import Push
from belle_agent.silence import is_no_reply_sentinel, may_become_no_reply

logger = logging.getLogger(__name__)

#: Request metadata that posts a cron run's result at the channel's top level.
POST_AS_ROOT_KEY = "post_as_root"
#: How many pushes keep the answer text of their model calls until their final. A push whose final never comes, as
#: when the Gateway restarts during a run, would otherwise keep its text for the life of the process: past this
#: bound the oldest is dropped, and its final, if it comes, is posted as it is written.
MAX_PUSH_TEXTS = 256
#: The workspace that a session id built from no workspace names.
_NO_WORKSPACE = "default"


def parse_slack_session(session_id: Any) -> tuple[str, str, str]:
    """Return the ``(workspace, channel_id, thread_ts)`` that a Slack session id names, or empty strings."""
    channel_id, thread = parse_slack_cron_session(session_id)
    if not channel_id:
        return "", "", ""
    team = slack_team_id_from_session(session_id)
    return ("" if team == _NO_WORKSPACE else team), channel_id, thread


def resolve_delivery(
    *, delivery: Any = None, metadata: Mapping[str, Any] | None = None, session_id: Any = None, default_channel_id: Any = "",
) -> tuple[str, str]:
    """Return the channel and thread of a push: by its target, its metadata, its session, then the default."""
    meta = metadata or {}
    if isinstance(delivery, SlackDeliveryTarget) and (channel_id := str(delivery.target_channel_id or "").strip()):
        return channel_id, str(delivery.thread_ts or "").strip()
    if channel_id := str(meta.get("slack_channel_id") or "").strip():
        return channel_id, str(meta.get("slack_thread_ts") or "").strip()
    _, channel_id, thread = parse_slack_session(session_id)
    if channel_id:
        return channel_id, thread
    return str(default_channel_id or "").strip(), ""


def delivery_is_reachable(*, session_id: Any = None, default_channel_id: Any = "") -> bool:
    """Whether a push of this session, with no target and no metadata, has a channel."""
    return bool(resolve_delivery(session_id=session_id, default_channel_id=default_channel_id)[0])


class SlackPushes:
    """Translate the Gateway's pushes for the Slack platform. ``platform`` is read at each push."""

    def __init__(self, platform: Callable[[], Any], *, default_channel_id: Callable[[str], str] = lambda workspace: "") -> None:
        self._platform = platform
        #: The fallback channel of a push of a workspace.
        self._default_channel_id = default_channel_id
        #: The answer text of each push whose final has not come, by request id, oldest first.
        self._texts: OrderedDict[str, StepText] = OrderedDict()
        #: The text of each push's current model call that could still be the silence token, and whether it starts
        #: a new paragraph. ``None`` once it cannot be. Dropped with its push's text.
        self._unsure: dict[str, tuple[str | None, bool]] = {}

    def _push(self, msg: Message, routing_target: RoutingTarget | None) -> tuple[Push, str] | None:
        metadata = msg.metadata or {}
        workspace = str(metadata.get(METADATA_TEAM_KEY) or "").strip() or parse_slack_session(msg.session_id)[0]
        channel_id, thread = resolve_delivery(
            delivery=routing_target.delivery if routing_target is not None else None,
            metadata=metadata, session_id=msg.session_id, default_channel_id=self._default_channel_id(workspace),
        )
        if not channel_id:
            return None
        if metadata.get(POST_AS_ROOT_KEY):
            thread = ""
        return Push(channel_id, thread, key=str(msg.id or ""), run=cron_payload(msg.payload)), workspace

    def _text(self, request_id: str) -> StepText:
        if (text := self._texts.get(request_id)) is None:
            text = self._texts[request_id] = StepText()
            while len(self._texts) > MAX_PUSH_TEXTS:
                self._unsure.pop(self._texts.popitem(last=False)[0], None)
        return text

    async def push(self, msg: Message, routing_target: RoutingTarget | None) -> bool:
        """Deliver one event of a push. Return whether it was a kind that a push delivers."""
        kind, request_id = msg.event_type, str(msg.id or "")
        if kind == EventType.CHAT_TOOL_RESULT and tool_result_event(msg.payload) is not None:
            self._text(request_id).step()
            return True
        if kind not in (EventType.CHAT_DELTA, EventType.CHAT_FINAL, EventType.CHAT_ERROR, EventType.CHAT_FILE):
            return False
        if kind == EventType.CHAT_DELTA and str((msg.payload or {}).get("source_chunk_type") or "").lower() == "llm_reasoning":
            # What the model thinks is no part of what it posts.
            return True
        target = self._push(msg, routing_target)
        if target is None:
            # The Gateway shows a cron push that raises as a failed run.
            raise SlackDeliveryError(
                "no target channel resolved from the routing target, the message metadata, the session id, or"
                " default_channel_id. Set channels.slack.default_channel_id, or with several workspaces"
                " platforms.slack.workspaces[i].default_channel_id for the pushes of that workspace"
            )
        push, workspace = target
        if kind == EventType.CHAT_FILE:
            files = outgoing_files(msg.payload)
            if not files:
                logger.warning("slack push: a chat.file event carried no usable file entries: id=%s", request_id)
                return True
            await self._platform().push_files(push, files, workspace=workspace)
        elif kind == EventType.CHAT_DELTA:
            if delta := _content(msg):
                await self._push_delta(push, request_id, delta, workspace)
        else:
            self._unsure.pop(request_id, None)
            written = self._texts.pop(request_id, None)
            text = written.final(_content(msg)) if written is not None else _content(msg)
            # A run that chose silence posts nothing, and what was shown of it is taken down.
            text = "" if is_no_reply_sentinel(text.strip()) else text
            await self._platform().push_final(push, text, workspace=workspace)
        return True

    async def _push_delta(self, push: Push, request_id: str, delta: str, workspace: str) -> None:
        """Show a delta once its model call's text cannot be the silence token, as a host turn does."""
        stepped = self._text(request_id).add(delta)
        held, paragraph = self._unsure.get(request_id, ("", False))
        if stepped:
            # The text before a new model call is no final, and so shown, unless it is the token itself.
            if held and not is_no_reply_sentinel(held):
                await self._platform().push_text(push, held, stepped=paragraph, workspace=workspace)
            held, paragraph = "", True
        if held is None:
            await self._platform().push_text(push, delta, stepped=paragraph, workspace=workspace)
            paragraph = False
        else:
            held += delta
            if not may_become_no_reply(held):
                await self._platform().push_text(push, held, stepped=paragraph, workspace=workspace)
                held, paragraph = None, False
        self._unsure[request_id] = (held, paragraph)


HEARTBEAT_SLACK_UNREACHABLE_MESSAGE = (
    "heartbeat.target=slack, and no Slack channel receives a heartbeat: a heartbeat relay carries no conversation"
    " or workspace of its own, and either no default_channel_id is set, or several Slack workspaces are served and a"
    " heartbeat names none of them. With one workspace, set channels.slack.default_channel_id or its"
    " platforms.slack.workspaces entry's default_channel_id, or point heartbeat.target at another channel."
)


def warn_if_heartbeat_relay_unreachable(*, heartbeat_target: Any, default_channel_id: Any) -> str:
    """Warn if a Slack heartbeat has no destination. Return the warning."""
    if str(heartbeat_target or "").strip().lower() != "slack":
        return ""
    if delivery_is_reachable(session_id=None, default_channel_id=default_channel_id):
        return ""
    logger.warning(HEARTBEAT_SLACK_UNREACHABLE_MESSAGE)
    return HEARTBEAT_SLACK_UNREACHABLE_MESSAGE
