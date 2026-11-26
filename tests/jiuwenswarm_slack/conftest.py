"""Shared Slack test fixtures."""

import asyncio

import pytest


@pytest.fixture
def cron_hooks(monkeypatch):
    from openjiuwen.core.runner.callback.framework import AsyncCallbackFramework

    from belle_agent.integrations.jiuwenswarm.extensions.agent_plugin import extension
    from jiuwenswarm.extensions.registry import ExtensionRegistry

    registry = ExtensionRegistry(AsyncCallbackFramework(), {}, None)
    asyncio.run(extension.register_extensions(registry))
    monkeypatch.setattr(ExtensionRegistry, "_instance", registry)
