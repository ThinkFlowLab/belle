"""The host's turns run as Gateway requests: what a turn sends, and what its events become."""

import asyncio
import time
from dataclasses import replace

import pytest
from jiuwenswarm.extensions.sdk.host_types import EventType, Message, ReqMethod

from belle_agent.backend import (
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
    Answer,
    QuestionClosed,
    TurnRequest,
    TurnScope,
)
from belle_agent.commands.grammar import experts_text, installed_experts
from belle_agent.commands.surface import CATALOG_KIND_UNREAD
from belle_agent.host import REFUSED_ANSWER
from belle_agent.integrations.jiuwenswarm import channel_turns
from belle_agent.integrations.jiuwenswarm.channel_turns import JiuwenSwarmTurns
from belle_agent.models import ConfiguredModels
from belle_agent.silence import REPLY_OPTIONAL_KEY, SILENCE_UNSTORED_KEY

METADATA = {"mattermost_channel_id": "c" * 26, "mattermost_user_id": "a" * 26, "mattermost_server": ""}
SESSION = "mattermost_direct_" + "c" * 26
TURN_KEYS = {"channel": "mattermost", "chat_key": "mattermost_channel_id", "user_key": "mattermost_user_id"}


def request(request_id: str = "p1", **fields) -> TurnRequest:
    return TurnRequest(conversation=SESSION, request_id=request_id, text="hello", metadata=METADATA, **fields)


def event(request_id: str, kind: EventType, payload: dict) -> Message:
    return Message(id=request_id, type="event", channel_id="mattermost", session_id=SESSION, params={},
                   timestamp=time.time(), ok=True, payload=payload, event_type=kind)


class Gateway:
    """What the channel routes, in order."""

    def __init__(self) -> None:
        self.routed: list[Message] = []

    async def route(self, msg: Message) -> None:
        self.routed.append(msg)


async def started(turns: JiuwenSwarmTurns, gateway: Gateway, turn: TurnRequest):
    """A turn whose request has reached the Gateway."""
    events = turns.run_turn(turn)
    first = asyncio.ensure_future(events.__anext__())
    while not gateway.routed:
        await asyncio.sleep(0)
    return events, first


