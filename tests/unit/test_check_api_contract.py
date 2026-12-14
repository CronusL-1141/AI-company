"""I44 machine check: the REST interface and its contract move together
(scripts/check_api_contract.py; docs/shared-local-service-design.md 4.6).

The shapes compared here come from real FastAPI routes and pydantic models, the way the
check reads the API's own: a route is declared before and after a change, and the change
is judged for a client built against the route before it.

No ``from __future__ import annotations`` here: the routes are declared inside helpers
with the model as a variable, which FastAPI must see as a type, not a name.
"""

import json
from typing import Annotated, Literal

import pytest
from fastapi import APIRouter, FastAPI, Form, Request
from fastapi.openapi.utils import get_openapi
from pydantic import BaseModel, Field
from testlib import script_module

from aiteam.types import CLOSED_VALUES

checker = script_module("check_api_contract")


def _shape(*routes: APIRouter) -> dict[str, dict]:
    app = FastAPI()
    for router in routes:
        app.include_router(router)
    return checker.interface_shape(get_openapi(title="t", version="t", routes=app.routes))


def _verdicts(before: APIRouter, after: APIRouter) -> list[tuple[str, bool]]:
    return [(change.key, change.breaking) for change in checker.compare(_shape(before), _shape(after))]


# ---------------------------------------------------------------- models before and after


class Note(BaseModel):
    title: str
    body: str = ""


class NoteTagged(Note):
    tags: list[str] = []


class NoteNeedsTag(Note):
    tag: str


class NoteWithoutBody(BaseModel):
    title: str


class NoteNumbered(BaseModel):
    title: int
    body: str = ""


class NoteTitleOptional(BaseModel):
    title: str = ""
    body: str = ""


class NoteShortTitle(BaseModel):
    title: str = Field(max_length=10)
    body: str = ""


class NoteLongTitle(BaseModel):
    title: str = Field(max_length=100)
    body: str = ""


class Kind(BaseModel):
    kind: Literal["a", "b"]


class KindMore(BaseModel):
    kind: Literal["a", "b", "c"]


class KindFewer(BaseModel):
    kind: Literal["a"]


class Answer(BaseModel):
    id: str
    title: str


class AnswerMore(Answer):
    extra: int = 0


class AnswerMaybeTitle(BaseModel):
    id: str
    title: str | None = None


class AnswerWithoutTitle(BaseModel):
    id: str


class WakeAnswer(Answer):
    wake_reader: str


class Hook(BaseModel):
    tool_input: dict = {}


class HookTyped(BaseModel):
    tool_input: dict[str, str] = {}


class Launch(BaseModel):
    """A value OS's own clients recognize one by one (types.CLOSED_VALUES)."""

    status: Annotated[Literal["opened", "failed"], CLOSED_VALUES]


class LaunchQueued(BaseModel):
    status: Annotated[Literal["opened", "failed", "queued"], CLOSED_VALUES]


Rejection = Annotated[str, Field(pattern=r"^rejected:[a-z]+$", max_length=86)]
RejectionLonger = Annotated[str, Field(pattern=r"^rejected:[a-z]+$", max_length=87)]


class Unmeasured(BaseModel):
    reason: Literal["no_usage", "no_transcript"] | Rejection | None = None


class UnmeasuredLonger(BaseModel):
    reason: Literal["no_usage", "no_transcript"] | RejectionLonger | None = None


class UnmeasuredUnbounded(BaseModel):
    reason: Literal["no_usage", "no_transcript"] | Annotated[str, Field(pattern=r"^rejected:[a-z]+$")] | None = None


class Plain(BaseModel):
    """Beside Unmeasured in a union of models, its reason's union nests in theirs."""

    reason: str | None = None


class TwoBounds(BaseModel):
    code: Annotated[str, Field(pattern="^a", max_length=10)] | Annotated[str, Field(pattern="^b", max_length=20)]


class TwoBoundsMoved(BaseModel):
    code: Annotated[str, Field(pattern="^a", max_length=11)] | Annotated[str, Field(pattern="^b", max_length=19)]


