"""Scope readers share Belle's configuration and validation."""

import pytest
from belle_agent.config import BelleConfigError

from belle_agent.integrations.jiuwenswarm import scope_permissions


def test_malformed_belle_scopes_fail_the_tool_permission_reader(tmp_path, monkeypatch):
    import jiuwenswarm.common.config as config_module

    path = tmp_path / "belle.yaml"
    path.write_text("platforms: {slack: {enforce_audience: true}}\nscopes: {}\n", encoding="utf-8")
    monkeypatch.setenv("BELLE_AGENT_CONFIG", str(path))
    monkeypatch.setattr(
        config_module, "get_config",
        lambda: {"channels": {}},
    )
    scope_permissions.reset_cache()
    with pytest.raises(BelleConfigError, match="scopes"):
        scope_permissions.runtime_scopes()