def test_a_request_carries_the_scope_the_text_and_the_conversation() -> None:
    turns = JiuwenSwarmTurns(Gateway().route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    assert turns.capabilities().scheduler == "jiuwenswarm"
    scope = TurnScope(
        expert="helper", skills_available=frozenset({"b", "a"}), skills_required=("a",),
        subagents_available=frozenset({"r"}), system_additions=("Reply to the sender.",), withhold_final=True,
    )
    msg = turns.request_message(request(scope=scope))
    assert (msg.channel_id, msg.session_id, msg.chat_id, msg.user_id) == ("mattermost", SESSION, "c" * 26, "a" * 26)
    assert (msg.req_method, msg.is_stream, msg.id) == (ReqMethod.CHAT_SEND, True, "p1")
    assert msg.params["query"] == msg.params["content"] == "hello\n\nReply to the sender."
    assert {key: msg.params[key] for key in msg.params if key not in ("query", "content")} == {
        "agent_template_name": "helper", "agent_skills_available": ["a", "b"], "agent_skills_required": ["a"],
        "agent_subagents_available": ["r"], "model_name": "deep",
    }
    assert msg.metadata[REPLY_OPTIONAL_KEY] is msg.metadata[SILENCE_UNSTORED_KEY] is True


def test_a_scope_model_comes_before_the_default_and_an_empty_expert_clears_one() -> None:
    turns = JiuwenSwarmTurns(Gateway().route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    params = turns.request_message(request(scope=TurnScope(model="fast"))).params
    assert (params["model_name"], params["agent_template_name"]) == ("fast", "")
    assert SILENCE_UNSTORED_KEY not in turns.request_message(request()).metadata


def test_an_unstored_silence_keeps_a_silent_final_out_of_the_session() -> None:
    turns = JiuwenSwarmTurns(Gateway().route, **TURN_KEYS)
    metadata = turns.request_message(request(scope=TurnScope(silence_unstored=True))).metadata
    assert metadata[REPLY_OPTIONAL_KEY] is metadata[SILENCE_UNSTORED_KEY] is True
    assert "silence_unstored" in turns.capabilities().scope_fields


def test_files_are_saved_where_the_agent_server_reads_uploads(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(channel_turns, "get_agent_sessions_dir", lambda: tmp_path)
    files = ({"uri": "data:text/plain;base64,aGk=", "name": "../note.txt"},)
    msg = JiuwenSwarmTurns(Gateway().route, **TURN_KEYS).request_message(request(files=files))
    saved = tmp_path / SESSION / "uploads" / "note.txt"
    assert saved.read_bytes() == b"hi"
    assert msg.params["files"] == {"uploaded_documents": msg.params["media_items"]}
    assert msg.params["media_items"][0]["path"] == str(saved)
    assert str(saved) in msg.params["query"]


async def test_events_of_the_request_become_the_turns_events_up_to_its_final() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    assert not turns.deliver(event("other", EventType.CHAT_DELTA, {"content": "not mine"}))
    for msg in (
        event("p1", EventType.CHAT_DELTA, {"content": "thinking", "source_chunk_type": "llm_reasoning"}),
        event("p1", EventType.CHAT_DELTA, {"content": "Hel"}),
        event("p1", EventType.CHAT_TOOL_CALL, {"tool_call": {"name": "post_message", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_TOOL_RESULT, {"tool_result": {"tool_name": "post_message", "tool_call_id": "t1", "is_error": True}}),
        event("p1", EventType.CHAT_DELTA, {"content": "lo"}),
        event("p1", EventType.CHAT_FINAL, {"content": "Hello"}),
    ):
        assert turns.deliver(msg)
    seen = [await first]
    async for item in events:
        seen.append(item)
    assert [(item.kind, item.text, dict(item.data)) for item in seen] == [
        (EVENT_TEXT_DELTA, "thinking", {"thinking": True}),
        (EVENT_TEXT_DELTA, "Hel", {}),
        (EVENT_TOOL_CALLED, "", {"name": "post_message", "call_id": "t1"}),
        (EVENT_TOOL_RESULT, "", {"name": "post_message", "call_id": "t1", "failed": True}),
        (EVENT_STEP, "", {}),
        (EVENT_TEXT_DELTA, "lo", {}),
        # JiuwenSwarm's final joins the text of the two model calls; each is a paragraph, as it was shown.
        (EVENT_SUCCEEDED, "Hel\n\nlo", {}),
    ]
    assert not turns.deliver(event("p1", EventType.CHAT_FINAL, {"content": "late"}))


async def test_a_final_that_is_not_the_text_of_the_model_calls_ends_the_turn_as_it_came() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    for msg in (
        event("p1", EventType.CHAT_DELTA, {"content": "One moment."}),
        event("p1", EventType.CHAT_TOOL_RESULT, {"tool_result": {"tool_name": "search", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_DELTA, {"content": "Found it."}),
        event("p1", EventType.CHAT_FINAL, {"content": "Found it."}),
    ):
        assert turns.deliver(msg)
    seen = [await first]
    async for item in events:
        seen.append(item)
    assert (seen[-1].kind, seen[-1].text) == (EVENT_SUCCEEDED, "Found it.")


async def test_an_error_fails_the_turn_and_a_second_run_of_one_request_runs_nothing() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ERROR, {"content": "model unreachable"}))
    assert ((await first).kind, (await first).text) == (EVENT_FAILED, "model unreachable")
    again = [item async for item in turns.run_turn(request())]
    assert [(item.kind, dict(item.data)) for item in again] == [(EVENT_FAILED, {DUPLICATE: True})]
    assert len(gateway.routed) == 1


async def test_subtask_updates_report_backend_subagent_state() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    assert turns.deliver(event("p1", EventType.CHAT_SUBTASK_UPDATE,
                               {"subagent_id": "child-1", "subagent_type": "research_agent",
                                "status": "running"}))
    assert turns.deliver(event("p1", EventType.CHAT_SUBTASK_UPDATE,
                               {"subagent_id": "child-1", "subagent_type": "research_agent",
                                "status": "closed", "turn_outcome": "completed"}))
    turns.deliver(event("p1", EventType.CHAT_FINAL, {"content": "done"}))
    seen = [await first, *[item async for item in events]]
    assert [(item.kind, item.data.get("state")) for item in seen] == [
        (EVENT_SUBAGENT_UPDATE, "running"), (EVENT_SUBAGENT_UPDATE, "completed"),
        (EVENT_SUCCEEDED, None)]


async def test_thinking_todos_compaction_and_subagent_tools_become_card_events() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, subagent_tools=False)
    events, first = await started(turns, gateway, request())
    compaction = {"event_type": "context.compression_state", "operation_id": "op-1", "status": "completed",
                  "processor": "DialogueCompressor", "saved": {"tokens": 10}, "summary": "what was folded"}
    for msg in (
        event("p1", EventType.CHAT_REASONING, {"content": "secret thoughts"}),
        event("p1", EventType.TODO_UPDATED, {"todos": [{"status": "completed", "content": "a"}, {"content": "b"}]}),
        event("p1", None, compaction),
        # The roster reports a subagent. For a channel that shows the roster, the tool that starts it is no tool row.
        event("p1", EventType.CHAT_TOOL_CALL, {"tool_call": {"name": "task_tool", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_TOOL_RESULT, {"tool_result": {"tool_name": "task_tool", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_FINAL, {"content": "done"}),
    ):
        assert turns.deliver(msg)
    seen = [await first, *[item async for item in events]]
    assert [(item.kind, dict(item.data)) for item in seen] == [
        (EVENT_REASONING, {}),
        (EVENT_TODO, {"counts": {"completed": 1, "pending": 1}}),
        # Nothing the compressor wrote crosses.
        (EVENT_COMPACTION, {"id": "op-1", "state": "completed", "processor": "DialogueCompressor", "saved": {"tokens": 10}}),
        (EVENT_SUCCEEDED, {}),
    ]
    assert {EVENT_REASONING, EVENT_TODO, EVENT_COMPACTION} <= turns.capabilities().reports


async def test_a_channel_that_shows_no_roster_keeps_the_tool_rows_of_its_subagents() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    for msg in (
        event("p1", EventType.CHAT_TOOL_CALL, {"tool_call": {"name": "task_tool", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_TOOL_RESULT, {"tool_result": {"tool_name": "task_tool", "tool_call_id": "t1"}}),
        event("p1", EventType.CHAT_FINAL, {"content": "done"}),
    ):
        assert turns.deliver(msg)
    seen = [await first, *[item async for item in events]]
    assert [item.kind for item in seen] == [EVENT_TOOL_CALLED, EVENT_TOOL_RESULT, EVENT_SUCCEEDED]


PERMISSION = {
    "request_id": "q1",
    "source": "permission_interrupt",
    "questions": [{
        "header": "Approve", "question": "Run react_to_message?",
        "options": [{"label": "Allow once", "value": "allow_once"}, {"label": "Reject", "value": "reject"}],
    }],
}


async def test_a_question_carries_its_descriptions_its_note_its_fields_and_the_other_questions() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, {
        "request_id": "q2", "source": "ask_user",
        "questions": [
            {"question": "Which day?", "note": "Weekdays only.", "inputs": [{"type": "date", "label": "Day"}]},
            {"question": "Which room?"},
        ],
    }))
    asked = (await first).question
    assert (asked.note, asked.inputs, asked.others, asked.options) == (
        "Weekdays only.", ({"type": "date", "label": "Day"},), ("Which room?",), ())


async def test_option_descriptions_follow_their_options() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, {"request_id": "q3", "source": "ask_user", "questions": [{
        "question": "Pick", "options": [{"label": "A", "description": "the first"}, {"label": "B"}]}]}))
    asked = (await first).question
    assert (asked.options, asked.descriptions) == (("A", "B"), ("the first", ""))


async def test_a_permission_question_is_answered_by_a_resume_whose_events_end_the_turn() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request(scope=TurnScope(expert="helper")))
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, PERMISSION))
    asked = await first
    assert asked.kind == EVENT_QUESTION
    assert (asked.question.id, asked.question.text, asked.question.options) == (
        "q1", "Approve: Run react_to_message?", ("Allow once", "Reject")
    )
    # The paused request ends. Its turn waits for the resume.
    assert turns.deliver(event("p1", EventType.CHAT_FINAL, {"content": "paused"}))
    await turns.answer(SESSION, "q1", Answer(values=("Allow once",)))
    resume = gateway.routed[-1]
    assert (resume.req_method, resume.is_stream, resume.session_id) == (ReqMethod.CHAT_SEND, True, SESSION)
    assert resume.params["answers"] == [
        {"question": "Run react_to_message?", "selected_options": ["allow_once"], "custom_input": ""}
    ]
    assert (resume.params["source"], resume.params["request_id"], resume.params["agent_template_name"]) == (
        "permission_interrupt", "q1", "helper"
    )
    assert turns.deliver(event(resume.id, EventType.CHAT_FINAL, {"content": "reacted"}))
    assert [(item.kind, item.text) async for item in events] == [(EVENT_SUCCEEDED, "reacted")]


PLAN = [{"label": "继续规划", "value": "keep_planning"}, {"label": "Reject", "value": "Reject"}]


@pytest.mark.parametrize(
    ("source", "options", "selected"),
    [
        ("permission_interrupt", None, ["reject"]),
        # The reject option as the question names it, not a "keep planning" that also resolves to a reject.
        ("confirm_interrupt", PLAN, ["Reject"]),
        ("ask_user_interrupt", None, []),
    ],
)
async def test_the_hosts_no_rejects_an_approval_and_selects_no_option_of_a_question(source, options, selected) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    asked = {**PERMISSION["questions"][0], **({"options": options} if options else {})}
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, {**PERMISSION, "source": source, "questions": [asked]}))
    await first
    await turns.answer(SESSION, "q1", REFUSED_ANSWER)
    assert gateway.routed[-1].params["answers"] == [
        {"question": "Run react_to_message?", "selected_options": selected, "custom_input": NOT_ANSWERED}
    ]


async def test_a_question_of_a_tool_is_answered_in_place() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, {**PERMISSION, "source": "ask_user"}))
    await first
    await turns.answer(SESSION, "q1", Answer(values=("Reject",)))
    assert (gateway.routed[-1].req_method, gateway.routed[-1].is_stream) == (ReqMethod.CHAT_ANSWER, False)
    turns.deliver(event("p1", EventType.CHAT_FINAL, {"content": "done"}))
    assert [item.kind async for item in events] == [EVENT_SUCCEEDED]


