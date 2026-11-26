"""Wire JiuwenSwarm channels to AgentServer second-brain ingestion."""

import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from jiuwenswarm.extensions.sdk.agent_server import request_agent_unary, shares_gateway_directory
from jiuwenswarm.extensions.sdk.workspace_paths import get_agent_sessions_dir

from belle_agent.backend import read_data_uri
from belle_agent.integrations.jiuwenswarm.config import load_belle_config
from belle_agent.platforms.slack.file_transfer import safe_path_component, unique_path
from belle_agent.second_brain.hosted import SecondBrain
from belle_agent.second_brain.links import extract_urls
from belle_agent.second_brain.paths import second_brain_config

logger = logging.getLogger(__name__)


def wire_brain_ingest_hook(channel: Any, agent_client: Any) -> None:
    """Install the hook only when AgentServer shares Gateway's sessions directory."""
    setter = getattr(channel, "set_brain_ingest_hook", None)
    if setter is None:
        return

    try:
        config = load_belle_config()
    except Exception as exc:  # noqa: BLE001
        logger.warning("[ChannelManager] cannot read Belle config for second_brain: %s", exc)
        return
    if not second_brain_config(config).get("enabled") or agent_client is None:
        return

    if not shares_gateway_directory(agent_client):
        logger.info(
            "[ChannelManager] second-brain ingest is not wired for %s: the"
            " AgentServer does not share this Gateway's filesystem",
            getattr(channel, "channel_id", "?"),
        )
        return

    platform = str(getattr(channel, "channel_id", "") or "").strip() or "im"

    async def _brain_hook(params: dict[str, Any]) -> dict[str, Any]:
        ok, payload = await request_agent_unary(
            agent_client=agent_client,
            method="brain.ingest",
            params=params,
            channel_id=platform,
            label="brain.ingest",
            # A Gateway timeout would not stop AgentServer summarization.
        )
        if not ok:
            raise RuntimeError(str(payload.get("error") or "brain.ingest failed"))
        return payload

    setter(_brain_hook)


class AgentServerIngest(SecondBrain):
    """Ingest what a message of the host carries through the AgentServer's ``brain.ingest``.

    The Gateway selects the conversations, as ``second_brain.ingest.channels`` says. The AgentServer reads,
    summarizes and indexes. A file is staged where the AgentServer reads uploads, and removed after.
    Nothing is ingested until ``bind_agent_client`` finds an AgentServer that shares this directory.
    """

    def __init__(self, config: Mapping[str, Any], *, channel_id: str) -> None:
        super().__init__(config, None)
        self.channel_id = channel_id
        self._hook: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None

    def set_brain_ingest_hook(self, hook: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None) -> None:
        self._hook = hook

    def bind_agent_client(self, agent_client: Any) -> None:
        wire_brain_ingest_hook(self, agent_client)

    @property
    def available(self) -> bool:
        return self._hook is not None

    async def ingest(self, text: str, files: Sequence[Mapping[str, Any]], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
        results = []
        for entry in files:
            name = str(entry.get("name") or "document")
            results.append(await self._attempt(name, self._ingest_staged(entry, name, meta)))
        for url in extract_urls(text):
            results.append(await self._attempt(url, self._offer({"kind": "link", "url": url, "slack": dict(meta)})))
        return results

    async def _ingest_staged(self, entry: Mapping[str, Any], name: str, meta: Mapping[str, Any]) -> dict[str, Any]:
        mime, data = read_data_uri(str(entry.get("uri") or ""))
        folder = get_agent_sessions_dir() / safe_path_component(f"{self.channel_id}_brain", "brain") / "uploads"
        folder.mkdir(parents=True, exist_ok=True)
        path = unique_path(folder / safe_path_component(name, "document"))
        path.write_bytes(data)
        try:
            return await self._offer({
                "kind": "file", "path": str(path), "filename": name, "mime_type": mime, "slack": dict(meta),
            })
        finally:
            path.unlink(missing_ok=True)

    async def _offer(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._hook is None:
            raise RuntimeError("no AgentServer takes second-brain ingests")
        return dict(await self._hook(params) or {})
