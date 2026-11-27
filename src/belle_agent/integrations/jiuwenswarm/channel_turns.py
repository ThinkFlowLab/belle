"""Run Belle conversation turns through JiuwenSwarm's Gateway.

The host's backend port, over the Gateway's message bus. A turn is one
``chat.send`` request routed to the AgentServer, and the Gateway's events for
that request are the turn's events. The AgentServer holds the agent, its
tools and its permission rail, so nothing here serves a tool.
"""

import asyncio
import logging
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from jiuwenswarm.extensions.sdk.host_types import EventType, Message, ReqMethod
from jiuwenswarm.extensions.sdk.permission_options import REJECT, is_keep_planning_value, resolve_permission_action
from jiuwenswarm.extensions.sdk.workspace_paths import get_agent_sessions_dir

from belle_agent.backend import (
    CATALOG_EXPERTS,
    CATALOG_MODELS,
    CATALOG_SKILLS,
    CATALOG_SUBAGENTS,
    DUPLICATE,
    EVENT_COMPACTION,
    EVENT_FAILED,
    EVENT_INTERRUPTED,
    EVENT_QUESTION,
    EVENT_REASONING,
    EVENT_STEP,
    EVENT_SUBAGENT_UPDATE,
    EVENT_SUCCEEDED,
    EVENT_TEXT_DELTA,
    EVENT_TODO,
    EVENT_TOOL_CALLED,
    EVENT_TOOL_RESULT,
    NOT_ANSWERED,
    OP_ANSWER,
    OP_CANCEL,
    OP_CATALOG,
    Answer,
    BackendCapabilities,
    BackendError,
    Catalog,
    ExpertDetail,
    PeekHistoryPart,
    Question,
    QuestionClosed,
    ToolHost,
    TurnEvent,
    TurnRequest,
    TurnScope,
    read_data_uri,
    refused_by_host,
)
from belle_agent.integrations.jiuwenswarm.step_text import StepText
from belle_agent.models import ConfiguredModels
from belle_agent.platforms.slack.activity import compression_event, todo_snapshot, tool_call_event, tool_result_event
from belle_agent.platforms.slack.file_transfer import (
    attachment_params,
    describe_downloaded_attachments,
    safe_path_component,
    unique_path,
)
from belle_agent.platforms.slack.questions import QuestionPresenter, extract_request
from belle_agent.silence import REPLY_OPTIONAL_KEY, SILENCE_UNSTORED_KEY

logger = logging.getLogger(__name__)

#: The question sources whose answer resumes a paused turn as a new request.
RESUME_SOURCES = frozenset({"ask_user_interrupt", "confirm_interrupt", "permission_interrupt", "evolution_interrupt"})
#: The question sources that ask for an approval, which JiuwenSwarm refuses on its reject option.
APPROVAL_SOURCES = frozenset({"confirm_interrupt", "permission_interrupt", "evolution_interrupt"})
#: Request metadata that names the request of this channel's turns that it belongs to: its events carry it back.
REQUEST_ID_KEY = "belle_request_id"
#: How many request ids each process remembers, to refuse a second run of one.
MAX_SEEN_REQUESTS = 4096
#: How long one catalog kind waits for the AgentServer. Below the host's wait for the whole catalog, so that a kind
#: that does not answer leaves the other kinds, and the models, read.
CATALOG_KIND_SECONDS = 4.0

