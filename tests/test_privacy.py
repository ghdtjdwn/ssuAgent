"""Grades and academic records are never stored (ADR 0030).

Covers the tool classification against ssuMCP's inventory, the checkpoint
redaction of answers built from academic records on the real supervisor graph,
and the conversation-store exclusion of those turns.
"""

from __future__ import annotations

import json
import pickle
from pathlib import Path

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver
from pydantic import Field

from ssu_agent import main, privacy, records
from ssu_agent.supervisor import graph as supervisor_graph
from ssu_agent.supervisor.graph import build_supervisor_graph

INVENTORY = json.loads(
    (Path(__file__).parent / "fixtures" / "ssumcp_tools.json").read_text(encoding="utf-8")
)["tools"]

# ── Classification ────────────────────────────────────────────────────────────


def test_every_private_ssumcp_tool_is_classified_once() -> None:
    assert privacy.ACADEMIC_RECORD_TOOLS.isdisjoint(privacy.REVIEWED_PRIVATE_TOOLS)
    private = {tool["name"] for tool in INVENTORY if tool["session_bound"]}
    unclassified = private - privacy.ACADEMIC_RECORD_TOOLS - privacy.REVIEWED_PRIVATE_TOOLS
    assert not unclassified, f"classify in ssu_agent/privacy.py: {sorted(unclassified)}"
    known = {tool["name"] for tool in INVENTORY}
    stale = (privacy.ACADEMIC_RECORD_TOOLS | privacy.REVIEWED_PRIVATE_TOOLS) - known
    assert not stale, f"not in ssuMCP's inventory: {sorted(stale)}"


def test_record_tools_are_exactly_the_u_saint_and_lms_private_tools() -> None:
    school = {
        tool["name"]
        for tool in INVENTORY
        if tool["session_bound"] and tool["login"] in {"SAINT", "LMS"}
    }
    assert len(school) == 21
    assert privacy.ACADEMIC_RECORD_TOOLS == school


def test_every_routed_academic_and_lms_tool_is_in_the_inventory() -> None:
    # Routing a new ssuMCP tool means refreshing the fixture, and the tests above
    # then demand its classification.
    routed = supervisor_graph._ACADEMIC_NAMES | supervisor_graph._LMS_NAMES
    missing = routed - {tool["name"] for tool in INVENTORY}
    assert not missing, f"refresh tests/fixtures/ssumcp_tools.json: {sorted(missing)}"


LMS_READ_TOOLS = {
    "read_lms_material",
    "get_lms_course_assignments",
    "read_lms_assignment",
    "get_lms_announcements",
    "read_lms_announcement",
    "read_lms_syllabus",
}


def test_lms_read_tools_are_routed_to_the_lms_agent_and_classified() -> None:
    assert LMS_READ_TOOLS <= supervisor_graph._LMS_NAMES
    assert LMS_READ_TOOLS <= privacy.ACADEMIC_RECORD_TOOLS


@pytest.mark.asyncio
async def test_startup_names_routed_tools_that_ssumcp_no_longer_lists(monkeypatch, caplog) -> None:
    import ssu_agent.mcp_client as mcp_client

    class _Client:
        async def list_tools(self):
            return [get_today_meal]

    monkeypatch.setattr(mcp_client, "create_mcp_client", lambda: _Client())
    with caplog.at_level("ERROR", logger="ssu_agent.supervisor.graph"):
        await build_supervisor_graph(llm=_ScriptedModel(script=[], responses=[]))
    [record] = [r for r in caplog.records if "missing from ssuMCP" in r.getMessage()]
    assert "read_lms_material" in record.getMessage()


# ── Real graph: checkpoint redaction ──────────────────────────────────────────

GPA = "3.87"
COURSE_GRADE = "자료구조 A+"
grade_calls: list[str] = []


@tool("get_auth_status")
def connected_auth_status(mcp_session_id: str) -> str:
    """Provider status with a valid SAINT connection."""
    return '{"status":"OK","providers":[{"provider":"SAINT","linked":true,"health":"VALID"}]}'


