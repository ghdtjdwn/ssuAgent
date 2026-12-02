"""Metrics endpoint, closed label sets and JSON log lines (ADR 0029)."""

from __future__ import annotations

import json
import logging
import socket
import urllib.request

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage
from prometheus_client import REGISTRY

from ssu_agent import config, llm_factory, main, observability, usage
from tests.test_main_security import client, owner_pool  # noqa: F401 - fixtures


def _value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


# ── Endpoint placement ────────────────────────────────────────────────────────


def test_public_app_does_not_serve_metrics(monkeypatch):
    assert all("/metrics" not in getattr(route, "path", "") for route in main.app.routes)
    assert TestClient(main.app).get("/metrics").status_code == 404


def test_metrics_listener_serves_on_its_own_port(monkeypatch):
    port = _free_port()
    monkeypatch.setattr(config, "METRICS_PORT", port)
    monkeypatch.setattr(config, "METRICS_BIND_ADDRESS", "127.0.0.1")
    server = observability.start_metrics_server()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as response:
            body = response.read().decode()
    finally:
        server.shutdown()
    assert "ssuagent_turns_total" in body
    assert "# TYPE ssuagent_turn_duration_seconds histogram" in body


def test_metrics_listener_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(config, "METRICS_PORT", 0)
    assert observability.start_metrics_server() is None


# ── A turn moves the expected series ──────────────────────────────────────────


def _model_end(model: str) -> dict:
    message = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 1_000,
            "output_tokens": 100,
            "total_tokens": 1_100,
            "input_token_details": {"cache_read": 900},
        },
        response_metadata={"model_name": model},
    )
    return {"event": "on_chat_model_end", "name": "m", "data": {"output": message}}


_EVENTS = [
    _model_end("claude-haiku-5-5"),
    {"event": "on_tool_start", "name": "transfer_to_academic_agent", "data": {}},
    {"event": "on_tool_end", "name": "transfer_to_academic_agent", "data": {"output": "x"}},
    {"event": "on_chain_start", "name": "academic_agent", "data": {}},
    {"event": "on_tool_start", "name": "search_academic_policy_sources", "data": {}},
    {
        "event": "on_tool_end",
        "name": "search_academic_policy_sources",
        "data": {"output": '{"status": "UPSTREAM_UNAVAILABLE"}'},
    },
    {"event": "on_tool_start", "name": "get_academic_calendar", "data": {}},
    {
        "event": "on_tool_end",
        "name": "get_academic_calendar",
        "data": {"output": ToolMessage(content="no", tool_call_id="c", status="error")},
    },
    {"event": "on_tool_start", "name": "get_today_meal", "data": {}},
    {"event": "on_tool_error", "name": "get_today_meal", "data": {"error": TimeoutError()}},
    _model_end("claude-sonnet-5-5"),
]


class _Graph:
    def __init__(self, events):
        self.events = events

    async def astream_events(self, input_data, config, version):  # noqa: ARG002
        for event in self.events:
            yield event


async def _admit_everything(pool, ref, day=None):
    return None


@pytest.fixture
def metered(monkeypatch):
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(usage, "admit_turn", _admit_everything)
    monkeypatch.setattr(usage, "record_in_background", lambda *args, **kwargs: None)


def _state() -> dict:
    return {
        "messages": [],
        "mcp_session_id": None,
        "library_connected": False,
        "active_agent": None,
    }


async def _run(caller: str = "abc") -> list[str]:
    frames = main._metered(main._stream_graph(_state(), {}, None), caller)
    return [frame async for frame in frames]