async def test_a_stop_cancels_the_request_and_interrupts_the_turn() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    assert await turns.cancel(SESSION)
    assert (gateway.routed[-1].req_method, gateway.routed[-1].params) == (
        ReqMethod.CHAT_CANCEL, {"intent": "cancel", "session_id": SESSION}
    )
    assert (await first).kind == EVENT_INTERRUPTED
    await events.aclose()
    assert not await turns.cancel(SESSION)


@pytest.mark.parametrize("payload", [{}, {"request_id": "q2", "questions": []}])
async def test_a_question_with_nothing_to_answer_is_not_shown(payload) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, payload))
    turns.deliver(event("p1", EventType.CHAT_FINAL, {"content": "done"}))
    assert (await first).kind == EVENT_SUCCEEDED


async def test_identical_request_ids_in_different_conversations_keep_their_own_events():
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, session_id=lambda name: f"host-{name}")
    first = turns.run_turn(request())
    second = turns.run_turn(replace(request(), conversation="other-conversation"))
    pending = [asyncio.create_task(stream.__anext__()) for stream in (first, second)]
    while len(gateway.routed) < 2:
        await asyncio.sleep(0)
    try:
        for sent in reversed(gateway.routed):
            final = event(sent.id, EventType.CHAT_FINAL, {"content": sent.session_id})
            final.session_id = sent.session_id
            assert turns.deliver(final)
        results = await asyncio.wait_for(asyncio.gather(*pending), timeout=1)
        assert [result.text for result in results] == [f"host-{SESSION}", "host-other-conversation"]
    finally:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await first.aclose()
        await second.aclose()