def _post(model: type[BaseModel]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/notes")
    async def create(note: model) -> dict:  # type: ignore[valid-type]
        return {}

    return router


def _get(answer: object, *, limit: str = "", extra_route: bool = False) -> APIRouter:
    router = APIRouter()
    if limit == "optional":
        @router.get("/api/notes", response_model=answer)
        async def listed(limit: int = 10) -> dict:
            return {}
    elif limit == "required":
        @router.get("/api/notes", response_model=answer)
        async def listed(limit: int) -> dict:
            return {}
    else:
        @router.get("/api/notes", response_model=answer)
        async def listed() -> dict:
            return {}
    if extra_route:
        @router.get("/api/notes/count")
        async def count() -> dict:
            return {}
    return router


# Where a JSON body's and a JSON answer's fields are, in the shape.
BODY = "POST /api/notes in body(application/json)"
ANSWER = "GET /api/notes out 200(application/json)"

REQUESTS = [
    pytest.param(Note, NoteTagged, [(f"{BODY}.tags", False)], id="new-optional-field"),
    pytest.param(Note, NoteNeedsTag, [(f"{BODY}.tag", True)], id="new-required-field"),
    pytest.param(Note, NoteWithoutBody, [(f"{BODY}.body", True)], id="field-removed"),
    pytest.param(Note, NoteNumbered, [(f"{BODY}.title", True)], id="field-retyped"),
    pytest.param(NoteTitleOptional, Note, [(f"{BODY}.title", True)], id="optional-to-required"),
    pytest.param(Note, NoteTitleOptional, [(f"{BODY}.title", False)], id="required-to-optional"),
    pytest.param(NoteShortTitle, NoteLongTitle, [(f"{BODY}.title", False)], id="bound-raised"),
    pytest.param(NoteLongTitle, NoteShortTitle, [(f"{BODY}.title", True)], id="bound-lowered"),
    pytest.param(Kind, KindMore, [(f"{BODY}.kind", False)], id="value-added"),
    pytest.param(Kind, KindFewer, [(f"{BODY}.kind", True)], id="value-removed"),
    pytest.param(Hook, HookTyped, [(f"{BODY}.tool_input.*", True)], id="map-values-typed"),
    pytest.param(HookTyped, Hook, [(f"{BODY}.tool_input.*", False)], id="map-values-untyped"),
    pytest.param(Unmeasured, UnmeasuredLonger, [(f"{BODY}.reason", False)], id="union-member-bound-raised"),
    pytest.param(Unmeasured | Plain, UnmeasuredLonger | Plain,
                 [(f"{BODY}.reason", False)], id="nested-union-bound-raised"),
]


@pytest.mark.parametrize(("before", "after", "expected"), REQUESTS)
def test_what_a_client_sends_must_still_be_taken(before, after, expected):
    assert _verdicts(_post(before), _post(after)) == expected


ANSWERS = [
    pytest.param(Answer, AnswerMore, [(f"{ANSWER}.extra", False)], id="new-field"),
    pytest.param(Answer, AnswerWithoutTitle, [(f"{ANSWER}.title", True)], id="field-removed"),
    pytest.param(Answer, AnswerMaybeTitle, [(f"{ANSWER}.title", True)], id="may-be-missing"),
    pytest.param(AnswerMaybeTitle, Answer, [(f"{ANSWER}.title", False)], id="always-there-now"),
    pytest.param(KindFewer, Kind, [(f"{ANSWER}.kind", False)], id="value-added"),
    pytest.param(list[Answer], list[Answer | WakeAnswer], [(f"{ANSWER}[].wake_reader", False)],
                 id="union-extending-the-model"),
    pytest.param(list[Answer], list[Answer | AnswerWithoutTitle], [(f"{ANSWER}[].title", True)],
                 id="union-member-lacking-a-field"),
    pytest.param(Hook, HookTyped, [(f"{ANSWER}.tool_input.*", False)], id="map-values-typed"),
    pytest.param(HookTyped, Hook, [(f"{ANSWER}.tool_input.*", True)], id="map-values-untyped"),
    pytest.param(Launch, LaunchQueued, [(f"{ANSWER}.status", True)], id="closed-value-added"),
    pytest.param(LaunchQueued, Launch, [(f"{ANSWER}.status", False)], id="closed-value-removed"),
    pytest.param(Unmeasured, UnmeasuredLonger, [(f"{ANSWER}.reason", True)], id="union-member-bound-raised"),
    pytest.param(Unmeasured | Plain, UnmeasuredLonger | Plain,
                 [(f"{ANSWER}.reason", True)], id="nested-union-bound-raised"),
    pytest.param(Unmeasured | Plain, UnmeasuredUnbounded | Plain,
                 [(f"{ANSWER}.reason", True)], id="nested-union-bound-dropped"),
]


@pytest.mark.parametrize(("before", "after", "expected"), ANSWERS)
def test_what_a_client_reads_must_still_match(before, after, expected):
    assert _verdicts(_get(before), _get(after)) == expected


def test_union_bounds_that_cannot_be_paired_are_judged_breaking_with_the_reason():
    """Two members' bounds moved at once: which old bound became which new one is not
    in the merged facts, so the change is judged breaking, and says why, in both
    directions (review of batch 3: the comparison raised TypeError here)."""
    for router in (_post, _get):
        [change] = checker.compare(_shape(router(TwoBounds)), _shape(router(TwoBoundsMoved)))
        assert change.breaking and "判断不了" in change.why, change


def test_a_nested_union_is_compared_and_what_cannot_be_paired_says_why():
    """Recheck of batch 3 (P2): a union of models whose field is a union itself merges
    into nested one_of values, and comparing them raised TypeError (unhashable dict).
    The nested members count as the union's own. Here one member's bound is dropped
    while another member has none: which bound went where cannot be told, so the
    change is judged breaking, and says why, in both directions."""
    for router in (_post, _get):
        [change] = checker.compare(_shape(router(Unmeasured | Plain)), _shape(router(UnmeasuredUnbounded | Plain)))
        assert change.breaking and "判断不了" in change.why, change


def _post_form(model: type[BaseModel]) -> APIRouter:
    router = APIRouter()

    @router.post("/api/notes")
    async def create(note: Annotated[model, Form()]) -> dict:  # type: ignore[valid-type]
        return {}

    return router


def test_a_body_sent_in_another_media_type_is_breaking():
    """The same fields, posted as a form instead of JSON: a client's JSON request is no
    longer taken (review of batch 3: the shape kept only the first media type)."""
    assert _verdicts(_post(Note), _post_form(Note)) == [("POST /api/notes in body", True)]
    assert _shape(_post(Note))["POST /api/notes in body"]["media"] == ["application/json"]


class Message(BaseModel):
    message: str


class SignedMessage(Message):
    sender: str


def _post_json_or_form(json_model: type[BaseModel], *, form: bool = True) -> APIRouter:
    """A route that reads its body itself: JSON of *json_model*, or (when *form*) a form of Message."""
    router = APIRouter()
    content = {"application/json": {"schema": json_model.model_json_schema()}}
    if form:
        content["application/x-www-form-urlencoded"] = {"schema": Message.model_json_schema()}

    @router.post("/api/message", openapi_extra={"requestBody": {"content": content}})
    async def save(request: Request) -> dict:
        return {}

    return router


@pytest.mark.parametrize(("before", "after", "expected"), [
    pytest.param(_post_json_or_form(Message), _post_json_or_form(SignedMessage),
                 [("POST /api/message in body(application/json).sender", True)], id="one-media-type-narrowed"),
    pytest.param(_post_json_or_form(Message, form=False), _post_json_or_form(Message),
                 [("POST /api/message in body", False)], id="media-type-added"),
    pytest.param(_post_json_or_form(Message), _post_json_or_form(Message, form=False),
                 [("POST /api/message in body", True)], id="media-type-removed"),
])
def test_each_media_type_is_compared_on_its_own(before, after, expected):
    """Recheck of batch 3 (P2): a route takes JSON or a form, and only the JSON body newly
    requires sender. A JSON client's request is no longer taken, though a form client's
    still is: breaking (the media types were merged into one union, and sender read as
    an optional addition). A media type that comes or goes is one change of the body."""
    assert _verdicts(before, after) == expected


def test_routes_and_parameters():
    assert _verdicts(_get(Answer), _get(Answer, extra_route=True)) == [("GET /api/notes/count", False)]
    assert _verdicts(_get(Answer, extra_route=True), _get(Answer)) == [("GET /api/notes/count", True)]
    assert _verdicts(_get(Answer), _get(Answer, limit="optional")) == [("GET /api/notes in query:limit", False)]
    assert _verdicts(_get(Answer), _get(Answer, limit="required")) == [("GET /api/notes in query:limit", True)]
    assert _verdicts(_get(Answer, limit="optional"), _get(Answer)) == [("GET /api/notes in query:limit", True)]


class Tree(BaseModel):
    name: str
    children: list["Tree"] = []


def test_a_recursive_model_is_walked_once():
    shape = _shape(_get(Tree))
    assert shape[f"{ANSWER}.children[]"] == {"required": True, "recursive": "Tree"}


def test_titles_and_descriptions_are_not_the_interface():
    class Described(BaseModel):
        title: str = Field(description="what it is called", title="Title")

    class Plain(BaseModel):
        title: str

    assert _verdicts(_get(Plain), _get(Described)) == []


# ---------------------------------------------------------------- the verdict

WINDOW = {"current": 2, "oldest_client": 1}
CONTROL = frozenset({"/api/health"})


def _change(key: str, breaking: bool) -> checker.Change:
    return checker.Change(key, breaking, "")


@pytest.mark.parametrize(("window", "changes", "blocked"), [
    pytest.param(WINDOW, [_change("GET /api/notes/count", False)], [], id="additions-at-the-same-window"),
    pytest.param(WINDOW, [_change("GET /api/notes/count", True)], ["API_CONTRACT 仍是 2"], id="breaking-not-raised"),
    pytest.param({"current": 3, "oldest_client": 1}, [_change("GET /api/notes/count", True)], [],
                 id="breaking-raised"),
    pytest.param({"current": 3, "oldest_client": 1},
                 [_change("GET /api/health out 200(application/json).version", True)],
                 ["控制面"], id="control-plane-breaking"),
    pytest.param({"current": 3, "oldest_client": 1}, [_change("GET /api/health in query:verbose", False)], [],
                 id="control-plane-addition"),
    pytest.param({"current": 1, "oldest_client": 1}, [], ["只能抬不能降"], id="lowered"),
    pytest.param({"current": 2, "oldest_client": 3}, [], ["窗口倒置"], id="inverted"),
])
def test_what_may_be_recorded(window, changes, blocked):
    found = checker.blockers({"contract": WINDOW}, changes, window, CONTROL)
    assert len(found) == len(blocked) and all(text in line for text, line in zip(blocked, found, strict=True)), found


# ---------------------------------------------------------------- the command


@pytest.fixture()
def recorded(tmp_path, monkeypatch):
    """The command on a record of its own, the shape and window under the test's control."""
    record = tmp_path / "api_contract.json"
    state = {"shape": _shape(_get(Answer)), "window": dict(WINDOW)}
    monkeypatch.setattr(checker, "RECORD", record)
    monkeypatch.setattr(checker, "current_shape", lambda: state["shape"])
    monkeypatch.setattr(checker, "_window", lambda: (state["window"], CONTROL))
    checker.write_record(record, state["shape"], WINDOW, "start")
    return record, state


def _run(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr("sys.argv", ["check_api_contract.py", *argv])
    return checker.main()


def test_an_addition_is_recorded_and_then_in_step(recorded, monkeypatch, capsys):
    record, state = recorded
    assert _run(monkeypatch) == 0
    state["shape"] = _shape(_get(AnswerMore))
    assert _run(monkeypatch) == 1 and "--record" in capsys.readouterr().out
    assert _run(monkeypatch, "--record", "a new field") == 0
    assert json.loads(record.read_text(encoding="utf-8"))["reason"] == "a new field"
    assert _run(monkeypatch) == 0


def test_a_breaking_change_is_recorded_only_with_the_contract_raised(recorded, monkeypatch, capsys):
    record, state = recorded
    before = record.read_text(encoding="utf-8")
    state["shape"] = _shape(_get(AnswerWithoutTitle))
    assert _run(monkeypatch, "--record", "dropped a field") == 1
    assert "API_CONTRACT 仍是 2" in capsys.readouterr().out
    assert record.read_text(encoding="utf-8") == before
    state["window"] = {"current": 3, "oldest_client": 3}
    assert _run(monkeypatch) == 1  # raised, not yet recorded
    assert _run(monkeypatch, "--record", "dropped a field") == 0
    assert json.loads(record.read_text(encoding="utf-8"))["contract"] == {"current": 3, "oldest_client": 3}
    assert _run(monkeypatch) == 0


@pytest.fixture(scope="module")
def this_tree() -> dict[str, dict]:
    """The shape of this tree's interface, read once."""
    return checker.current_shape()


@pytest.mark.parametrize("key", [
    "GET /api/health out 200(application/json).version",
    "GET /api/health out 200(application/json).contract.current",
    "GET /api/health out 200(application/json).contract.oldest_client",
    "GET /api/health out 200(application/json).data_dir",
    "POST /api/system/shutdown out 200(application/json).success",
    "POST /api/system/shutdown out 200(application/json).pid",
    "POST /api/hooks/event out 200(application/json).duplicate",
    "POST /api/hooks/event out 200(application/json).reason",
    "POST /api/hooks/event out 200(application/json).completion_recorded",
    "POST /api/hooks/event out 200(application/json).tool_call_id",
    "POST /api/hooks/event out 200(application/json).activity_id",
    "POST /api/hooks/event out 200(application/json).codex_unread_hint.wake_id",
    "POST /api/hooks/event in body(application/json).tool_input.*",
])
def test_what_clients_of_every_generation_read_is_in_the_shape(this_tree, key):
    """Routes answering a plain dict declare the fields other installations read
    (review of batch 3: the health answer and the hook receipts had no fields here)."""
    assert key in this_tree


def test_a_value_os_clients_recognize_one_by_one_is_marked_closed(this_tree):
    """`aiteam launch` refuses a launch status it does not know (cli launch_cmd)."""
    assert this_tree["POST /api/session-launches out 200(application/json).data.status"]["closed_values"] is True


def test_the_recorded_shape_is_this_trees(capsys):
    """The record in scripts/ is the interface of this tree at this code's window (I44)."""
    record = json.loads(checker.RECORD.read_text(encoding="utf-8"))
    window, _ = checker._window()
    assert record["contract"] == window
    assert checker.compare(record["routes"], checker.current_shape()) == []