async def test_a_turn_moves_turn_llm_token_cost_and_tool_series(monkeypatch, metered):
    monkeypatch.setattr(main, "_graph", _Graph(_EVENTS))
    before = {
        "turn": _value("ssuagent_turns_total", route="academic", outcome="ok"),
        "duration": _value("ssuagent_turn_duration_seconds_count", route="academic", outcome="ok"),
        "haiku": _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="ok"),
        "sonnet": _value("ssuagent_llm_calls_total", model="claude-sonnet-5-5", outcome="ok"),
        "read": _value("ssuagent_llm_tokens_total", model="claude-haiku-5-5", kind="cache_read"),
        "cost": _value("ssuagent_llm_cost_usd_total", model="claude-sonnet-5-5"),
        "envelope": _value(
            "ssuagent_tool_calls_total", tool="search_academic_policy_sources", outcome="tool_error"
        ),
        "error_result": _value(
            "ssuagent_tool_calls_total", tool="get_academic_calendar", outcome="tool_error"
        ),
        "exception": _value(
            "ssuagent_tool_calls_total", tool="get_today_meal", outcome="exception"
        ),
        "timeout": _value("ssuagent_mcp_errors_total", kind="timeout"),
    }

    await _run()

    assert _value("ssuagent_turns_total", route="academic", outcome="ok") == before["turn"] + 1
    assert (
        _value("ssuagent_turn_duration_seconds_count", route="academic", outcome="ok")
        == before["duration"] + 1
    )
    haiku = _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="ok")
    assert haiku == before["haiku"] + 1
    sonnet = _value("ssuagent_llm_calls_total", model="claude-sonnet-5-5", outcome="ok")
    assert sonnet == before["sonnet"] + 1
    read = _value("ssuagent_llm_tokens_total", model="claude-haiku-5-5", kind="cache_read")
    assert read == before["read"] + 900
    cost = _value("ssuagent_llm_cost_usd_total", model="claude-sonnet-5-5")
    assert cost - before["cost"] == pytest.approx((100 * 2 + 900 * 0.10 + 100 * 10) / 1e6)
    assert (
        _value(
            "ssuagent_tool_calls_total", tool="search_academic_policy_sources", outcome="tool_error"
        )
        == before["envelope"] + 1
    )
    assert (
        _value("ssuagent_tool_calls_total", tool="get_academic_calendar", outcome="tool_error")
        == before["error_result"] + 1
    )
    assert (
        _value("ssuagent_tool_calls_total", tool="get_today_meal", outcome="exception")
        == before["exception"] + 1
    )
    assert _value("ssuagent_mcp_errors_total", kind="timeout") == before["timeout"] + 1
    assert _value("ssuagent_turns_in_flight") == 0


async def test_refused_and_failed_turns_are_counted_by_outcome(monkeypatch, metered):
    async def over_cap(pool, ref, day=None):
        return usage.LimitHit("global", "cost")

    before = _value("ssuagent_turns_total", route="none", outcome="usage_limit_global")
    monkeypatch.setattr(usage, "admit_turn", over_cap)
    await _run()
    assert _value("ssuagent_turns_total", route="none", outcome="usage_limit_global") == before + 1

    class Broken:
        async def astream_events(self, input_data, config, version):  # noqa: ARG002
            raise RuntimeError("boom")
            yield  # pragma: no cover

    monkeypatch.setattr(usage, "admit_turn", _admit_everything)
    monkeypatch.setattr(main, "_graph", Broken())
    before = _value("ssuagent_turns_total", route="supervisor", outcome="error")
    await _run()
    assert _value("ssuagent_turns_total", route="supervisor", outcome="error") == before + 1


def test_llm_failures_and_fallback_serves_are_counted():
    class Overloaded(Exception):
        status_code = 529

    class BadRequest(Exception):
        status_code = 400

    capacity = _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="capacity")
    error = _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="error")
    served = _value("ssuagent_fallback_serves_total", agent="academic", model="claude-sonnet-5-5")

    llm_factory.log_provider_failure("supervisor", "#0 claude-haiku-5-5", Overloaded())
    llm_factory.log_provider_failure("supervisor", "#0 claude-haiku-5-5", BadRequest())
    llm_factory.log_fallback_served("학사 에이전트", "claude-sonnet-5-5", 1)

    assert (
        _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="capacity")
        == capacity + 1
    )
    assert (
        _value("ssuagent_llm_calls_total", model="claude-haiku-5-5", outcome="error") == error + 1
    )
    assert (
        _value("ssuagent_fallback_serves_total", agent="academic", model="claude-sonnet-5-5")
        == served + 1
    )


def test_login_and_resume_rejections_and_hitl_decisions(client, monkeypatch):  # noqa: F811
    login = _value("ssuagent_request_rejections_total", reason="login_required")
    cancelled = _value("ssuagent_hitl_total", event="cancelled")
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)
    assert client.post("/agent/stream", json={"message": "x"}).status_code == 401
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", False)
    resume = client.post("/agent/resume", json={"thread_id": "t1", "approved": False})
    assert resume.status_code == 200
    assert _value("ssuagent_request_rejections_total", reason="login_required") == login + 1
    assert _value("ssuagent_hitl_total", event="cancelled") == cancelled + 1


