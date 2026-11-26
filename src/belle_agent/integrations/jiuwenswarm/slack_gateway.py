"""Serve Slack conversations through JiuwenSwarm's AgentServer.

The channel runs Belle's conversation host over Belle's Slack connector, as
the Mattermost and Matrix channels do. JiuwenSwarm's ``channels.slack`` keeps
its connection keys, and they join Belle's ``platforms.slack`` first. What
only JiuwenSwarm acts on stays here: the fallback channel of a push, the
group avatar, and the level of the Slack SDK's logs.
"""

import logging
from collections.abc import Mapping
from typing import Any

from belle_agent.config import BelleConfigError
from belle_agent.host import host_from_config
from belle_agent.integrations.jiuwenswarm.channel_turns import JiuwenSwarmTurns
from belle_agent.integrations.jiuwenswarm.config import configured_models, load_belle_config
from belle_agent.integrations.jiuwenswarm.conversation_channel import (
    ConversationChannel,
    agent_server_ingest,
    channel_config,
)
from belle_agent.integrations.jiuwenswarm.logs import share_jiuwenswarm_handlers
from belle_agent.integrations.jiuwenswarm.scopes import register_host_channels
from belle_agent.integrations.jiuwenswarm.second_brain_gateway import AgentServerIngest
from belle_agent.integrations.jiuwenswarm.slack_im_adapter import SlackIMPlatformAdapter, apply_avatar_context
from belle_agent.integrations.jiuwenswarm.slack_push import SlackPushes
from belle_agent.integrations.jiuwenswarm.slack_tool_config import slack_tool_config
from belle_agent.paths import resolve_paths
from belle_agent.platforms.slack.config import SLACK_WORKSPACES_KEY, resolve_sdk_log_level
from belle_agent.scopes.schema import SESSION_THREAD

logger = logging.getLogger(__name__)

NAME = "slack"
#: The settings of JiuwenSwarm's group avatar pipeline. The shared host does not read them.
AVATAR_KEYS = ("group_digital_avatar", "my_user_id", "principal_name", "enable_memory")
#: The Slack SDK's loggers, which JiuwenSwarm's handlers show from ``sdk_log_level``.
SDK_LOGGER_NAMES = ("slack_bolt", "slack_sdk")
#: Where a push with no channel of its own goes. A workspace entry may name its own.
DEFAULT_CHANNEL_KEY = "default_channel_id"