def reply(request_id: str, payload: dict, *, ok: bool = True) -> Message:
    return Message(id=request_id, type="res", channel_id="mattermost", session_id=None, params={},
                   timestamp=time.time(), ok=ok, payload=payload)


CATALOG_REPLIES = {
    ReqMethod.SKILLS_LIST: {"skills": [{"name": "notes", "installed": True}]},
    ReqMethod.AGENT_TEMPLATES_LIST: {"templates": [
        {"packageName": "helper", "installed": True, "connection_state": "connected",
         "displayDescription": {"zh": "计划", "en": "Plans the work."}},
        {"id": "drafter", "installed": True, "connection_state": "connecting"},
        {"id": "absent", "installed": False},
    ]},
    ReqMethod.SUBAGENTS_LIST: {"subagents": ["researcher"]},
}


async def catalog_requests(gateway: Gateway, turns: JiuwenSwarmTurns):
    """A catalog read whose three requests have reached the Gateway."""
    reading = asyncio.ensure_future(turns.catalog())
    while len(gateway.routed) < 3:
        await asyncio.sleep(0)
    return reading


async def test_the_catalog_lists_what_the_agent_server_answers() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    assert turns.capabilities().catalog == {"models", "skills", "experts", "subagents"}
    reading = await catalog_requests(gateway, turns)
    for sent in gateway.routed:
        assert (sent.type, sent.is_stream, sent.session_id) == ("req", False, None)
        assert turns.deliver(reply(sent.id, CATALOG_REPLIES[sent.req_method]))
    templates = next(sent for sent in gateway.routed if sent.req_method == ReqMethod.AGENT_TEMPLATES_LIST)
    assert templates.params == {"filter": "local"}
    catalog = await reading
    assert catalog.skills == ({"name": "notes", "installed": True},)
    assert (catalog.experts, catalog.subagents, catalog.models) == (
        ("helper", "drafter"), ("researcher",), ConfiguredModels(("deep",)))
    # The host's expert list says what each expert does, and which waits for its connectors.
    listed = experts_text(installed_experts(catalog), "helper", escape=str, strong=str)
    assert "  • `helper`: Plans the work" in listed
    assert "  • `drafter` (connectors are not ready)" in listed
    # A reply settles its request once. A late copy belongs to no request.
    assert not turns.deliver(reply(gateway.routed[0].id, {}))


