"""Warn when Slack cron jobs or heartbeats have no delivery channel."""

import logging
from contextlib import contextmanager
from collections.abc import Iterator
from typing import Any

import pytest

pytestmark = pytest.mark.usefixtures("cron_hooks")

from belle_agent.integrations.jiuwenswarm.slack_push import (
    delivery_is_reachable,
    resolve_delivery,
    warn_if_heartbeat_relay_unreachable,
)
from jiuwenswarm.gateway.cron.controller import CronController
from belle_agent.integrations.jiuwenswarm.slack_routing import (
    warn_if_slack_cron_delivery_unreachable,
)
from jiuwenswarm.gateway.cron.store import CronJobStore

_SLACK_CHANNEL = "C-ONE"
_SLACK_SESSION = f"slack_T-TEAM_{_SLACK_CHANNEL}_U-ONE"
_WEB_SESSION = "web_42"

_SLACK_ROUTING_LOGGER = "belle_agent.integrations.jiuwenswarm.slack_routing"
_SLACK_CONNECT_LOGGER = "belle_agent.integrations.jiuwenswarm.slack_push"


@contextmanager
def _captured(logger_name: str) -> Iterator[list[logging.LogRecord]]:
    """Records emitted by one logger, taken off that logger directly.

    Not ``caplog``: the handler pytest installs sits on the root logger, so what
    it sees depends on whether this package's loggers propagate -- which is a
    property of whatever configured logging first, not of the code under test. A
    warning test that passes or fails on that is worse than no test.
    """
    records: list[logging.LogRecord] = []
    logger = logging.getLogger(logger_name)
    handler = logging.Handler()
    handler.emit = records.append  # type: ignore[method-assign]
    previous_level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)
    try:
        yield records
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)


def _messages(records: list[logging.LogRecord], level: int) -> list[str]:
    return [r.getMessage() for r in records if r.levelno == level]


@pytest.fixture
def slack_default(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Set the host's default Slack channel during a test."""
    import jiuwenswarm.common.config as config_module

    def _set(value: str = "") -> None:
        monkeypatch.setattr(
            config_module,
            "get_config",
            lambda: {"channels": {"slack": {"default_channel_id": value}}},
        )

    _set("")
    return _set


class _StubScheduler:
    async def reload(self) -> None:
        return None

    async def project_execution_allowed(self, project_id: str, user_id: str) -> bool:
        return True


@pytest.fixture
def controller(tmp_path: Any) -> CronController:
    return CronController(
        store=CronJobStore(path=tmp_path / "cron_jobs.json"),
        scheduler=_StubScheduler(),
    )


def _create_params(**overrides: Any) -> dict[str, Any]:
    params: dict[str, Any] = {
        "name": "digest",
        "cron_expr": "0 0 9 * * ? *",
        "timezone": "Asia/Shanghai",
        "description": "summarise the channel",
        "targets": "slack",
    }
    params.update(overrides)
    return params


# ── The predicate, on the ladder itself ──────────────────────────────────────


def test_the_predicate_runs_the_real_ladder() -> None:
    """Each rung answers, in order, and rung 4 is the producers' only fallback."""
    assert resolve_delivery(
        metadata={"slack_channel_id": "C-META", "slack_thread_ts": "1.2"},
        session_id=_SLACK_SESSION,
        default_channel_id="C-FALLBACK",
    ) == ("C-META", "1.2")
    assert resolve_delivery(
        session_id="slack_T_C-SESS_1712345678.000100",
        default_channel_id="C-FALLBACK",
    ) == ("C-SESS", "1712345678.000100")
    assert resolve_delivery(
        session_id=_WEB_SESSION, default_channel_id=" C-FALLBACK "
    ) == ("C-FALLBACK", "")

    assert delivery_is_reachable(session_id=_SLACK_SESSION)
    assert not delivery_is_reachable(session_id=_WEB_SESSION)
    assert delivery_is_reachable(
        session_id=_WEB_SESSION, default_channel_id="C-FALLBACK"
    )
    # A heartbeat has no session at all, so rung 4 is all it can ever reach.
    assert not delivery_is_reachable(session_id=None)
    assert delivery_is_reachable(
        session_id=None, default_channel_id="C-FALLBACK"
    )


def test_a_session_named_by_channel_alone_is_deliverable() -> None:
    """Rung 3 reads every form of Slack session id, target or no target.

    The ladder parses the session id with the cron package's parser rather than
    a second copy, so a session belonging to a channel itself resolves to that
    channel's root instead of falling through to the operator's blanket
    fallback.
    """
    assert resolve_delivery(
        session_id=f"slack_T-TEAM_{_SLACK_CHANNEL}", default_channel_id="C-FALLBACK"
    ) == (_SLACK_CHANNEL, "")
    assert delivery_is_reachable(
        session_id=f"slack_T-TEAM_{_SLACK_CHANNEL}"
    )


# ── 1. At cron creation ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_slack_job_with_a_slack_session_does_not_warn(
    controller: CronController, slack_default: Any
) -> None:
    with _captured(_SLACK_ROUTING_LOGGER) as records:
        created = await controller.create_job(
            _create_params(session_id=_SLACK_SESSION),
            request_channel_id="slack",
            request_session_id=_SLACK_SESSION,
        )

    assert created["session_id"] == _SLACK_SESSION
    assert not [m for m in _messages(records, logging.WARNING) if "delivery" in m]