@tool
def get_my_grades(mcp_session_id: str) -> str:
    """u-SAINT 성적 조회"""
    grade_calls.append(mcp_session_id)
    return json.dumps(
        {"status": "OK", "data": {"gpa": GPA, "courses": [{"name": "자료구조", "grade": "A+"}]}},
        ensure_ascii=False,
    )


@tool
def get_today_meal() -> str:
    """오늘 학식"""
    return "오늘 학식: 비빔밥"


class _ScriptedModel(FakeMessagesListChatModel):
    """Streams scripted replies in order, recording every model input."""

    script: list
    seen: list = Field(default_factory=list)

    def bind_tools(self, tools, **kwargs):
        return self

    def _next(self, messages):
        self.seen.append(list(messages))
        return self.script.pop(0)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        return ChatResult(generations=[ChatGeneration(message=self._next(messages))])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        message = self._next(messages)
        if message.tool_calls:
            chunks = [
                {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": i}
                for i, tc in enumerate(message.tool_calls)
            ]
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=chunks))
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content=message.content))


def _call(name: str, call_id: str, **args) -> AIMessage:
    return AIMessage(content="", tool_calls=[{"id": call_id, "name": name, "args": args}])


async def _turn(
    graph, text: str, thread_id: str, session: str | None = "live-session", library: bool = False
) -> list[dict]:
    state = {
        "messages": [HumanMessage(content=text)],
        "mcp_session_id": None,
        "library_connected": library,
        "active_agent": None,
    }
    frames = [
        frame
        async for frame in main._stream_graph(
            state, {"configurable": {"thread_id": thread_id}}, session
        )
    ]
    return [json.loads(frame.removeprefix("data: ").strip()) for frame in frames]


def _text(events: list[dict]) -> str:
    return "".join(event["content"] for event in events if event["type"] == "text")


def _saved_bytes(saver: MemorySaver) -> bytes:
    """Everything the checkpointer would persist, as stored (serialized)."""
    return pickle.dumps((dict(saver.storage), dict(saver.writes), dict(saver.blobs)))


@pytest.fixture
def academic_graph(monkeypatch):
    grade_calls.clear()

    async def build(script: list, saver=None):
        model = _ScriptedModel(script=script, responses=[])
        graph = await build_supervisor_graph(
            all_tools=[connected_auth_status, get_my_grades, get_today_meal],
            llm=model,
            checkpointer=saver or MemorySaver(),
        )
        monkeypatch.setattr(main, "_graph", graph)
        return graph, model

    return build


FIRST_TURN = [
    _call("transfer_to_academic_agent", "route-1", query="내 성적 알려줘"),
    _call("get_my_grades", "grades-1"),
    AIMessage(content=f"누적 평점은 {GPA}이고 {COURSE_GRADE}를 받았어요."),
]


@pytest.mark.asyncio
async def test_grade_answer_reaches_the_client_but_not_the_checkpoint(academic_graph) -> None:
    saver = MemorySaver()
    graph, _model = await academic_graph(list(FIRST_TURN), saver)

    events = await _turn(graph, "내 성적 알려줘", "grades-thread")

    assert GPA in _text(events) and COURSE_GRADE in _text(events)
    assert privacy.REDACTED_ANSWER not in _text(events)
    assert events[-1]["type"] == "done"
    saved = _saved_bytes(saver)
    assert GPA.encode() not in saved
    assert COURSE_GRADE.encode() not in saved
    assert privacy.REDACTED_ANSWER.encode() in saved
    state = await graph.aget_state({"configurable": {"thread_id": "grades-thread"}})
    last = state.values["messages"][-1]
    assert last.name == "academic_agent" and privacy.REDACTED_ANSWER in last.content


@pytest.mark.asyncio
async def test_follow_up_sees_the_stand_in_and_looks_the_grades_up_again(academic_graph) -> None:
    graph, model = await academic_graph(
        [
            *FIRST_TURN,
            _call("transfer_to_academic_agent", "route-2", query="그럼 3.5 넘어?"),
            _call("get_my_grades", "grades-2"),
            AIMessage(content=f"네, {GPA}라서 3.5를 넘어요."),
        ]
    )
    await _turn(graph, "내 성적 알려줘", "follow-up-thread")
    model.seen.clear()

    events = await _turn(graph, "그럼 3.5 넘어?", "follow-up-thread")

    follow_up_input = repr(model.seen[1])  # the academic agent's first call
    assert privacy.REDACTED_ANSWER in follow_up_input
    assert GPA not in follow_up_input and COURSE_GRADE not in follow_up_input
    assert len(grade_calls) == 2
    assert "3.5를 넘어요" in _text(events)


