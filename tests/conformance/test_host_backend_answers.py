"""A backend question stays open until the backend takes its answer, and closes where the backend no longer waits."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

from conformance_kit import LoopbackKit, worlds
from scripted_backend import ScriptedBackend

from belle_agent import host as host_module
from belle_agent.backend import Answer, BackendError, Question, QuestionClosed

QUESTION = Question(id="q1", text="Colour?", options=("red", "blue"))
KEY = ("loopback", "q1")


class Refuses(ScriptedBackend):
    """Refuses the answers ``refusals`` names, as a backend does with one it cannot deliver. ``held`` holds each
    answer until it is set."""

    def __init__(self, *refusals: BackendError) -> None:
        super().__init__()
        self.refusals = list(refusals)
        self.held: asyncio.Event | None = None

    async def answer(self, conversation: str, question_id: str, answer: Answer) -> None:
        if self.held is not None:
            await self.held.wait()
        if self.refusals:
            raise self.refusals.pop(0)
        await super().answer(conversation, question_id, answer)


async def _asked(world, *, scheduled: bool = False):
    turn = world.host._turn(world.direct("ask"), "schedule_job_due", {}, reply_optional=False)
    if scheduled:
        world.host.scheduler = SimpleNamespace(settings=SimpleNamespace(question_timeout_seconds=1), stop=AsyncMock())
        turn.session_run = SimpleNamespace(questions="ask_target")
    await world.host._ask(turn, QUESTION)
    (shown,) = world.questions()
    return shown


async def test_an_answer_the_backend_does_not_take_leaves_the_question_open_for_another(tmp_path):
    async with worlds(Refuses(BackendError("the answer 'green' is none of the options")), tmp_path, LoopbackKit()) as build:
        world = await build()
        shown = await _asked(world)

        refused = await world.platform.inject(world.answer_to(shown, values=("green",)))
        assert refused.startswith("undelivered:backend") and "none of the options" in refused
        assert KEY in world.host._questions

        answered = await world.platform.inject(world.answer_to(shown, values=("red",)))
        assert answered.startswith("answered")
        assert world.kit.answers[-1][2] == Answer(values=("red",))
        assert KEY not in world.host._questions


def _withdrawals(world) -> list[str]:
    withdrawn = []

    async def withdraw_question(question_id, *, workspace):
        withdrawn.append(question_id)

    world.platform.withdraw_question = withdraw_question
    return withdrawn


async def test_a_question_the_backend_no_longer_waits_on_closes_for_the_answerer(tmp_path):
    async with worlds(Refuses(QuestionClosed("it closed")), tmp_path, LoopbackKit()) as build:
        world = await build()
        withdrawn = _withdrawals(world)
        shown = await _asked(world)

        assert await world.platform.inject(world.answer_to(shown, values=("red",))) == "ignored:question-not-waiting"
        assert KEY not in world.host._questions
        # Each platform closes the controls on this outcome itself, within the click's acknowledgement.
        assert withdrawn == []


async def test_a_question_that_closes_before_it_expires_does_not_fail_its_turn(tmp_path):
    async with worlds(Refuses(QuestionClosed("it closed")), tmp_path, LoopbackKit()) as build:
        world = await build()
        withdrawn = _withdrawals(world)
        await _asked(world, scheduled=True)
        turn = world.host._questions[KEY]

        await asyncio.sleep(1.1)  # past the question's timeout: the host's no finds the question closed

        assert turn.question_error == ""
        assert KEY not in world.host._questions and withdrawn == ["q1"]


async def test_a_run_that_refuses_questions_takes_a_closed_question_as_settled(tmp_path):
    async with worlds(Refuses(QuestionClosed("it closed")), tmp_path, LoopbackKit()) as build:
        world = await build()
        turn = world.host._turn(world.direct("ask"), "schedule_job_due", {}, reply_optional=False)
        turn.session_run = SimpleNamespace(questions="refuse")

        await world.host._ask(turn, QUESTION)

        assert world.questions() == [] and turn.question_error == ""


async def test_a_closed_question_that_a_newer_one_pushes_out_does_not_stop_the_newer(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module, "MAX_PENDING_QUESTIONS", 1)
    async with worlds(Refuses(QuestionClosed("it closed")), tmp_path, LoopbackKit()) as build:
        world = await build()
        await _asked(world, scheduled=True)
        newer = world.host._turn(world.direct("ask"), "schedule_job_due", {}, reply_optional=False)
        newer.session_run = SimpleNamespace(questions="ask_target")

        await world.host._ask(newer, Question(id="q2", text="Size?", options=("s", "m")))

        assert list(world.host._questions) == [("loopback", "q2")]
        assert world.kit.answers == []


async def test_a_pushed_out_question_whose_no_fails_ends_its_own_turn_only(tmp_path, monkeypatch):
    monkeypatch.setattr(host_module, "MAX_PENDING_QUESTIONS", 1)
    async with worlds(Refuses(BackendError("the server is away")), tmp_path, LoopbackKit()) as build:
        world = await build()
        await _asked(world, scheduled=True)
        older = world.host._questions[KEY]
        newer = world.host._turn(world.direct("ask"), "schedule_job_due", {}, reply_optional=False)
        newer.session_run = SimpleNamespace(questions="ask_target")

        await world.host._ask(newer, Question(id="q2", text="Size?", options=("s", "m")))

        assert older.question_error == "The backend cannot be told no."
        assert newer.question_error == ""
        assert list(world.host._questions) == [("loopback", "q2")]


async def test_an_answer_with_no_value_is_refused_where_it_enters(tmp_path):
    async with worlds(Refuses(), tmp_path, LoopbackKit()) as build:
        world = await build()
        shown = await _asked(world)
        no_value = replace(world.answer_to(shown), answer=Answer(approved=False))

        refused = await world.platform.inject(no_value)

        assert refused == "refused:answer.values is empty; a person's answer names an option or gives text"
        assert world.kit.answers == [] and KEY in world.host._questions


async def test_a_second_answer_while_the_first_is_delivered_is_ignored(tmp_path):
    async with worlds(Refuses(), tmp_path, LoopbackKit()) as build:
        world = await build()
        world.kit.held = asyncio.Event()
        shown = await _asked(world)

        first = asyncio.create_task(world.platform.inject(world.answer_to(shown, values=("red",))))
        await asyncio.sleep(0.05)
        assert await world.platform.inject(world.answer_to(shown, values=("blue",))) == "ignored:question-being-answered"
        world.kit.held.set()

        assert (await first).startswith("answered")
        assert [answer for _, _, answer in world.kit.answers] == [Answer(values=("red",))]


async def test_a_question_expires_after_an_answer_held_across_its_timeout_is_refused(tmp_path):
    async with worlds(Refuses(BackendError("the server is away")), tmp_path, LoopbackKit()) as build:
        world = await build()
        world.kit.held = asyncio.Event()
        shown = await _asked(world, scheduled=True)

        answering = asyncio.create_task(world.platform.inject(world.answer_to(shown, values=("red",))))
        await asyncio.sleep(1.2)  # past the question's timeout, with the answer still held
        assert world.kit.answers == [] and KEY in world.host._questions
        world.kit.held.set()

        assert (await answering).startswith("undelivered")
        await asyncio.sleep(0.05)
        assert world.kit.answers[-1][2] == Answer(approved=False)
        assert KEY not in world.host._questions


async def test_a_question_does_not_expire_after_an_answer_held_across_its_timeout_is_taken(tmp_path):
    async with worlds(Refuses(), tmp_path, LoopbackKit()) as build:
        world = await build()
        world.kit.held = asyncio.Event()
        shown = await _asked(world, scheduled=True)

        answering = asyncio.create_task(world.platform.inject(world.answer_to(shown, values=("red",))))
        await asyncio.sleep(1.2)
        world.kit.held.set()

        assert (await answering).startswith("answered")
        await asyncio.sleep(0.05)
        assert [answer for _, _, answer in world.kit.answers] == [Answer(values=("red",))]
