"""Supervisor hand-off narration must be suppressed; a direct answer must be shown.

After routing via ``transfer_to_*``, the supervisor LLM tends to also emit a filler
narration ("...에이전트에게 전달했습니다") that is NOT the real answer — the sub-agent's
reply is. ``_stream_graph`` holds supervisor text, drops it when a transfer fires, and
flushes it only when the supervisor answered directly (no routing).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import AsyncIterator

from langchain_core.callbacks import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from ssu_agent import main
from ssu_agent.supervisor.graph import build_supervisor_graph


class _Chunk:
    def __init__(self, text: str) -> None:
        self.content = text


class _FakeGraph:
    """Minimal stand-in that replays a fixed astream_events sequence."""

    def __init__(self, events: list[dict]) -> None:
        self._events = events

    async def astream_events(self, input_data, config, version):  # noqa: ARG002
        for event in self._events:
            yield event


class _StreamingMessagesListChatModel(BaseChatModel):
    responses: list[AIMessage]
    i: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _next_response(self) -> AIMessage:
        response = self.responses[self.i]
        self.i = self.i + 1 if self.i < len(self.responses) - 1 else 0
        return response

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs,
    ) -> ChatResult:
        return ChatResult(generations=[ChatGeneration(message=self._next_response())])

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs,
    ) -> AsyncIterator[ChatGenerationChunk]:
        response = self._next_response()
        chunks: list[AIMessageChunk] = []
        if response.content:
            chunks.append(AIMessageChunk(content=response.content))
        if response.tool_calls:
            chunks.append(
                AIMessageChunk(
                    content="",
                    tool_call_chunks=[
                        {
                            "name": tc["name"],
                            "args": json.dumps(tc.get("args", {}), ensure_ascii=False),
                            "id": tc.get("id"),
                            "index": idx,
                        }
                        for idx, tc in enumerate(response.tool_calls)
                    ],
                )
            )
        if not chunks:
            chunks.append(AIMessageChunk(content=""))
        chunks[-1].chunk_position = "last"
        for chunk in chunks:
            yield ChatGenerationChunk(message=chunk)

    @property
    def _llm_type(self) -> str:
        return "streaming-messages-list-chat-model"


def _model(node: str, text: str, tags: list[str] | None = None) -> dict:
    return {
        "event": "on_chat_model_stream",
        "name": "",
        "tags": tags or [],
        "metadata": {"langgraph_node": node},
        "data": {"chunk": _Chunk(text)},
    }


def _transfer(agent: str) -> dict:
    return {
        "event": "on_tool_start",
        "name": f"transfer_to_{agent}_agent",
        "metadata": {},
        "data": {},
    }


def _chain_start(node: str) -> dict:
    return {
        "event": "on_chain_start",
        "name": node,
        "metadata": {},
        "data": {},
    }


def _chain_messages(node: str, messages: list[AIMessage]) -> dict:
    return {
        "event": "on_chain_stream",
        "name": node,
        "tags": [],
        "metadata": {},
        "data": {"chunk": {"messages": messages}},
    }


async def _collect(
    input_data: dict | object | None = None,
    config: dict | None = None,
) -> list[dict]:
    out: list[dict] = []
    async for sse in main._stream_graph(input_data or {"messages": []}, config or {}):
        out.append(json.loads(sse[len("data: ") :].strip()))
    return out


async def test_supervisor_handoff_narration_is_dropped(monkeypatch) -> None:
    events = [
        _model(
            "agent",
            "도서관 2층 예약은 도서관 에이전트에게 전달했습니다.",
            tags=["supervisor_llm"],
        ),
        _transfer("library"),
        _chain_start("library_agent"),
        _model("library_agent", "좌석 예약은 도서관 로그인 후 이용할 수 있어요."),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))
    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert "전달했습니다" not in text  # supervisor narration suppressed
    assert "로그인 후 이용" in text  # sub-agent's real answer shown
    handoffs = [e for e in out if e["type"] == "handoff"]
    assert len(handoffs) == 1
    assert handoffs[0]["agent"] == "library"


async def test_deterministic_agent_entry_emits_handoff_once(monkeypatch) -> None:
    events = [
        _chain_start("library_agent"),
        _model("library_agent", "좌석 예약은 도서관 로그인 후 이용할 수 있어요."),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))
    out = await _collect()

    handoffs = [e for e in out if e["type"] == "handoff"]
    assert handoffs == [
        {
            "type": "handoff",
            "agent": "library",
            "status": "routing",
            "message": "library 에이전트로 전환 중...",
        }
    ]


async def test_subagent_tool_preamble_is_dropped(monkeypatch) -> None:
    events = [
        _chain_start("library_agent"),
        _model("agent", "도서관 5층 현황을 확인해드리겠습니다."),
        {
            "event": "on_tool_start",
            "name": "get_library_seat_status",
            "tags": [],
            "metadata": {},
            "data": {},
        },
        _model("agent", "[도서관 에이전트] 도서관 로그인 후 확인할 수 있습니다."),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))

    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert "현황을 확인해드리겠습니다" not in text
    assert text == "도서관 로그인 후 확인할 수 있습니다."


async def test_failed_provider_partial_text_is_dropped_before_fallback(monkeypatch) -> None:
    events = [
        _chain_start("academic_agent"),
        {"event": "on_chat_model_start", "name": "first", "tags": [], "data": {}},
        _model("agent", "실패한 provider의 부분 응답"),
        {"event": "on_chat_model_error", "name": "first", "tags": [], "data": {}},
        {"event": "on_chat_model_start", "name": "fallback", "tags": [], "data": {}},
        _model("agent", "[학사 에이전트] 최종 답변"),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))

    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert text == "최종 답변"


async def test_failed_supervisor_partial_text_is_dropped_before_fallback(monkeypatch) -> None:
    supervisor_tags = ["supervisor_llm"]
    events = [
        {
            "event": "on_chat_model_start",
            "name": "first",
            "tags": supervisor_tags,
            "data": {},
        },
        _model("model", "실패한 supervisor의 부분 응답", tags=supervisor_tags),
        {
            "event": "on_chat_model_error",
            "name": "first",
            "tags": supervisor_tags,
            "data": {},
        },
        {
            "event": "on_chat_model_start",
            "name": "fallback",
            "tags": supervisor_tags,
            "data": {},
        },
        _model("model", "최종 supervisor 답변", tags=supervisor_tags),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))

    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert text == "최종 supervisor 답변"


def test_every_ssumcp_tool_has_a_korean_activity_label() -> None:
    # The chat shows this label while a tool runs; without one it showed the raw name.
    inventory = json.loads(
        (Path(__file__).parent / "fixtures" / "ssumcp_tools.json").read_text(encoding="utf-8")
    )["tools"]
    unlabeled = {tool["name"] for tool in inventory} - main._TOOL_LABELS.keys()
    assert not unlabeled, f"add to ssu_agent/main.py _TOOL_LABELS: {sorted(unlabeled)}"


async def test_supervisor_direct_answer_is_kept(monkeypatch) -> None:
    # No routing: the supervisor's own answer IS the response and must be shown.
    events = [_model("agent", "안녕하세요! 무엇을 도와드릴까요?", tags=["supervisor_llm"])]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))
    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert "무엇을 도와드릴까요" in text


async def test_replaced_subagent_auth_url_is_not_flushed_after_safe_reply(monkeypatch) -> None:
    unsafe_url = "https://ssumcp.duckdns.org/api/mcp/auth/saint/start?state=secret"
    safe_reply = "[학사 에이전트] 화면 상단의 ‘연결’에서 u-SAINT를 연결해 주세요."
    events = [
        _chain_start("academic_agent"),
        _model("agent", unsafe_url),
        _chain_messages("agent", [AIMessage(content=safe_reply, id="safe-auth-reply")]),
    ]
    monkeypatch.setattr(main, "_graph", _FakeGraph(events))

    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert text == "화면 상단의 ‘연결’에서 u-SAINT를 연결해 주세요."
    assert unsafe_url not in text
    assert "/api/mcp/auth/" not in text


async def test_supervisor_auth_url_hallucination_is_replaced_before_flush(monkeypatch) -> None:
    unsafe_url = "https://ssumcp.duckdns.org/api/mcp/auth/lms/start?state=secret"
    monkeypatch.setattr(
        main,
        "_graph",
        _FakeGraph([_model("agent", unsafe_url, tags=["supervisor_llm"])]),
    )

    out = await _collect()

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert "화면 상단의 ‘연결’" in text
    assert unsafe_url not in text


async def test_real_supervisor_graph_suppresses_handoff_narration(monkeypatch) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    # Deliberately avoid the library keywords handled by _deterministic_route so
    # this test exercises the production create_agent supervisor migration.
    query = "이 요청을 담당 에이전트에게 처리해줘"
    llm = _StreamingMessagesListChatModel(
        responses=[
            AIMessage(
                content="도서관 좌석 예약은 도서관 에이전트에게 전달했습니다.",
                tool_calls=[
                    {
                        "id": "call-transfer-library",
                        "name": "transfer_to_library_agent",
                        "args": {"query": query},
                        "type": "tool_call",
                    }
                ],
            ),
            AIMessage(content="[도서관 에이전트] 좌석 예약은 도서관 로그인 후 이용할 수 있어요."),
        ]
    )
    graph = await build_supervisor_graph(
        all_tools=[],
        llm=llm,
        checkpointer=MemorySaver(),
    )
    monkeypatch.setattr(main, "_graph", graph)

    out = await _collect(
        {
            "messages": [HumanMessage(content=query)],
            "mcp_session_id": None,
            "library_connected": False,
            "active_agent": None,
        },
        {"configurable": {"thread_id": "real-supervisor-narration"}},
    )

    text = "".join(e["content"] for e in out if e["type"] == "text")
    assert "전달했습니다" not in text
    assert "좌석 예약은 도서관 로그인 후 이용할 수 있어요" in text
    assert any(e["type"] == "handoff" and e["agent"] == "library" for e in out)


async def test_mixed_domain_question_answers_the_first_and_names_the_rest(monkeypatch) -> None:
    from langgraph.checkpoint.memory import MemorySaver

    query = "시간표랑 이번 주 과제 같이 알려줘"
    llm = _StreamingMessagesListChatModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "id": f"t-{agent}",
                        "name": f"transfer_to_{agent}_agent",
                        "args": {"query": query},
                    }
                    for agent in ("academic", "lms")
                ],
            ),
            AIMessage(content="월요일 1교시 자료구조예요."),
        ]
    )
    graph = await build_supervisor_graph(all_tools=[], llm=llm, checkpointer=MemorySaver())
    monkeypatch.setattr(main, "_graph", graph)

    out = await _collect(
        {
            "messages": [HumanMessage(content=query)],
            "mcp_session_id": None,
            "library_connected": False,
            "active_agent": None,
        },
        {"configurable": {"thread_id": "mixed-domains"}},
    )

    text = "".join(e["content"] for e in out if e["type"] == "text")
    notice, answer = text.split("\n\n", 1)
    assert "학사(시간표·성적 등) 질문부터" in notice
    assert "LMS(과제·강의자료 등) 질문은 따로 다시 보내 주세요." in notice
    assert "u-SAINT를 연결한 뒤" in answer  # the academic agent replied
    assert [e["agent"] for e in out if e["type"] == "handoff"][-1] == "academic"
    assert out[-1]["type"] == "done"
