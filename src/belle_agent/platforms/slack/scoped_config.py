"""Slack trigger modes and composed conversation settings."""

import logging
from collections.abc import Mapping
from typing import Any, Protocol

from belle_agent.admission import policy as admission_policy
from belle_agent.platforms.slack.events import normalize_event_policy
from belle_agent.scopes import (
    Scope,
)
from belle_agent.scopes.settings import (
    ConversationOverride as SlackChannelOverride,
)
from belle_agent.scopes.settings import (
    sections_as_override as _sections_as_override,
)
from belle_agent.scopes.settings import (
    settled_override as _settled_override,
)

logger = logging.getLogger(__name__)


CHAT_TYPE_PUBLIC_CHANNEL = "channel"

GROUP_MODE_MENTION = "mention"
GROUP_MODE_REPLY = "reply"
GROUP_MODE_ALL = "all"
GROUP_MODE_OFF = "off"

# Triggers must be decidable from the inbound payload before a turn starts.
TRIGGER_MENTION = "mention"
TRIGGER_REPLY = admission_policy.TRIGGER_REPLY
TRIGGER_ALL = admission_policy.MODE_ALL
TRIGGER_URL = admission_policy.MODE_URL
TRIGGER_HAS_FILE = admission_policy.MODE_HAS_FILE
CHANNEL_MODE_TRIGGERS = (
    TRIGGER_MENTION,
    TRIGGER_REPLY,
    TRIGGER_ALL,
    TRIGGER_URL,
    TRIGGER_HAS_FILE,
)

# Event turns have no inbound message, so this is a label, not a mode trigger.
TRIGGER_EVENT = "event"

# app_mention has its own listener. Both mention and all claim that route.
MENTION_ROUTE_TRIGGERS: frozenset[str] = frozenset({TRIGGER_MENTION, TRIGGER_ALL})


# How the legacy single-string group_chat_mode reads as a trigger set. "reply"
# and "all" include "mention" because Slack delivers mentions on a separate
# app_mention subscription that neither of those modes switches off, and "off"
# is the empty set. The table is Slack's alone: Telegram's modes are exclusive,
# so the same strings there would map to {reply} and {all}, and unifying the two
# would silently change what live Telegram bots answer.
_LEGACY_MODE_TRIGGERS: dict[str, frozenset[str]] = {
    GROUP_MODE_MENTION: frozenset({TRIGGER_MENTION}),
    GROUP_MODE_REPLY: frozenset({TRIGGER_MENTION, TRIGGER_REPLY}),
    GROUP_MODE_ALL: frozenset({TRIGGER_MENTION, TRIGGER_ALL}),
    GROUP_MODE_OFF: frozenset(),
}

class SlackScopeConfig(Protocol):
    """Fields used to settle Slack conversation scopes."""

    scopes: tuple[Scope, ...]
    group_chat_mode: str
    conversation_overrides: dict[str, SlackChannelOverride]
    platform_override: SlackChannelOverride

def resolve_group_chat_mode(raw: Any) -> str:
    """Normalize the mode, including YAML booleans for unquoted ``off``."""
    if isinstance(raw, bool):
        return GROUP_MODE_OFF if raw is False else GROUP_MODE_MENTION
    return str(raw or "").strip().lower()


def _slack_layer0_triggers(group_chat_mode: Any) -> frozenset[str]:
    """Seed scope trigger composition from the platform's group-chat mode."""
    mode = resolve_group_chat_mode(group_chat_mode)
    return _LEGACY_MODE_TRIGGERS.get(mode, _LEGACY_MODE_TRIGGERS[GROUP_MODE_MENTION])


def _as_trigger_set(value: Any) -> frozenset[str]:
    """Convert a settled mode without splitting a bare string into letters."""
    if isinstance(value, str):
        return _LEGACY_MODE_TRIGGERS.get(value.strip().lower(), frozenset())
    if isinstance(value, (frozenset, set, list, tuple)):
        return frozenset(str(item) for item in value)
    return frozenset()


def sections_as_override(
    sections: Mapping[str, Mapping[str, Any]],
) -> SlackChannelOverride:
    """Apply Slack trigger and event vocabularies to composed settings."""
    return _sections_as_override(
        sections, parse_mode=_as_trigger_set, parse_events=normalize_event_policy,
    )


def settled_override(
    config: SlackScopeConfig,
    channel_id: str,
    *,
    user_id: str = "",
    chat_type: str = "",
    workspace: str = "",
) -> SlackChannelOverride:
    """Resolve scoped settings for one Slack conversation and sender."""
    return _settled_override(
        config.scopes, channel_id, channel="slack",
        conversation_overrides=config.conversation_overrides,
        platform_override=config.platform_override,
        layer0={"mode": _slack_layer0_triggers(config.group_chat_mode)},
        convert=sections_as_override, user_id=user_id,
        chat_type=chat_type, workspace=workspace,
    )
