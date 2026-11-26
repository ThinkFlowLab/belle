"""What the Slack connector posts of a push: text that no turn of the host asked for.

Slack is ``tests/slack_transport.py``. What a reader sees is the fake's screen.
"""

import pytest
import pytest_asyncio
from slack_kit import SlackKit

from belle_agent.config import load_config
from belle_agent.platforms.base import create_platform
from belle_agent.platforms.slack.delivery import SlackDeliveryError
from belle_agent.platforms.slack.push import Push
from belle_agent.platforms.slack.streaming import _SLACK_THREAD_DETAILS_MARKER
from belle_agent.scopes import capabilities as scope_capabilities

ROOM = "C0ROOM0001"
RUN = {"run_id": "run-1", "job_name": "Daily digest", "push_at": "2026-11-26T09:00:00Z"}


@pytest_asyncio.fixture
async def connected(monkeypatch, tmp_path):
    slack = SlackKit(monkeypatch)
    registry = scope_capabilities.snapshot_registry()
    started = []

    async def connect(section: str = ""):
        path = tmp_path / "config.yaml"
        path.write_text(f"platforms: {{slack: {{enforce_audience: true{section}}}}}\n", encoding="utf-8")
        platform = create_platform(load_config(path), "slack")

        async def on_inbound(record) -> str:
            return "dispatched:test"

        await platform.start(on_inbound)
        started.append(platform)
        return platform, slack.sockets[-1].web

    yield connect
    for platform in started:
        await platform.stop()
    scope_capabilities.restore_registry(registry)


def _posts(web) -> list[dict]:
    return [kwargs for method, kwargs in web.calls if method == "chat_postMessage"]


async def test_a_run_s_placeholder_posts_its_card_and_its_result_rewrites_that_message(connected):
    platform, web = await connected()

    await platform.push_final(Push(ROOM, run={**RUN, "is_placeholder": True, "status": "running"}), "Working on it.")
    (placeholder,) = _posts(web)
    ts = next(iter(web.screen))
    assert "Daily digest" in str(placeholder["blocks"])

    await platform.push_final(Push(ROOM, run={**RUN, "is_placeholder": False, "status": "succeeded"}), "All quiet.")
    # One message: the placeholder, now the result under its finished card.
    assert len(_posts(web)) == 1
    (update,) = [kwargs for method, kwargs in web.calls if method == "chat_update"]
    assert update["ts"] == ts
    assert "All quiet." in str(update["blocks"])


@pytest.mark.parametrize("ending", ["silent", "streamed"])
async def test_a_run_whose_result_is_silent_or_was_streamed_still_finishes_its_card(connected, ending):
    platform, web = await connected(", enable_streaming: edit")
    await platform.push_final(Push(ROOM, run={**RUN, "is_placeholder": True, "status": "running"}), "Working on it.")
    ts = next(iter(web.screen))
    done = Push(ROOM, key="run-1", run={**RUN, "is_placeholder": False, "status": "succeeded"})
    if ending == "streamed":
        await platform.push_text(done, "All quiet.\n")
    await platform.push_final(done, "" if ending == "silent" else "All quiet.")

    (update,) = [kwargs for method, kwargs in web.calls if method == "chat_update" and kwargs["ts"] == ts]
    # The card no longer says the run is going on.
    assert "Daily digest ended." in update["text"]
    assert str(update["blocks"]) != str(_posts(web)[0]["blocks"])


async def test_a_result_with_no_placeholder_is_posted_and_its_report_sections_thread_under_it(connected):
    platform, web = await connected()

    await platform.push_final(Push(ROOM), f"Summary{_SLACK_THREAD_DETAILS_MARKER}Details")

    root, detail = _posts(web)
    assert (root.get("thread_ts") or "", root["text"]) == ("", "Summary")
    assert (detail["text"], detail["thread_ts"]) == ("Details", next(iter(web.screen)))


async def test_a_push_written_as_it_comes_ends_as_its_final_and_a_silent_one_is_taken_down(connected):
    platform, web = await connected(", enable_streaming: edit")
    push = Push(ROOM, "1710000000.000100", key="hb-1")

    await platform.push_text(push, "Checking the queue.\n")
    await platform.push_text(push, "Nothing waits.", stepped=True)
    await platform.push_final(push, "Checking the queue.\n\nNothing waits.")
    assert web.shown(ROOM) == ["Checking the queue.\n\nNothing waits."]

    silent = Push(ROOM, "1710000000.000100", key="hb-2")
    await platform.push_text(silent, "Let me look.\n")
    await platform.push_final(silent, "")
    assert web.shown(ROOM) == ["Checking the queue.\n\nNothing waits."]


async def test_files_are_uploaded_where_the_push_goes_and_a_missing_file_is_a_failed_delivery(connected, tmp_path):
    platform, web = await connected()
    report = tmp_path / "report.txt"
    report.write_text("numbers", encoding="utf-8")

    await platform.push_files(Push(ROOM, "1710000000.000100"), [(str(report), "Report.txt")])
    (upload,) = web.uploads
    assert (upload["channel"], upload["thread_ts"]) == (ROOM, "1710000000.000100")

    with pytest.raises(SlackDeliveryError, match="file no longer exists"):
        await platform.push_files(Push(ROOM), [(str(tmp_path / "gone.txt"), "gone.txt")])