class SlackChannel(ConversationChannel):
    """Serve Belle's Slack host through the Gateway."""

    name = NAME

    def __init__(
        self,
        config: Mapping[str, Any],
        router: Any,
        *,
        ingests: AgentServerIngest | None = None,
        avatar: Mapping[str, Any] | None = None,
        default_channels: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(router)
        self.ingests = ingests
        #: JiuwenSwarm's IM pipeline reads the avatar's adapter here.
        self.im_platform_adapter: SlackIMPlatformAdapter | None = None
        self._avatar = dict(avatar or {})
        if self._avatar:
            self.im_platform_adapter = SlackIMPlatformAdapter(
                my_user_id=self._avatar["my_user_id"], principal_name=self._avatar["principal_name"],
                bot_name=self._avatar["bot_name"],
            )
        self.turns = JiuwenSwarmTurns(
            self._route, channel=NAME, chat_key="slack_channel_id", user_key="slack_user_id",
            models=configured_models, prepare=self._prepare if self._avatar else None,
            # The Slack card shows each subagent from the roster.
            subagent_tools=False,
        )
        self.host = host_from_config(config, self.turns, state_dir=resolve_paths().state_dir, ingests=ingests)
        self._default_channels = dict(default_channels or {})
        self._pushes = SlackPushes(lambda: self.host.platform, default_channel_id=self._default_channel)

    def _default_channel(self, workspace: str) -> str:
        """The fallback channel of a push of ``workspace``: the entry's of the workspace it goes to, else the
        connector-wide one."""
        chosen = getattr(self.host.platform, "push_workspace", None)
        label = chosen(workspace) if callable(chosen) else ""
        return self._default_channels.get(label) or self._default_channels.get("", "")

    async def _prepare(self, message: Any) -> None:
        await apply_avatar_context(
            self.im_platform_adapter, message, principal_user_id=self._avatar["my_user_id"],
            enable_memory=self._avatar["enable_memory"], bot_user_id=getattr(self.host.platform, "bot_user_id", ""),
        )

    async def push(self, msg: Any, routing_target: Any) -> bool:
        return await self._pushes.push(msg, routing_target)


def _avatar_settings(section: dict[str, Any]) -> dict[str, Any]:
    """Take the avatar's settings out of the Slack section. Return them where the avatar is on."""
    settings = {key: section.pop(key, None) for key in AVATAR_KEYS}
    if not settings["group_digital_avatar"]:
        return {}
    if section.get(SLACK_WORKSPACES_KEY) and len([
        entry for entry in section[SLACK_WORKSPACES_KEY] if isinstance(entry, Mapping) and entry.get("enabled") is not False
    ]) > 1:
        raise ValueError("Belle platforms.slack.group_digital_avatar supports one workspace")
    principal = str(settings["my_user_id"] or "").strip()
    if not principal:
        raise BelleConfigError(
            "Belle config platforms.slack.group_digital_avatar is true, and platforms.slack.my_user_id is empty. Set"
            " my_user_id to the Slack user id (U...) of the person the avatar represents, or set"
            " group_digital_avatar to false"
        )
    return {
        "my_user_id": principal, "principal_name": str(settings["principal_name"] or "").strip(),
        "bot_name": str(section.get("bot_name") or "").strip(), "enable_memory": bool(settings["enable_memory"]),
    }


def _default_channels(section: dict[str, Any]) -> dict[str, str]:
    """Take the push fallback channels out of the Slack section, by workspace entry label. ``""`` is connector-wide."""
    defaults = {"": str(section.pop(DEFAULT_CHANNEL_KEY, "") or "").strip()}
    entries = section.get(SLACK_WORKSPACES_KEY)
    if isinstance(entries, list):
        section[SLACK_WORKSPACES_KEY] = [dict(entry) if isinstance(entry, Mapping) else entry for entry in entries]
        for index, entry in enumerate(section[SLACK_WORKSPACES_KEY]):
            if isinstance(entry, dict) and (own := str(entry.pop(DEFAULT_CHANNEL_KEY, "") or "").strip()):
                defaults[f"platforms.{NAME}.{SLACK_WORKSPACES_KEY}[{index}]"] = own
    return defaults


def _host_session(section: dict[str, Any]) -> None:
    """Take JiuwenSwarm's ``channels.slack.session`` out of the section. Only ``thread``, the host's default, fits.

    JiuwenSwarm's config template sets ``thread``. A conversation's session is a scope's ``delivery.session``.
    """
    value = section.pop("session", None)
    if value is None or str(value).strip().lower() == SESSION_THREAD:
        return
    raise BelleConfigError(
        f"JiuwenSwarm channels.slack.session is {value!r}, and Belle reads only {SESSION_THREAD!r} there. Set it to"
        f" {SESSION_THREAD}, and set delivery.session in a scope instead: thread or channel. For example:"
        " scopes: [{match: {channel: slack}, delivery: {session: channel}}]"
    )


def share_sdk_logs(section: dict[str, Any]) -> None:
    """Show the Slack SDK's records in JiuwenSwarm's logs, from ``sdk_log_level``, which the host does not read."""
    level = logging.getLevelName(resolve_sdk_log_level(section))
    section.pop("sdk_log_level", None)
    for name in SDK_LOGGER_NAMES:
        share_jiuwenswarm_handlers(name).setLevel(level)


def create_slack_channels(host_config: dict[str, Any], router: Any) -> list[SlackChannel]:
    """Create the Gateway's Slack channel from JiuwenSwarm's ``channels.slack`` and Belle's ``platforms.slack``."""
    belle = load_belle_config()
    section = slack_tool_config({"channels": {"slack": host_config}}, belle)
    if section.get("enabled") is False:
        logger.info("channels.slack.enabled is false: the Slack channel is off")
        return []
    # The scopes may name JiuwenSwarm's own channels, such as web.
    register_host_channels()
    _host_session(section)
    share_sdk_logs(section)
    avatar = _avatar_settings(section)
    defaults = _default_channels(section)
    config = channel_config({**belle, "platforms": {**(belle.get("platforms") or {}), NAME: section}}, NAME)
    return [SlackChannel(
        config, router, ingests=agent_server_ingest(belle, NAME), avatar=avatar, default_channels=defaults,
    )]