Route = Callable[[Message], Awaitable[None]]
#: The AgentServer request behind each catalog kind: its method, its parameters and the reply field that lists it.
CATALOG_REQUESTS: Mapping[str, tuple[ReqMethod, dict[str, Any], str]] = {
    CATALOG_SKILLS: (ReqMethod.SKILLS_LIST, {}, "skills"),
    CATALOG_EXPERTS: (ReqMethod.AGENT_TEMPLATES_LIST, {"filter": "local"}, "templates"),
    CATALOG_SUBAGENTS: (ReqMethod.SUBAGENTS_LIST, {}, "subagents"),
}
#: The tools that run a subagent. Their ``chat.subtask_update`` events report it as well.
SUBAGENT_TOOLS = frozenset({"task_tool", "subagent_spawn", "subagent_wait"})
#: What a ``context.compression_state`` event tells of its pass, as ``EVENT_COMPACTION`` names it.
_COMPACTION_FIELDS = ("processor", "before", "saved", "duration_ms", "error")
#: Reads a JiuwenSwarm question's options: each label and the value its answer sends.
_PRESENTER = QuestionPresenter(action_id_prefix="", option_style=lambda intent, value: "", logger=logger)


def _rejects(value: str) -> bool:
    """Whether a JiuwenSwarm option refuses an approval. "Keep planning" also resolves to a reject, and asks more."""
    return resolve_permission_action(value) == REJECT and not is_keep_planning_value(value)


def _entry_problem(kind: str, entry: Any) -> str:
    """Say why one entry of a catalog kind is not of the form that Belle reads, or nothing."""
    if kind == CATALOG_SUBAGENTS:
        return "" if isinstance(entry, str) else f"is a {type(entry).__name__}, not a subagent name"
    if not isinstance(entry, Mapping):
        return f"is a {type(entry).__name__}, not a mapping"
    if kind == CATALOG_EXPERTS and entry.get("installed") is True and not str(
        entry.get("packageName") or entry.get("id") or ""
    ).strip():
        return "is an installed expert with neither packageName nor id"
    return ""


def turn_params(scope: TurnScope, *, default_model: str = "") -> dict[str, Any]:
    """The request parameters that apply a turn's scope, as the AgentServer reads them."""
    params: dict[str, Any] = {"agent_template_name": scope.expert}
    if scope.subagents_available is not None:
        params["agent_subagents_available"] = sorted(scope.subagents_available)
    if scope.skills_available is not None:
        params["agent_skills_available"] = sorted(scope.skills_available)
    if scope.skills_unavailable:
        params["agent_skills_unavailable"] = sorted(scope.skills_unavailable)
    if scope.skills_required:
        params["agent_skills_required"] = list(scope.skills_required)
    if scope.subagent_required is not None:
        name, task = scope.subagent_required
        params["agent_subagent_required"] = {"name": name, "task": task}
    # The AgentServer keeps the last model of a session otherwise.
    if model := scope.model or default_model:
        params["model_name"] = model
    return params


def save_files(request: TurnRequest) -> list[dict[str, Any]]:
    """Write a turn's files where the AgentServer reads uploads, as the records the Slack channel sends."""
    if not request.files:
        return []
    folder = get_agent_sessions_dir() / safe_path_component(request.conversation, "default") / "uploads"
    folder.mkdir(parents=True, exist_ok=True)
    records = []
    for entry in request.files:
        mime, data = read_data_uri(str(entry.get("uri") or ""))
        name = str(entry.get("name") or "attachment")
        path = unique_path(folder / safe_path_component(name, "attachment"))
        path.write_bytes(data)
        records.append({
            "type": "image" if mime.startswith("image/") else "document",
            "filename": path.name,
            "original_filename": name,
            "path": str(path),
            "mime_type": mime,
            "size_bytes": len(data),
        })
    return records


def _described(description: Any) -> str:
    """An expert's description: its text, or the English text of a translated one."""
    if isinstance(description, Mapping):
        description = description.get("en") or description.get("zh") or ""
    return description if isinstance(description, str) else ""


def _question_problem(question: Mapping[str, Any], options: Sequence[Any]) -> str:
    """Say why a JiuwenSwarm question cannot be put to a person as asked, or nothing."""
    seen: set[str] = set()
    for option in options:
        if option.label in seen:
            # An answer names its option by label, so two options of one label cannot be told apart.
            return f"two of its options have the label {option.label!r}. Give each option a label of its own"
        seen.add(option.label)
    declared = question.get("inputs")
    if declared is None:
        return ""
    if not isinstance(declared, list):
        return f"its inputs is {type(declared).__name__}. Give a list of field declarations"
    for index, entry in enumerate(declared):
        if not isinstance(entry, (Mapping, str)):
            return (f"input {index} is {type(entry).__name__}. Give a mapping with a type and a label, or the name of"
                    " a type")
    return ""


