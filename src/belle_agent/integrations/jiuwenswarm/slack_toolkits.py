"""Belle's Slack toolkits on JiuwenSwarm's AgentServer.

Each toolkit is the OpenJiuwen binding of the shared one, with the workspace
clients of this process, the AgentServer's sessions directory and the cron
origin of a scheduled run.
"""

from collections.abc import Callable, Mapping
from typing import Any

from belle_agent.config import platform_section
from belle_agent.integrations.jiuwenswarm.config import load_belle_config
from belle_agent.integrations.jiuwenswarm.slack_tool_config import slack_tool_config
from belle_agent.integrations.jiuwenswarm.slack_tool_context import SlackCronHistoryMixin, SlackCronPostMixin
from belle_agent.integrations.openjiuwen.tools import (
    bookmarks,
    canvases,
    directory,
    history,
    home_tab,
    lists,
    pins,
    post,
    reactions,
    scheduled,
    search,
)
from belle_agent.platforms.slack.history import SlackWorkspaceClients as _BelleWorkspaceClients
from belle_agent.platforms.slack.identity import slack_team_id_from_session
from belle_agent.platforms.slack.scope_policy import resolve_bot_name
from belle_agent.platforms.slack.search import _CONFIG_ENABLED_KEY, SLACK_ACTION_TOKEN_KEY


def get_agent_sessions_dir():
    from jiuwenswarm.extensions.sdk.workspace_paths import get_agent_sessions_dir as get_dir

    return get_dir()


def _slack_tool_config() -> dict[str, Any]:
    from jiuwenswarm.extensions.sdk.host_config import get_config

    settings = get_config() or {}
    return slack_tool_config(settings, load_belle_config())


class SlackWorkspaceClients(_BelleWorkspaceClients):
    def __init__(self, client_factory: Callable[[str], Any] | None = None) -> None:
        super().__init__(client_factory=client_factory, config_loader=_slack_tool_config)


_SHARED_WORKSPACE_CLIENTS = SlackWorkspaceClients()


def shared_slack_workspaces() -> SlackWorkspaceClients:
    return _SHARED_WORKSPACE_CLIENTS


class SlackSessionTeamMixin:
    def _request_team_id(self, metadata=None) -> str:
        return super()._request_team_id(metadata) or slack_team_id_from_session(self._runtime_session_id())


class _SharedSlackWorkspacesMixin:
    def __init__(self, **kwargs: Any) -> None:
        kwargs["workspaces"] = kwargs.get("workspaces") or shared_slack_workspaces()
        super().__init__(**kwargs)


class SlackHistoryToolkit(SlackSessionTeamMixin, SlackCronHistoryMixin, history.SlackHistoryToolkit):
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("workspaces", shared_slack_workspaces())
        kwargs.setdefault("sessions_dir_provider", lambda: get_agent_sessions_dir())
        super().__init__(**kwargs)


class SlackPostToolkit(SlackCronPostMixin, post.SlackPostToolkit):
    def __init__(self, **kwargs: Any) -> None:
        kwargs.setdefault("workspaces", shared_slack_workspaces())
        kwargs.setdefault("bot_name_resolver", resolve_bot_name)
        super().__init__(**kwargs)


class SlackBookmarkToolkit(_SharedSlackWorkspacesMixin, bookmarks.SlackBookmarkToolkit):
    pass


class SlackCanvasToolkit(_SharedSlackWorkspacesMixin, canvases.SlackCanvasToolkit):
    pass


class SlackDirectoryToolkit(_SharedSlackWorkspacesMixin, directory.SlackDirectoryToolkit):
    pass


class SlackHomeTabToolkit(_SharedSlackWorkspacesMixin, home_tab.SlackHomeTabToolkit):
    pass


class SlackListToolkit(_SharedSlackWorkspacesMixin, lists.SlackListToolkit):
    pass


class SlackPinToolkit(_SharedSlackWorkspacesMixin, pins.SlackPinToolkit):
    pass


class SlackReactionToolkit(_SharedSlackWorkspacesMixin, reactions.SlackReactionToolkit):
    pass


class SlackScheduledToolkit(_SharedSlackWorkspacesMixin, scheduled.SlackScheduledToolkit):
    pass


class SlackSearchToolkit(_SharedSlackWorkspacesMixin, search.SlackSearchToolkit):
    pass


def slack_search_enabled(config: Mapping[str, Any] | None = None) -> bool:
    """Read the operator's search setting for this request."""
    if config is None:
        config = load_belle_config()
    return bool((platform_section(config, "slack") or {}).get(_CONFIG_ENABLED_KEY, True))


def slack_search_request_metadata(channel_id: str | None, metadata: Mapping[str, Any] | None) -> dict[str, Any]:
    """Require a Slack turn with an action token and search enabled."""
    if str(channel_id or "").strip().lower() != "slack":
        return {}
    if not isinstance(metadata, Mapping):
        return {}
    if not str(metadata.get(SLACK_ACTION_TOKEN_KEY) or "").strip():
        return {}
    if not slack_search_enabled():
        return {}
    return dict(metadata)