@pytest.mark.asyncio
async def test_policy_answer_without_records_is_checkpointed_unchanged(academic_graph) -> None:
    graph, _model = await academic_graph(
        [
            _call("transfer_to_academic_agent", "route-1", query="학식"),
            AIMessage(content="재수강 성적 상한은 A0예요."),
        ]
    )

    await _turn(graph, "재수강하면 성적 최대 몇까지야?", "policy-thread", session=None)

    state = await graph.aget_state({"configurable": {"thread_id": "policy-thread"}})
    assert state.values["messages"][-1].content.endswith("재수강 성적 상한은 A0예요.")


@pytest.mark.asyncio
async def test_hitl_reservation_still_interrupts_and_resumes_after_a_redacted_turn(
    monkeypatch,
) -> None:
    from tests.test_stream_interrupt import (
        _make_content_and_artifact_prepare_tool,
        _make_recording_confirm_tool,
    )

    confirm_calls: list[dict] = []
    grade_calls.clear()
    model = _ScriptedModel(
        script=[
            *FIRST_TURN,
            # "도서관" routes deterministically, so the library agent answers next.
            _call("prepare_reserve_library_seat", "prepare-1", mcp_session_id="x", seat_id=42),
        ],
        responses=[],
    )
    graph = await build_supervisor_graph(
        all_tools=[
            connected_auth_status,
            get_my_grades,
            _make_content_and_artifact_prepare_tool(),
            _make_recording_confirm_tool(confirm_calls),
        ],
        llm=model,
        checkpointer=MemorySaver(),
    )
    monkeypatch.setattr(main, "_graph", graph)
    config = {"configurable": {"thread_id": "redacted-then-hitl"}}

    await _turn(graph, "내 성적 알려줘", "redacted-then-hitl")
    interrupted = await _turn(graph, "도서관 B-007 예약해줘", "redacted-then-hitl", library=True)
    assert any(event["type"] == "interrupt" for event in interrupted)

    request = main.ResumeRequest(
        thread_id="redacted-then-hitl",
        approved=True,
        action_id=314,
        mcp_session_id="fresh-session",
        library_connected=True,
    )
    frames = [
        frame
        async for frame in main._stream_graph(
            main.build_resume_command(request), config, "fresh-session"
        )
    ]
    resumed = [json.loads(frame.removeprefix("data: ").strip()) for frame in frames]
    assert confirm_calls == [{"mcp_session_id": "fresh-session", "action_id": 314}]
    assert resumed[-1]["type"] == "done"


# ── Conversation store and access event of a real turn ────────────────────────


@pytest.mark.asyncio
async def test_turn_that_looked_up_grades_keeps_only_metadata(academic_graph, monkeypatch) -> None:
    graph, _model = await academic_graph(list(FIRST_TURN))
    written: list[tuple] = []
    monkeypatch.setattr(records, "record_chat", lambda req, res: written.append((req, res)))
    monkeypatch.setattr(main, "_pool", None)
    state = {
        "messages": [HumanMessage(content="내 성적 알려줘")],
        "mcp_session_id": None,
        "library_connected": False,
        "active_agent": None,
    }
    request = records.ChatRequest(principal="20261234", thread_id="t1", question="내 성적 알려줘")
    async for _frame in main._metered(
        main._stream_graph(state, {"configurable": {"thread_id": "t1"}}, "live-session"),
        None,
        request=request,
    ):
        pass

    [(req, result)] = written
    assert result.route == "academic" and result.outcome == "ok" and result.admitted
    assert "get_my_grades" in result.tools and GPA in result.answer
    row = records._conversation_row(req, result, {"user": "anon"}, None)
    assert row[7] is False  # content_stored
    assert row[8] is None and row[9] is None  # question, answer
    assert row[6] == ["get_auth_status", "get_my_grades"]