@pytest.mark.parametrize(("method", "listed", "said"), [
    (ReqMethod.SKILLS_LIST, {"skills": [{"name": "notes"}, "not-a-skill"]}, "entry 1 of skills.list is a str, not a mapping"),
    (ReqMethod.AGENT_TEMPLATES_LIST, {"templates": [{"installed": True}]},
     "entry 0 of agent_templates.list is an installed expert with neither packageName nor id"),
    (ReqMethod.SUBAGENTS_LIST, {"subagents": [{"name": "x"}]}, "entry 0 of subagents.list is a dict, not a subagent name"),
])
async def test_a_kind_with_an_entry_of_another_form_is_unread_with_the_reason(method, listed, said) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    reading = await catalog_requests(gateway, turns)
    for sent in gateway.routed:
        turns.deliver(reply(sent.id, listed if sent.req_method == method else CATALOG_REPLIES[sent.req_method]))
    catalog = await reading
    (reason,) = catalog.unread.values()
    assert said in reason


async def test_a_kind_that_the_agent_server_does_not_list_is_unread_and_the_others_are_listed() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    reading = await catalog_requests(gateway, turns)
    for sent in gateway.routed:
        refused = sent.req_method == ReqMethod.SUBAGENTS_LIST
        turns.deliver(reply(sent.id, {"error": "no"} if refused else CATALOG_REPLIES[sent.req_method], ok=not refused))
    catalog = await reading
    assert set(catalog.unread) == {"subagents"} and "did not list its subagents" in catalog.unread["subagents"]
    assert (catalog.subagents, catalog.models, catalog.skills) == ((), ConfiguredModels(("deep",)), ({"name": "notes", "installed": True},))
    # A command that lists the unread kind says why.
    assert "could not read the list of subagents: JiuwenSwarm did not list" in CATALOG_KIND_UNREAD.format(
        kind="subagents", reason=catalog.unread["subagents"])


