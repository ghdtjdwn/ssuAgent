"""Claude-only resilience: tool failures stay tool results, capacity failures fall back.

With one provider family, a tool exception counted as a provider failure ended the
turn, and a busy primary model had nowhere to fall through to. These tests drive the
real supervisor graph and SSE filter with fake models.
"""

from __future__ import annotations

import json

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import MemorySaver

from ssu_agent import main
from ssu_agent.agents import academic, library, lms
from ssu_agent.supervisor import graph as supervisor_graph
from ssu_agent.supervisor.graph import build_supervisor_graph


class _RecordingModel(FakeMessagesListChatModel):
    seen: list = []

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


class _RateLimitError(Exception):
    status_code = 429


class _OverloadedError(Exception):
    status_code = 529


class _FailingModel(FakeMessagesListChatModel):
    error: type[Exception] = _RateLimitError

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        raise self.error("capacity")


def _state(text: str) -> dict:
    return {
        "messages": [HumanMessage(content=text)],
        "mcp_session_id": None,
        "library_connected": False,
        "active_agent": None,
    }


async def _last_answer(graph, thread_id: str) -> str:
    # The fake models do not stream tokens, so read the checkpointed answer.
    state = await graph.aget_state({"configurable": {"thread_id": thread_id}})
    return state.values["messages"][-1].content


async def _stream(graph, text: str, thread_id: str, monkeypatch) -> list[dict]:
    monkeypatch.setattr(main, "_graph", graph)
    frames = [
        frame
        async for frame in main._stream_graph(
            _state(text), {"configurable": {"thread_id": thread_id}}, None
        )
    ]
    return [json.loads(frame.removeprefix("data: ").strip()) for frame in frames]


def _use_sequence(monkeypatch, sequence: list) -> None:
    for module in (supervisor_graph, academic, library, lms):
        monkeypatch.setattr(module, "get_llm_sequence", lambda: list(sequence))


async def test_supervisor_tool_exception_reaches_the_model_and_the_turn_completes(monkeypatch):
    @tool
    async def get_today_meal() -> str:
        """Get today's cafeteria meal."""
        raise RuntimeError("transport failed with secret-arg")

    model = _RecordingModel(
        responses=[
            AIMessage(
                content="",
                tool_calls=[{"id": "call-meal", "name": "get_today_meal", "args": {}}],
            ),
            AIMessage(content="식단 서비스가 지금 응답하지 않아요. 잠시 후 다시 시도해 주세요."),
        ],
        seen=[],
    )
    graph = await build_supervisor_graph(
        all_tools=[get_today_meal], llm=model, checkpointer=MemorySaver()
    )

    events = await _stream(graph, "오늘 학식 뭐야?", "tool-exception", monkeypatch)

    assert not [e for e in events if e["type"] == "error"]
    assert "식단 서비스가 지금 응답하지 않아요" in await _last_answer(graph, "tool-exception")
    tool_results = [m for m in model.seen[-1] if isinstance(m, ToolMessage)]
    assert len(tool_results) == 1
    assert tool_results[0].status == "error"
    assert "get_today_meal 호출이 실패했습니다(RuntimeError)" in tool_results[0].content
    assert "secret-arg" not in tool_results[0].content


@pytest.mark.parametrize("error", [_RateLimitError, _OverloadedError])
async def test_busy_primary_falls_through_to_the_fallback_model(monkeypatch, error):
    fallback = _RecordingModel(responses=[AIMessage(content="안녕하세요! 무엇을 도와드릴까요?")])
    _use_sequence(monkeypatch, [_FailingModel(responses=[], error=error), fallback])
    graph = await build_supervisor_graph(all_tools=[], checkpointer=MemorySaver())

    events = await _stream(graph, "안녕", f"fallback-{error.__name__}", monkeypatch)

    assert not [e for e in events if e["type"] == "error"]
    assert "무엇을 도와드릴까요" in await _last_answer(graph, f"fallback-{error.__name__}")


async def test_all_claude_models_busy_returns_the_capacity_message(monkeypatch):
    _use_sequence(
        monkeypatch,
        [
            _FailingModel(responses=[], error=_RateLimitError),
            _FailingModel(responses=[], error=_OverloadedError),
        ],
    )
    graph = await build_supervisor_graph(all_tools=[], checkpointer=MemorySaver())

    events = await _stream(graph, "안녕", "all-busy", monkeypatch)

    errors = [e for e in events if e["type"] == "error"]
    assert errors and errors[0]["message"].startswith("지금 AI 요청이 많아")


