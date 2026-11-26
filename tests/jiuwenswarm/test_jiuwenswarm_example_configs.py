"""Every shipped example configuration starts Belle's JiuwenSwarm Slack channel beside JiuwenSwarm's own settings."""

import sys
from pathlib import Path

import pytest
import yaml
from jiuwenswarm.gateway.channel_manager.base import RobotMessageRouter

sys.path.append(str(Path(__file__).resolve().parents[1] / "conformance"))

from slack_kit import SlackKit  # noqa: E402

from belle_agent.integrations.jiuwenswarm.slack_gateway import create_slack_channels  # noqa: E402
from belle_agent.platforms.slack.connector import SlackPlatform  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
#: ``channels.slack`` as JiuwenSwarm's config template and Belle's JiuwenSwarm image write it.
JIUWENSWARM_SLACK = {
    "bot_token": None, "app_token": None, "allow_from": [], "allowed_channel_ids": [], "default_channel_id": None,
    "reply_in_thread": True, "session": "thread", "enabled": True,
}
EXAMPLES = [
    path for path in sorted((ROOT / "examples/config").glob("*.yaml"))
    if "slack" in ((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("platforms") or {})
]


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda path: path.name)
def test_every_example_with_slack_starts_the_channel(example: Path, monkeypatch, tmp_path) -> None:
    SlackKit(monkeypatch)
    monkeypatch.setenv("BELLE_AGENT_CONFIG_FILE", str(example))
    monkeypatch.setenv("BELLE_AGENT_STATE_DIR", str(tmp_path / "state"))
    (channel,) = create_slack_channels(dict(JIUWENSWARM_SLACK), RobotMessageRouter())
    assert isinstance(channel.host.platform, SlackPlatform)