@pytest.mark.asyncio
async def test_a_slack_job_with_no_slack_session_and_no_fallback_warns(
    controller: CronController, slack_default: Any
) -> None:
    """The web/TUI case: targets says Slack, nothing says which conversation."""
    with _captured(_SLACK_ROUTING_LOGGER) as records:
        created = await controller.create_job(
            _create_params(session_id=_WEB_SESSION),
            request_channel_id="web",
            request_session_id=_WEB_SESSION,
        )

    # Warned, not refused: the job exists and keeps everything it was given.
    assert created["targets"] == "slack"
    assert created["session_id"] == _WEB_SESSION
    warnings = [m for m in _messages(records, logging.WARNING) if "delivery" in m]
    assert len(warnings) == 1
    assert "targets Slack but no delivery channel can be resolved" in warnings[0]
    assert _WEB_SESSION in warnings[0]
    assert "channels.slack.default_channel_id is unset" in warnings[0]


@pytest.mark.asyncio
async def test_the_same_job_does_not_warn_once_a_fallback_exists(
    controller: CronController, slack_default: Any
) -> None:
    slack_default("C-FALLBACK")
    with _captured(_SLACK_ROUTING_LOGGER) as records:
        await controller.create_job(
            _create_params(session_id=_WEB_SESSION),
            request_channel_id="web",
            request_session_id=_WEB_SESSION,
        )

    assert not [m for m in _messages(records, logging.WARNING) if "delivery" in m]


@pytest.mark.asyncio
async def test_a_job_targeting_another_channel_is_not_this_predicates_business(
    controller: CronController, slack_default: Any
) -> None:
    with _captured(_SLACK_ROUTING_LOGGER) as records:
        await controller.create_job(
            _create_params(targets="web", session_id=_WEB_SESSION),
            request_channel_id="web",
            request_session_id=_WEB_SESSION,
        )

    assert not [m for m in _messages(records, logging.WARNING) if "delivery" in m]


@pytest.mark.asyncio
async def test_repointing_an_existing_job_at_slack_warns(
    controller: CronController, slack_default: Any
) -> None:
    """The edit that breaks a working job without touching its session.

    ``targets`` moves to Slack, the session stays whatever the web panel had.
    Nothing in the patch mentions a channel, so nothing but this warning marks
    the moment the job stopped being deliverable.
    """
    created = await controller.create_job(
        _create_params(targets="web", session_id=_WEB_SESSION),
        request_channel_id="web",
        request_session_id=_WEB_SESSION,
    )

    with _captured(_SLACK_ROUTING_LOGGER) as records:
        patched = await controller.update_job(
            created["id"],
            {"targets": "slack"},
            request_channel_id="web",
            request_session_id=_WEB_SESSION,
        )

    assert patched["targets"] == "slack"
    warnings = [m for m in _messages(records, logging.WARNING) if "delivery" in m]
    assert len(warnings) == 1
    assert created["id"] in warnings[0]


def test_a_reachability_check_that_itself_fails_stays_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A warning may never be the thing that breaks a job write."""
    import jiuwenswarm.common.config as config_module

    class _Hostile(dict):
        def get(self, *args: Any, **kwargs: Any) -> Any:
            raise RuntimeError("config went away mid-read")

    monkeypatch.setattr(
        config_module, "get_config", lambda: _Hostile({"channels": {}})
    )
    with _captured(_SLACK_ROUTING_LOGGER) as records:
        assert (
            warn_if_slack_cron_delivery_unreachable(
                targets="slack", session_id=_WEB_SESSION, job_id="job-x"
            )
            is False
        )
    assert any(
        "could not check Slack delivery reachability" in m
        for m in _messages(records, logging.WARNING)
    )


# ── 2. At startup, folded into the per-channel summary ───────────────────────


def test_a_heartbeat_aimed_at_slack_with_no_fallback_warns() -> None:
    with _captured(_SLACK_CONNECT_LOGGER) as records:
        message = warn_if_heartbeat_relay_unreachable(
            heartbeat_target="slack", default_channel_id=""
        )

    assert "no Slack channel receives a heartbeat" in message
    assert message in _messages(records, logging.WARNING)


@pytest.mark.parametrize(
    ("heartbeat_target", "default_channel_id"),
    [
        ("web", ""),
        ("", ""),
        (None, ""),
        ("tui", ""),
        # Aimed at Slack, but rung 4 answers.
        ("slack", "C-FALLBACK"),
        ("SLACK", "C-FALLBACK"),
    ],
)
def test_a_deliverable_heartbeat_says_nothing(
    heartbeat_target: Any, default_channel_id: str
) -> None:
    with _captured(_SLACK_CONNECT_LOGGER) as records:
        assert (
            warn_if_heartbeat_relay_unreachable(
                heartbeat_target=heartbeat_target,
                default_channel_id=default_channel_id,
            )
            == ""
        )
    assert not _messages(records, logging.WARNING)