class _ScriptedStreamingModel(FakeMessagesListChatModel):
    """Streams each scripted message; an exception entry is raised instead."""

    script: list
    step: int = 0

    def bind_tools(self, tools, **kwargs):
        return self

    def _next(self):
        item = self.script[self.step]
        self.step += 1
        if isinstance(item, Exception):
            raise item
        return item

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        from langchain_core.outputs import ChatGeneration, ChatResult

        return ChatResult(generations=[ChatGeneration(message=self._next())])

    def _stream(self, messages, stop=None, run_manager=None, **kwargs):
        from langchain_core.messages import AIMessageChunk
        from langchain_core.outputs import ChatGenerationChunk

        message = self._next()
        if message.tool_calls:
            chunks = [
                {"name": tc["name"], "args": json.dumps(tc["args"]), "id": tc["id"], "index": 0}
                for tc in message.tool_calls
            ]
            yield ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=chunks))
            return
        yield ChatGenerationChunk(message=AIMessageChunk(content=message.content))


def _route(agent: str, *, with_meal: bool = False) -> AIMessage:
    calls = [{"id": f"call-{agent}", "name": f"transfer_to_{agent}", "args": {"query": "q"}}]
    if with_meal:
        # A routing call batched with a public tool does not end the supervisor loop
        # (routing tools are return_direct only on their own), so the model runs again.
        calls.append({"id": "call-meal", "name": "get_today_meal", "args": {}})
    return AIMessage(content="", tool_calls=calls)


@tool
def get_today_meal() -> str:
    """오늘 학식"""
    return "오늘 학식: 비빔밥"


async def test_fallback_direct_answer_after_a_failed_routing_attempt_reaches_the_client(
    monkeypatch,
):
    primary = _ScriptedStreamingModel(
        script=[_route("academic_agent", with_meal=True), _OverloadedError("overloaded")],
        responses=[],
    )
    fallback = _ScriptedStreamingModel(
        script=[AIMessage(content="안녕하세요! 무엇을 도와드릴까요?")], responses=[]
    )
    _use_sequence(monkeypatch, [primary, fallback])
    graph = await build_supervisor_graph(all_tools=[get_today_meal], checkpointer=MemorySaver())

    events = await _stream(graph, "안녕", "route-then-fail", monkeypatch)

    text = "".join(e["content"] for e in events if e["type"] == "text")
    assert text == "안녕하세요! 무엇을 도와드릴까요?"
    assert events[-1]["type"] == "done"


async def test_fallback_that_routes_elsewhere_announces_its_own_agent(monkeypatch):
    primary = _ScriptedStreamingModel(
        script=[_route("academic_agent", with_meal=True), _OverloadedError("overloaded")],
        responses=[],
    )
    fallback = _ScriptedStreamingModel(script=[_route("lms_agent")], responses=[])
    _use_sequence(monkeypatch, [primary, fallback])
    graph = await build_supervisor_graph(all_tools=[get_today_meal], checkpointer=MemorySaver())

    events = await _stream(graph, "이것 좀 처리해줘", "route-elsewhere", monkeypatch)

    assert [e["agent"] for e in events if e["type"] == "handoff"] == ["academic", "lms"]
    text = "".join(e["content"] for e in events if e["type"] == "text")
    assert "LMS" in text and "전달했습니다" not in text


async def test_turn_past_the_deadline_is_cancelled_with_the_capacity_message(monkeypatch):
    import asyncio

    from ssu_agent import config

    cancelled = asyncio.Event()

    class _SlowGraph:
        async def astream_events(self, input_data, config, version):  # noqa: ARG002
            yield {"event": "on_tool_start", "name": "get_today_meal", "data": {}}
            try:
                await asyncio.sleep(30)  # a fallback re-running a slow tool loop
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield {"event": "on_chat_model_stream", "data": {"chunk": AIMessage("late")}}

    monkeypatch.setattr(config, "AGENT_TURN_DEADLINE_SECONDS", 0.05)
    events = await _stream(_SlowGraph(), "오늘 학식 뭐야?", "deadline", monkeypatch)

    assert [e["type"] for e in events] == ["tool", "error"]
    assert events[-1]["message"].startswith("지금 AI 요청이 많아")
    assert cancelled.is_set()