def _content(msg: Message) -> str:
    payload = msg.payload if isinstance(msg.payload, Mapping) else {}
    content = payload.get("content")
    if isinstance(content, Mapping):
        content = content.get("output", "")
    if content is None and isinstance(msg.params, Mapping):
        content = msg.params.get("content")
    return str(content or "")


@dataclass
class _Pending:
    """A question of the AgentServer, as the person sees it."""

    source: str
    text: str
    #: Each option's value, by the label its button shows.
    values: Mapping[str, str]


@dataclass
class _Running:
    request: TurnRequest
    events: asyncio.Queue[TurnEvent] = field(default_factory=asyncio.Queue)
    #: The ids whose events belong to this turn: its own, then each resume of it.
    ids: set[str] = field(default_factory=set)
    #: The request whose final ends the turn: the latest resume, or the turn's own.
    current: str = ""
    questions: dict[str, _Pending] = field(default_factory=dict)
    #: A tool ran since the last text: the next text is a new model call.
    stepped: bool = False
    #: The answer text of each of the turn's requests, by request id.
    texts: dict[str, StepText] = field(default_factory=dict)
    #: The turn has ended: an answer to one of its questions is not sent, since a resume would run outside any turn.
    #: Set at once on every end. An answer checks it and is routed under ``lock``, which the end of the turn takes
    #: before it forgets the turn, so an answer is either sent before the end or refused after it.
    closed: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class JiuwenSwarmTurns:
    """The backend port over JiuwenSwarm's Gateway. ``route`` hands a request to the Gateway."""

    def __init__(
        self,
        route: Route,
        *,
        channel: str,
        chat_key: str,
        user_key: str,
        models: Callable[[], ConfiguredModels] = ConfiguredModels,
        session_id: Callable[[str], str] = str,
        prepare: Callable[[Message], Awaitable[None]] | None = None,
        subagent_tools: bool = True,
    ) -> None:
        self._route_message = route
        self._channel = channel
        self._chat_key = chat_key
        self._user_key = user_key
        self._models = models
        self._session_id = session_id
        #: What adds a channel's own fields to a turn's ``chat.send`` request before it is routed.
        self._prepare = prepare
        #: Report the calls of ``SUBAGENT_TOOLS`` as tool events. A channel that shows the roster of subagents shows
        #: each subagent once without them.
        self._subagent_tools = subagent_tools
        self._running: dict[str, _Running] = {}
        self._seen: OrderedDict[tuple[str, str], None] = OrderedDict()
        #: The requests that wait for one reply, such as a catalog, by request id.
        self._replies: dict[str, asyncio.Future[Message]] = {}
    async def _route(self, msg: Message) -> None:
        await self._route_message(msg)

    def routed(self, msg: Message) -> bool:
        """Whether an event answers a request of this channel's turns, such as a late event of a turn that ended.

        The Gateway gives each event of a request that request's metadata, which names the request.
        """
        metadata = msg.metadata if isinstance(msg.metadata, Mapping) else {}
        return bool(msg.id) and metadata.get(REQUEST_ID_KEY) == str(msg.id)

    def capabilities(self) -> BackendCapabilities:
        """What a turn here applies and reports."""
        return BackendCapabilities(
            backend="jiuwenswarm",
            operations=frozenset({OP_CANCEL, OP_ANSWER, OP_CATALOG}),
            # Not "tools": a request of a channel extension carries no tool levels. The AgentServer settles
            # its own from Belle's scopes, where its permission engine is on.
            scope_fields=frozenset({
                "skills_available", "skills_unavailable", "skills_required", "expert",
                "subagents_available", "subagent_required", "model", "system_additions", "withhold_final", "silence_unstored",
            }),
            reports=frozenset({EVENT_TEXT_DELTA, EVENT_STEP, EVENT_TOOL_CALLED, EVENT_TOOL_RESULT,
                               EVENT_SUBAGENT_UPDATE, EVENT_REASONING, EVENT_TODO, EVENT_COMPACTION}),
            catalog=frozenset({CATALOG_MODELS, *CATALOG_REQUESTS}),
            scheduler="jiuwenswarm",
        )

    async def catalog(self, kinds: Collection[str] | None = None) -> Catalog:
        """The models JiuwenSwarm's configuration names, and the skills, experts and subagents the AgentServer lists.

        Of ``kinds`` only, where it names them: the models are read from the configuration, with no request.
        """
        asked = [kind for kind in CATALOG_REQUESTS if kinds is None or kind in kinds]
        results = await asyncio.gather(*(self._listed(kind) for kind in asked), return_exceptions=True)
        if cancelled := next((result for result in results if isinstance(result, asyncio.CancelledError)), None):
            raise cancelled
        listed = dict(zip(asked, results, strict=True))
        # Each kind stands on its own: one the AgentServer does not list leaves the others, and the models, read.
        # A person reads the reason: Belle's own words, never those of a transport error, which can name a host.
        unread = {kind: str(result) if isinstance(result, BackendError) else f"JiuwenSwarm did not list its {kind}"
                  for kind, result in listed.items() if isinstance(result, BaseException)}
        for kind, result in listed.items():
            if isinstance(result, BaseException):
                logger.warning("%s could not list its %s: %s", self._channel, kind, type(result).__name__)
        skills, experts, subagents = (
            result if isinstance(result := listed.get(kind, []), list) else [] for kind in CATALOG_REQUESTS
        )
        # The host lists an expert by name. The AgentServer lists each template, installed or not.
        installed = {
            name: ExpertDetail(_described(item.get("displayDescription")), item.get("connection_state") == "connected")
            for item in experts if item.get("installed") is True
            if (name := str(item.get("packageName") or item.get("id") or "").strip())
        }
        return Catalog(
            skills=tuple(skills),
            experts=tuple(installed),
            expert_details=installed,
            subagents=tuple(subagents),
            models=self._models(),
            unread=unread,
        )

    async def _listed(self, kind: str) -> list[Any]:
        """Ask the AgentServer for one catalog kind, and return its entries."""
        method, params, key = CATALOG_REQUESTS[kind]
        request_id = f"{self._channel}-catalog-{uuid.uuid4().hex}"
        reply: asyncio.Future[Message] = asyncio.get_running_loop().create_future()
        self._replies[request_id] = reply
        try:
            await self._route(Message(
                id=request_id, type="req", channel_id=self._channel, session_id=None, params=dict(params),
                timestamp=time.time(), ok=True, req_method=method, is_stream=False, metadata={},
            ))
            msg = await asyncio.wait_for(reply, CATALOG_KIND_SECONDS)
        except TimeoutError:
            raise BackendError(f"JiuwenSwarm did not list its {kind}: {method.value} had no answer in"
                               f" {CATALOG_KIND_SECONDS:g} s") from None
        finally:
            del self._replies[request_id]
        listed = msg.payload.get(key) if isinstance(msg.payload, Mapping) else None
        if not msg.ok or not isinstance(listed, list):
            raise BackendError(f"JiuwenSwarm did not list its {kind}: {method.value} answered no {key} list")
        # The whole list is refused, not the entry alone: a list read without it would be told as complete.
        for index, entry in enumerate(listed):
            if problem := _entry_problem(kind, entry):
                raise BackendError(f"JiuwenSwarm did not list its {kind}: entry {index} of {method.value} {problem}")
        return listed

    async def start(self, tools: ToolHost) -> None:
        """Nothing to start: the AgentServer serves the tools, and the Gateway is running."""

    def shutting_down(self) -> None:
        """Nothing to do: a reader that leaves sends no cancel, so the AgentServer continues the turn unread."""

    async def close(self) -> None:
        """End each running turn: the channel stopped."""
        for running in self._running.values():
            running.closed = True
            running.events.put_nowait(TurnEvent(EVENT_FAILED, text="The channel stopped before the turn ended."))

    def _message(self, request: TurnRequest, request_id: str, method: ReqMethod, params: dict[str, Any], *, stream: bool) -> Message:
        metadata = {**request.metadata, REQUEST_ID_KEY: request_id}
        return Message(
            id=request_id,
            type="req",
            channel_id=self._channel,
            session_id=self._session_id(request.conversation),
            params=params,
            timestamp=time.time(),
            ok=True,
            chat_id=str(metadata.get(self._chat_key) or ""),
            user_id=str(metadata.get(self._user_key) or ""),
            req_method=method,
            is_stream=stream,
            metadata=metadata,
        )

    async def _prepared(self, message: Message) -> Message:
        if self._prepare is not None:
            await self._prepare(message)
        return message

    def request_message(self, request: TurnRequest) -> Message:
        """The ``chat.send`` request of one turn."""
        text = "\n\n".join(part for part in (request.text, *request.scope.system_additions) if part.strip())
        saved = save_files(request)
        if saved:
            text = describe_downloaded_attachments(text, saved)
        params: dict[str, Any] = {"content": text, "query": text}
        params.update(turn_params(request.scope, default_model=self._models().default))
        if saved:
            params["files"] = attachment_params(saved)
            params["media_items"] = saved
        message = self._message(request, request.request_id, ReqMethod.CHAT_SEND, params, stream=True)
        if request.scope.withhold_final or request.scope.silence_unstored:
            # The AgentServer keeps a silent final out of the session's history.
            message.metadata[REPLY_OPTIONAL_KEY] = True
            message.metadata[SILENCE_UNSTORED_KEY] = True
        return message

    async def run_turn(self, request: TurnRequest) -> AsyncIterator[TurnEvent]:
        """Route the turn's request, then yield its events up to the terminal one."""
        key = (request.conversation, request.request_id)
        if key in self._seen:
            yield TurnEvent(EVENT_FAILED, data={DUPLICATE: True})
            return
        self._seen[key] = None
        while len(self._seen) > MAX_SEEN_REQUESTS:
            self._seen.popitem(last=False)
        running = _Running(request, ids={request.request_id}, current=request.request_id)
        self._running[request.conversation] = running
        try:
            await self._route(await self._prepared(self.request_message(request)))
            while True:
                event = await running.events.get()
                yield event
                if event.terminal:
                    return
        finally:
            running.closed = True
            # After an answer that is being sent: it reaches the AgentServer before the turn is forgotten.
            async with running.lock:
                if self._running.get(request.conversation) is running:
                    del self._running[request.conversation]

    def deliver(self, msg: Message) -> bool:
        """Take an event of a running turn. Return whether one of them owns it."""
        request_id = str(msg.id or "")
        if (reply := self._replies.get(request_id)) is not None:
            if msg.type == "res" and not reply.done():
                reply.set_result(msg)
            return True
        running = next((turn for turn in self._running.values()
                        if request_id in turn.ids and msg.session_id == self._session_id(turn.request.conversation)), None)
        if running is None:
            return False
        for event in self._events(running, msg):
            if event.terminal:
                # Closed at once: an answer that comes before the reader takes this end sends nothing.
                running.closed = True
            running.events.put_nowait(event)
        return True

    def _events(self, running: _Running, msg: Message) -> list[TurnEvent]:
        kind, payload = msg.event_type, msg.payload if isinstance(msg.payload, Mapping) else {}
        if kind == EventType.CHAT_DELTA:
            if not _content(msg):
                return []
            if str(payload.get("source_chunk_type") or "").lower() == "llm_reasoning":
                # Distinct from answer text so peeks (and platforms) can style thinking separately.
                return [TurnEvent(EVENT_TEXT_DELTA, text=_content(msg), data={"thinking": True})]
            # A tool ran since the last text, so this text is the next model call's.
            stepped, running.stepped = running.stepped, False
            running.texts.setdefault(str(msg.id or ""), StepText()).add(_content(msg))
            return [TurnEvent(EVENT_STEP)] * stepped + [TurnEvent(EVENT_TEXT_DELTA, text=_content(msg))]
        if kind == EventType.CHAT_TOOL_CALL and (called := tool_call_event(payload)):
            name, call_id, _ = called
            if name in SUBAGENT_TOOLS and not self._subagent_tools:
                return []
            return [TurnEvent(EVENT_TOOL_CALLED, data={"name": name, "call_id": call_id})]
        if kind == EventType.CHAT_TOOL_RESULT and (result := tool_result_event(payload)):
            name, call_id, state = result
            running.stepped = True
            running.texts.setdefault(str(msg.id or ""), StepText()).step()
            if name in SUBAGENT_TOOLS and not self._subagent_tools:
                return []
            return [TurnEvent(EVENT_TOOL_RESULT, data={"name": name, "call_id": call_id, "failed": state == "failed"})]
        if kind == EventType.CHAT_REASONING:
            return [TurnEvent(EVENT_REASONING)]
        if kind == EventType.TODO_UPDATED and (counts := todo_snapshot(payload)) is not None:
            return [TurnEvent(EVENT_TODO, data={"counts": counts})]
        if (body := compression_event(payload)) is not None:
            pass_id, state = str(body.get("operation_id") or "").strip(), str(body.get("status") or "").strip().lower()
            if not pass_id or not state:
                return []
            fields = {key: body[key] for key in _COMPACTION_FIELDS if key in body}
            return [TurnEvent(EVENT_COMPACTION, data={"id": pass_id, "state": state, **fields})]
        if kind == EventType.CHAT_SUBTASK_UPDATE and (subagent_id := payload.get("subagent_id")):
            outcome = str(payload.get("turn_outcome") or "").lower()
            status = str(payload.get("status") or "").lower()
            state = (outcome if outcome in {"completed", "failed", "cancelled"} else
                     "running" if status == "running" else "unreported" if status == "closed" else "")
            if state:
                return [TurnEvent(EVENT_SUBAGENT_UPDATE, data={"id": str(subagent_id),
                                                            "name": payload.get("subagent_type"), "state": state})]
        if kind == EventType.CHAT_ASK_USER_QUESTION:
            return self._question(running, msg)
        if kind == EventType.CHAT_ERROR:
            return [TurnEvent(EVENT_FAILED, text=_content(msg).strip() or "The turn failed in JiuwenSwarm.")]
        paused = any(pending.source in RESUME_SOURCES for pending in running.questions.values())
        if kind == EventType.CHAT_FINAL and str(msg.id or "") == running.current and not paused:
            # A request that paused for an answer ends too. Its resume carries the turn on.
            text = _content(msg)
            if (written := running.texts.get(running.current)) is not None:
                text = written.final(text)
            return [TurnEvent(EVENT_SUCCEEDED, text=text)]
        return []

    def _question(self, running: _Running, msg: Message) -> list[TurnEvent]:
        parsed = extract_request(msg.payload)
        if parsed is None:
            logger.warning("jiuwenswarm question carried nothing to answer: id=%s", msg.id)
            return []
        question_id, source, question, dropped = parsed
        if dropped:
            logger.warning("%s asks question 1 of %d: request_id=%s", self._channel, len(dropped) + 1, question_id)
        options = _PRESENTER.options(question)
        if problem := _question_problem(question, options):
            # The AgentServer waits for an answer that no person can give as asked.
            logger.warning("%s refuses JiuwenSwarm question %s: %s", self._channel, question_id, problem)
            return [TurnEvent(EVENT_FAILED, text=f"JiuwenSwarm asked a question that cannot be shown: {problem}")]
        values = {option.label: option.value for option in options}
        running.questions[question_id] = _Pending(source, _PRESENTER.prompt_text(question), values)
        declared = question.get("inputs") or ()
        return [TurnEvent(EVENT_QUESTION, question=Question(
            id=question_id, text=_PRESENTER.fallback_text(question), options=tuple(values),
            descriptions=tuple(option.description for option in options) if any(o.description for o in options) else (),
            note=str(question.get("note") or "").strip(),
            # A type name alone declares a field of that type, as the Slack presenter reads it.
            inputs=tuple(entry if isinstance(entry, Mapping) else {"type": entry} for entry in declared),
            others=tuple(dropped),
        ))]

    async def answer(self, conversation: str, question_id: str, answer: Answer) -> None:
        """Route a person's answer: a resume of a paused request, or an answer to the question of a tool.

        The host's no selects the reject option of an approval, and no option of another question. The model reads
        ``NOT_ANSWERED`` as the reason. An answer to a turn that has ended, or to a question that no longer waits,
        raises :class:`QuestionClosed` and sends nothing.
        """
        running = self._running.get(conversation)
        if running is None:
            raise QuestionClosed(f"JiuwenSwarm no longer waits on question {question_id}")
        async with running.lock:
            await self._answer(running, question_id, answer)

    async def _answer(self, running: _Running, question_id: str, answer: Answer) -> None:
        pending = None if running.closed else running.questions.get(question_id)
        if pending is None:
            raise QuestionClosed(f"JiuwenSwarm no longer waits on question {question_id}")
        if refused_by_host(answer):
            rejects = pending.source in APPROVAL_SOURCES
            values = [value for value in pending.values.values() if rejects and _rejects(value)][:1]
            reason = NOT_ANSWERED
        else:
            values, reason = [pending.values.get(value, value) for value in answer.values], ""
        params: dict[str, Any] = {
            "request_id": question_id,
            "answers": [{"question": pending.text, "selected_options": values, "custom_input": reason}],
            "source": pending.source,
        }
        resumes = pending.source in RESUME_SOURCES
        request_id = f"{question_id}-answer-{int(time.time() * 1000)}"
        if resumes:
            params.update(query="", supports_user_interaction=True)
            params.update(turn_params(running.request.scope, default_model=self._models().default))
        method = ReqMethod.CHAT_SEND if resumes else ReqMethod.CHAT_ANSWER
        message = self._message(running.request, request_id, method, params, stream=resumes)
        before = running.current
        if resumes:
            # The resume's stream carries the turn on: its events are the turn's from the moment it is sent.
            running.ids.add(request_id)
            running.current = request_id
        try:
            await self._route(message)
        except BaseException:
            # Not sent: the question still waits, for the host to keep.
            running.current = before
            running.ids.discard(request_id)
            raise
        del running.questions[question_id]

    async def cancel(self, conversation: str) -> bool:
        """Cancel the conversation's running request. Its turn ends interrupted."""
        running = self._running.get(conversation)
        if running is None:
            return False
        running.closed = True
        # After an answer that is being sent, so that the cancel also ends what that answer resumed.
        try:
            async with running.lock:
                await self._route(self._message(
                    running.request, f"{running.request.request_id}-cancel", ReqMethod.CHAT_CANCEL,
                    {"intent": "cancel", "session_id": self._session_id(conversation)}, stream=False,
                ))
        finally:
            # Closed, so it ends for its reader too, even when the cancel could not be sent.
            running.events.put_nowait(TurnEvent(EVENT_INTERRUPTED))
        return True

    async def peek_history(self, conversation: str, request_id: str) -> Sequence[PeekHistoryPart]:
        """JiuwenSwarm exposes no on-demand turn transcript for peek catch-up."""
        return ()