async def test_a_kind_that_never_answers_is_unread_and_the_others_and_the_models_are_read(monkeypatch) -> None:
    monkeypatch.setattr(channel_turns, "CATALOG_KIND_SECONDS", 0.05)
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    reading = await catalog_requests(gateway, turns)
    for sent in gateway.routed:
        if sent.req_method != ReqMethod.SKILLS_LIST:
            turns.deliver(reply(sent.id, CATALOG_REPLIES[sent.req_method]))
    catalog = await reading
    assert catalog.unread == {"skills": "JiuwenSwarm did not list its skills: skills.list had no answer in 0.05 s"}
    assert (catalog.subagents, catalog.models) == (("researcher",), ConfiguredModels(("deep",)))


async def test_a_kind_whose_request_fails_shows_belles_reason_and_not_the_transports() -> None:
    gateway = Gateway()

    async def route(msg: Message) -> None:
        if msg.req_method == ReqMethod.SKILLS_LIST:
            raise ConnectionError("the Gateway at 10.0.0.5:9000 is gone")
        await gateway.route(msg)

    turns = JiuwenSwarmTurns(route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    reading = asyncio.ensure_future(turns.catalog())
    while len(gateway.routed) < 2:
        await asyncio.sleep(0)
    for sent in gateway.routed:
        turns.deliver(reply(sent.id, CATALOG_REPLIES[sent.req_method]))
    catalog = await reading
    assert catalog.unread == {"skills": "JiuwenSwarm did not list its skills"}


async def test_a_catalog_of_the_models_alone_asks_the_agent_server_nothing() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS, models=lambda: ConfiguredModels(("deep",)))
    catalog = await turns.catalog(kinds={"models"})
    assert (catalog.models, catalog.unread, gateway.routed) == (ConfiguredModels(("deep",)), {}, [])


@pytest.mark.parametrize("read", [True, False], ids=["end-read", "end-queued"])
async def test_an_answer_to_a_turn_that_ended_raises_question_closed_and_sends_nothing(read) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, PERMISSION))
    assert (await first).kind == EVENT_QUESTION
    turns.deliver(event("p1", EventType.CHAT_ERROR, {"content": "gone"}))
    if read:
        assert (await events.__anext__()).kind == EVENT_FAILED
    # Closed as soon as the end arrives, whether or not the host has read it: a resume would run outside any turn.
    with pytest.raises(QuestionClosed):
        await turns.answer(SESSION, "q1", Answer(values=("Allow once",)))
    assert len(gateway.routed) == 1
    await events.aclose()


