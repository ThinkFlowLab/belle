"""Every shipped example configuration, and every YAML sample of the guides, holds up against Belle's rules."""

import re
from pathlib import Path

import pytest
import yaml

from belle_agent.config import load_config
from belle_agent.platforms.base import create_platform
from belle_agent.platforms.slack.config import refuse_scope_settings

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "examples/config").glob("*.yaml"))
GUIDES = sorted([*(ROOT / "docs").rglob("*.md"), *(ROOT / "containers").rglob("*.md"), ROOT / "README.md"])
FENCE = re.compile(r"^```ya?ml\n(.*?)^```", re.MULTILINE | re.DOTALL)
SAMPLES = [
    pytest.param(text, id=f"{path.relative_to(ROOT)}#{number}")
    for path in GUIDES
    for number, text in enumerate(FENCE.findall(path.read_text(encoding="utf-8")), start=1)
]


@pytest.mark.parametrize("example", EXAMPLES, ids=lambda path: path.name)
def test_every_example_loads_and_builds_its_slack_connector(example: Path, monkeypatch) -> None:
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-synthetic")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-synthetic")
    config = load_config(example)
    if "slack" in (config.get("platforms") or {}):
        # The connector refuses what the loader leaves to it, such as a setting that a scope holds.
        assert create_platform(config, "slack").name == "slack"


@pytest.mark.parametrize("text", SAMPLES)
def test_every_yaml_sample_of_the_guides_parses_and_sets_no_refused_slack_key(text: str) -> None:
    sample = yaml.safe_load(text)
    platforms = sample.get("platforms") if isinstance(sample, dict) else None
    slack = platforms.get("slack") if isinstance(platforms, dict) else None
    if isinstance(slack, dict):
        refuse_scope_settings(slack)