# ── Closed label sets ─────────────────────────────────────────────────────────


def test_unbounded_names_collapse_to_other():
    assert observability._model_label("claude-haiku-5-5-20261201") == "claude-haiku-5-5"
    assert observability._model_label("mystery-model") == "other"
    assert observability._tool_label("Bad Tool Name!") == "other"
    observability._seen_tools.update(f"tool_{i}" for i in range(80))
    try:
        assert observability._tool_label("brand_new_tool") == "other"
    finally:
        observability._seen_tools.difference_update(f"tool_{i}" for i in range(80))


_ALLOWED = {
    "route": set(observability.ROUTES),
    "outcome": set(observability.TURN_OUTCOMES)
    | set(observability.LLM_OUTCOMES)
    | set(observability.TOOL_OUTCOMES),
    "model": set(usage.PRICES) | {"other"},
    "kind": set(observability.TOKEN_KINDS) | set(observability.MCP_ERROR_KINDS),
    "agent": {"supervisor", "academic", "library", "lms"},
    "event": set(observability.HITL_EVENTS),
    "scope": set(observability.ALERT_SCOPES),
    "level": set(observability.ALERT_LEVELS),
    "result": set(observability.ALERT_RESULTS),
    "operation": set(observability.STORE_OPERATIONS),
    "reason": set(observability.REJECTION_REASONS) | set(observability.DROP_REASONS),
    "record": set(observability.RECORD_KINDS),
    "le": None,  # histogram bucket bounds
    "tool": None,  # checked against the pattern and cap below
}


async def test_every_ssuagent_label_value_is_from_a_closed_set(monkeypatch, metered):
    monkeypatch.setattr(main, "_graph", _Graph(_EVENTS))
    await _run()
    seen_tools: set[str] = set()
    for metric in REGISTRY.collect():
        if not metric.name.startswith("ssuagent_"):
            continue
        for sample in metric.samples:
            for label, value in sample.labels.items():
                assert label in _ALLOWED, (metric.name, label)
                allowed = _ALLOWED[label]
                if label == "tool":
                    assert value == "other" or observability._TOOL_NAME_RE.fullmatch(value)
                    seen_tools.add(value)
                elif allowed is not None:
                    assert value in allowed, (metric.name, label, value)
    assert len(seen_tools) <= observability._MAX_TOOL_LABELS + 1


# ── JSON logs ─────────────────────────────────────────────────────────────────


def _record(message: str, exc: BaseException | None = None) -> logging.LogRecord:
    exc_info = (type(exc), exc, None) if exc else None
    return logging.LogRecord("ssu_agent.main", logging.WARNING, __file__, 1, message, (), exc_info)


def test_json_log_line_shape():
    token = observability.turn_id.set("0123456789abcdef")
    try:
        line = observability.JsonFormatter().format(
            _record("agent stream failed: type=TimeoutError", RuntimeError("secret detail"))
        )
    finally:
        observability.turn_id.reset(token)
    entry = json.loads(line)
    assert set(entry) == {"ts", "level", "logger", "msg", "turn_id", "exc_type"}
    assert entry["level"] == "warning"
    assert entry["logger"] == "ssu_agent.main"
    assert entry["turn_id"] == "0123456789abcdef"
    assert entry["exc_type"] == "RuntimeError"
    assert "secret detail" not in line and "\n" not in line


def test_json_log_line_without_a_turn():
    entry = json.loads(observability.JsonFormatter().format(_record("startup")))
    assert set(entry) == {"ts", "level", "logger", "msg"}


def test_log_format_switch(monkeypatch):
    monkeypatch.setattr(config, "LOG_FORMAT", "text")
    assert not isinstance(observability.formatter(), observability.JsonFormatter)
    monkeypatch.setattr(config, "LOG_FORMAT", "json")
    assert isinstance(observability.formatter(), observability.JsonFormatter)


def test_json_is_the_default_log_format():
    assert config.LOG_FORMAT == "json"
    assert config.METRICS_PORT == 9464