async def test_an_answer_the_gateway_does_not_take_leaves_the_question_open() -> None:
    gateway = Gateway()
    failing = True

    async def route(msg: Message) -> None:
        if failing and msg.req_method == ReqMethod.CHAT_SEND and msg.id != "p1":
            raise ConnectionError("the Gateway is gone")
        await gateway.route(msg)

    turns = JiuwenSwarmTurns(route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, PERMISSION))
    assert (await first).kind == EVENT_QUESTION
    with pytest.raises(ConnectionError):
        await turns.answer(SESSION, "q1", Answer(values=("Allow once",)))
    failing = False
    # The question still waits, and the turn still ends with its own final.
    await turns.answer(SESSION, "q1", Answer(values=("Allow once",)))
    turns.deliver(event(str(gateway.routed[-1].id), EventType.CHAT_FINAL, {"content": "done"}))
    assert (await events.__anext__()).kind == EVENT_SUCCEEDED
    await events.aclose()


@pytest.mark.parametrize("end", ["stop", "channel-stop"])
async def test_a_click_after_the_turn_was_stopped_sends_nothing(end) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, PERMISSION))
    assert (await first).kind == EVENT_QUESTION
    if end == "stop":
        assert await turns.cancel(SESSION)
    else:
        await turns.close()
    routed = len(gateway.routed)
    # Before the host has read the end of the turn.
    with pytest.raises(QuestionClosed):
        await turns.answer(SESSION, "q1", Answer(values=("Allow once",)))
    assert len(gateway.routed) == routed
    assert (await events.__anext__()).terminal
    await events.aclose()


async def test_an_answer_on_its_way_as_the_turn_ends_is_sent_before_the_end_and_a_later_one_is_refused() -> None:
    gateway = Gateway()
    held = asyncio.Event()

    async def route(msg: Message) -> None:
        if msg.params.get("request_id") == "q1":
            await held.wait()
        await gateway.route(msg)

    turns = JiuwenSwarmTurns(route, **TURN_KEYS)
    events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, PERMISSION))
    assert (await first).kind == EVENT_QUESTION
    answering = asyncio.ensure_future(turns.answer(SESSION, "q1", Answer(values=("Allow once",))))
    for _ in range(5):
        await asyncio.sleep(0)
    # Stopped while the resume is on its way: the cancel waits for it, and so ends what it resumed.
    stopping = asyncio.ensure_future(turns.cancel(SESSION))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not stopping.done()
    held.set()
    await answering
    assert await stopping
    assert [sent.req_method for sent in gateway.routed] == [ReqMethod.CHAT_SEND, ReqMethod.CHAT_SEND, ReqMethod.CHAT_CANCEL]
    assert (await events.__anext__()).kind == EVENT_INTERRUPTED
    await events.aclose()


@pytest.mark.parametrize(("asked", "said"), [
    ({"question": "Pick", "options": [{"label": "A", "value": "1"}, {"label": "A", "value": "2"}]},
     "two of its options have the label 'A'"),
    ({"question": "When?", "inputs": {"type": "date"}}, "its inputs is dict. Give a list of field declarations"),
    ({"question": "When?", "inputs": [{"type": "date"}, 5]}, "input 1 is int. Give a mapping"),
])
async def test_a_question_no_person_could_answer_as_asked_fails_the_turn_with_its_reason(asked, said) -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION, {"request_id": "q9", "source": "ask_user", "questions": [asked]}))
    ended = await first
    assert ended.kind == EVENT_FAILED and said in ended.text


async def test_a_type_name_alone_declares_a_field_of_that_type() -> None:
    gateway = Gateway()
    turns = JiuwenSwarmTurns(gateway.route, **TURN_KEYS)
    _events, first = await started(turns, gateway, request())
    turns.deliver(event("p1", EventType.CHAT_ASK_USER_QUESTION,
                        {"request_id": "q8", "source": "ask_user", "questions": [{"question": "When?", "inputs": ["date"]}]}))
    assert (await first).question.inputs == ({"type": "date"},)
