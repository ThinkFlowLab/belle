"""What a backend sends to Slack with no turn of this host: a scheduled run's result, a heartbeat, a file.

A push names its conversation and thread. Its text may arrive as deltas before
its final, and is then shown as it is written, as a turn's reply is. A push
that reports a scheduled run carries the run: a placeholder posts the run's
status card, and the run's result rewrites that card.
"""

import logging
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from belle_agent.backend import EVENT_STEP, EVENT_TEXT_DELTA, TurnEvent
from belle_agent.platforms.base import MARK_DONE, InboundMessage
from belle_agent.platforms.slack.cron import (
    CRON_RECORD_TIMEOUT_SECONDS,
    MAX_CRON_RECORDS,
    CronRecord,
    cron_status_record,
)
from belle_agent.platforms.slack.delivery import SlackDeliveryError
from belle_agent.platforms.slack.file_transfer import upload_file
from belle_agent.platforms.slack.streaming import extract_block_request, split_threaded_report
from belle_agent.platforms.slack.text import MAX_SLACK_UPDATE_TEXT_LENGTH, normalize_slack_mrkdwn, split_text

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Push:
    """Where one push goes, and what names its text."""

    conversation: str
    thread: str = ""
    #: The deltas and the final of one push share it.
    key: str = ""
    #: The scheduled run it reports: ``run_id`` and ``job_name``, ``status``, ``is_placeholder`` and ``push_at``.
    run: Mapping[str, Any] | None = field(default=None)


class SlackPush:
    """Post what a backend sends with no turn of this host."""

    def _init_push(self) -> None:
        #: The placeholder message of each scheduled run, by run and conversation, until its result arrives.
        self._cron_records: dict[tuple[str, str], CronRecord] = {}

    def _push_inbound(self, push: Push) -> InboundMessage:
        """The stand-in message whose reply stream shows the push as it is written."""
        return InboundMessage(
            platform=self.name, workspace="", conversation=push.conversation, message_id=f"push:{push.key}",
            sender="", text="", reply_thread=push.thread or None,
        )

    async def push_text(self, push: Push, delta: str, *, stepped: bool = False, workspace: str = "") -> None:
        """Show one delta of a push. ``stepped`` says it starts another model call's text, a paragraph below."""
        if not push.key or not self._streams_replies():
            return
        inbound = self._push_inbound(push)
        if stepped:
            await self._show_reply(inbound, TurnEvent(EVENT_STEP))
        await self._show_reply(inbound, TurnEvent(EVENT_TEXT_DELTA, text=delta))

    async def push_final(self, push: Push, text: str, *, workspace: str = "") -> None:
        """Post a push's final, as the end of what was shown of it, or rewriting its run's status card.

        An empty final takes down what was shown and posts nothing. A run's status card is finished all the same.
        """
        if self._client is None:
            raise SlackDeliveryError("Slack client is not connected", channel_id=push.conversation)
        content, block_request = extract_block_request(text)
        streamed = push.key and await self._end_reply(self._push_inbound(push), MARK_DONE, content)
        channel_id, thread_ts = push.conversation, push.thread
        run = {"cron": dict(push.run)} if push.run else None
        if streamed or not content.strip():
            # The result is shown where it was written, or there is none: the card says only how the run ended.
            await self._finish_cron_card(cron_status_record(run, channel_id, "", self._cron_records), push)
            return
        cron = cron_status_record(run, channel_id, content, self._cron_records)
        root_update_ts = cron.anchor_ts if cron is not None else ""
        first_limit = MAX_SLACK_UPDATE_TEXT_LENGTH if root_update_ts else 0
        parts = [part for part in (normalize_slack_mrkdwn(part) for part in split_threaded_report(content)) if part]
        report = len(parts) > 1 and not thread_ts
        if report:
            # Keep report sections apart, and thread every section after the first.
            chunks = split_text(parts[0], first_limit)
            for part in parts[1:]:
                chunks.extend(split_text(part))
        else:
            chunks = split_text("\n\n".join(parts), first_limit)
        if not chunks:
            return
        blocks, kind = self._root_blocks_and_kind_for(chunks[0], block_request, cron)
        sent, root_ts, error = await self._post_root(
            channel_id=channel_id, text=chunks[0], thread_ts=thread_ts, update_ts=root_update_ts,
            chunk_index=1, chunk_total=len(chunks), blocks=blocks, block_kind=kind, cron=cron,
        )
        if not sent:
            raise SlackDeliveryError(error, channel_id=channel_id, chunks_sent=0, chunks_total=len(chunks))
        continuation = root_ts if report or (cron is not None and not thread_ts) else thread_ts
        await self._post_chunks(chunks, channel_id=channel_id, thread_ts=continuation, block_request=block_request, start=1)

    async def _finish_cron_card(self, cron: Any, push: Push) -> None:
        """Rewrite a run's placeholder card with how the run ended, where a placeholder was posted."""
        if cron is None or cron.card is None or not cron.anchor_ts:
            return
        text = f"{push.run.get('job_name') or 'The scheduled run'} ended." if push.run else "The scheduled run ended."
        blocks, kind = self._root_blocks_and_kind_for(text, None, cron)
        sent, _, error = await self._post_root(
            channel_id=push.conversation, text=text, thread_ts=push.thread, update_ts=cron.anchor_ts,
            chunk_index=1, chunk_total=1, blocks=blocks, block_kind=kind, cron=cron,
        )
        if not sent:
            raise SlackDeliveryError(error, channel_id=push.conversation, chunks_sent=0, chunks_total=1)

    def _remember_cron_record(self, cron: Any, message_ts: str) -> None:
        """Keep a posted placeholder so that its run's result rewrites it. The oldest goes past the bound."""
        stale = time.monotonic() - CRON_RECORD_TIMEOUT_SECONDS
        for key in [key for key, record in self._cron_records.items() if record.touched_at < stale]:
            del self._cron_records[key]
        while len(self._cron_records) >= MAX_CRON_RECORDS:
            self._cron_records.pop(min(self._cron_records, key=lambda key: self._cron_records[key].touched_at))
        self._cron_records[(cron.run_id, cron.channel_id)] = CronRecord(cron.run_id, cron.channel_id, message_ts)

    async def push_files(self, push: Push, files: Sequence[tuple[str, str]], *, workspace: str = "") -> None:
        """Upload each file, by its path and the name it is shown with. Stop at the first that fails."""
        if self._client is None:
            raise SlackDeliveryError("Slack client is not connected", channel_id=push.conversation)
        for index, (path, name) in enumerate(files):
            if Path(path).is_file():
                sent, error = await upload_file(
                    self._client, channel_id=push.conversation, thread_ts=push.thread, path=path, filename=name,
                    file_index=index + 1, file_total=len(files), retry_limit=3, logger=logger,
                )
            else:
                sent, error = False, f"file no longer exists: {path}"
            if not sent:
                raise SlackDeliveryError(
                    error, channel_id=push.conversation, chunks_sent=index, chunks_total=len(files), unit="files",
                )
