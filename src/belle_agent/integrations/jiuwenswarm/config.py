"""Combine Belle settings with JiuwenSwarm channel settings."""

import logging
from collections.abc import Mapping
from typing import Any

from belle_agent.config import BelleConfigError, load_config
from belle_agent.integrations.jiuwenswarm.slack_tool_config import slack_tool_config
from belle_agent.models import ConfiguredModels
from belle_agent.paths import selected_config_file
from belle_agent.platforms.slack.config import (
    SLACK_WORKSPACES_KEY,
)
from belle_agent.second_brain.paths import ALL_CHANNELS, PUBLIC_CHANNELS

logger = logging.getLogger(__name__)


def load_belle_config() -> dict[str, Any]:
    """Read the selected Belle file, or use defaults when none is configured."""
    return load_config(selected_config_file())


def check_belle_config() -> None:
    """Refuse a Belle setting that Belle does not apply on JiuwenSwarm.

    Each Belle extension calls this first when JiuwenSwarm loads it, so every JiuwenSwarm process refuses at start.
    """
    from belle_agent.host.attached_sessions import attached_session_settings

    if attached_session_settings(load_belle_config()).expire_after_idle_hours is not None:
        raise BelleConfigError(
            "Belle config attached_sessions.expire_after_idle_hours must be disabled on JiuwenSwarm: "
            "Belle does not yet delete the session of a JiuwenSwarm chat place"
        )


def configured_models() -> ConfiguredModels:
    """Read resolvable model names and aliases.

    Return no known model names on read failure so callers leave overrides unchanged.
    """
    try:
        from jiuwenswarm.extensions.sdk.host_config import get_default_models

        names: list[str] = []
        aliases: list[str] = []
        alias_pairs: list[tuple[str, str]] = []
        for entry in get_default_models():
            if not isinstance(entry, Mapping):
                continue
            mcc = entry.get("model_client_config")
            mcc = mcc if isinstance(mcc, Mapping) else {}
            name = str(mcc.get("model_name") or "").strip()
            if not name:
                # The adapter skips a nameless entry outright, so there is
                # nothing here a request could ask for.
                continue
            if name not in names:
                names.append(name)
            alias = str(entry.get("alias") or "").strip()
            if alias and alias != name and alias not in aliases:
                aliases.append(alias)
                alias_pairs.append((alias, name))
        return ConfiguredModels(tuple(names), tuple(aliases), tuple(alias_pairs))
    except Exception:
        logger.warning(
            "channels.slack could not read models.defaults to check the model"
            " names written in scopes; leaving them unchecked",
            exc_info=True,
        )
        return ConfiguredModels()


#: The wildcard entry in ``second_brain.ingest.channels``.
BRAIN_ALL_CHANNELS = ALL_CHANNELS

#: The entry in ``second_brain.ingest.channels`` for every public channel.
#: Not a Slack id -- those are upper case -- so it cannot shadow one.
BRAIN_PUBLIC_CHANNELS = PUBLIC_CHANNELS


def slack_default_channel_id_from_config(
    config: Mapping[str, Any] | None = None,
) -> str:
    """Return the channel that a push naming no workspace and no channel goes to, as the Slack channel finds it.

    With one workspace that is its entry's ``default_channel_id``, else the connector-wide one. With several, a push
    that names no workspace goes to none of them, so this is empty. Empty too after a read failure, so callers warn.
    """
    mapping: Any = config
    if mapping is None:
        try:
            from jiuwenswarm.extensions.sdk.host_config import get_config

            mapping = get_config() or {}
        except Exception as exc:  # noqa: BLE001 - a warning may not break a start.
            logger.warning(
                "channels.slack.default_channel_id could not be read, treating"
                " it as unset: %s",
                exc,
            )
            return ""
    slack = slack_tool_config(mapping, load_belle_config())
    blocks = slack.get(SLACK_WORKSPACES_KEY) if isinstance(slack, Mapping) else None
    entries = [block for block in blocks if isinstance(block, Mapping) and block.get("enabled") is not False] \
        if isinstance(blocks, (list, tuple)) else []
    if len(entries) > 1:
        return ""
    own = str(entries[0].get("default_channel_id") or "").strip() if entries else ""
    return own or str(slack.get("default_channel_id") or "").strip()
