"""Chat access events: the contract line, geo headers, refusals and the drop path (ADR 0030)."""

from __future__ import annotations

import asyncio
import io
import json
import logging
from datetime import UTC, datetime

import pytest

from ssu_agent import config, main, observability, records, usage
from tests.test_main_security import client, owner_pool  # noqa: F401 - fixtures

KEY = "test-usage-hmac-key-0123456789abcdef"
TS = datetime(2026, 12, 2, 3, 4, 5, 678_000, tzinfo=UTC)


def _turn() -> usage.TurnUsage:
    turn = usage.TurnUsage()
    turn.input_tokens, turn.output_tokens = 120, 30
    turn.cache_read_tokens, turn.cache_write_tokens = 900, 50
    turn.cost_microusd = 123.4567
    return turn


def test_event_matches_the_contract_and_carries_no_identity(monkeypatch) -> None:
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", KEY)
    request = records.ChatRequest(
        principal="20231234",
        thread_id="thread-1",
        question="내 학번은 20231234야",
        geo_country="KR",
        geo_city="Seoul",
        rid="0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b",
    )
    result = records.ChatResult(
        route="academic", outcome="ok", duration_ms=1520, admitted=True, usage=_turn()
    )

    event = records.access_event(request, result, TS)
    line = records.access_line(event)

    assert line.startswith('{"kind":"access","v":1,')
    assert list(event) == [
        "kind", "v", "ts", "service", "type", "channel", "user", "session", "client",
        "provider", "action", "outcome", "status", "duration_ms", "ip_prefix", "geo_country",
        "geo_city", "geo_lat", "geo_lon", "net_org", "via", "ua", "rid", "tokens", "cost_usd",
    ]  # fmt: skip
    assert event["ts"] == "2026-12-02T03:04:05.678Z"
    assert event["user"] == "u:f8bbb7da574ced40"  # the contract's test vector
    assert event["session"].startswith("s:") and len(event["session"]) == 18
    assert (event["service"], event["type"], event["channel"]) == ("ssuagent", "chat", "web")
    assert (event["provider"], event["action"], event["outcome"]) == ("saint", "academic", "ok")
    assert event["status"] == "OK" and event["duration_ms"] == 1520
    assert "ip" not in event  # no raw IP on either face
    assert (event["ip_prefix"], event["net_org"], event["via"]) == ("none", "none", "proxy")
    assert (event["geo_lat"], event["geo_lon"]) == (None, None)
    assert event["tokens"] == 1100 and event["cost_usd"] == 0.000123
    assert (event["geo_country"], event["geo_city"]) == ("KR", "Seoul")
    assert "20231234" not in line and "학번" not in line


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        ("ok", "ok"),
        ("interrupted", "ok"),
        ("usage_limit_user", "refused"),
        ("turn_in_progress", "refused"),
        ("login_required", "refused"),
        ("no_pending_action", "refused"),
        ("turn_budget", "refused"),
        ("capacity", "error"),
        ("deadline", "error"),
        ("disconnected", "error"),
    ],
)
def test_turn_outcomes_map_to_the_contract(outcome, expected) -> None:
    event = records.access_event(
        records.ChatRequest(), records.ChatResult(route="none", outcome=outcome), TS
    )
    assert event["outcome"] == expected and event["status"] == outcome.upper()
    assert event["user"] == "anon" and event["session"] == "none"
    assert (event["geo_country"], event["geo_city"]) == ("none", "none")


class _Headers(dict):
    def get(self, key, default=None):
        return super().get(key.lower(), default)


@pytest.mark.parametrize(
    ("headers", "agent_key", "expected"),
    [
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "Seoul"}, "k", ("KR", "Seoul")),
        ({"x-agent-geo-country": "kr", "x-agent-geo-city": "S%C3%A3o%20Paulo"}, "k",
         ("KR", "São Paulo")),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "Seoul"}, "wrong", (None, None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "Seoul"}, None, (None, None)),
        ({"x-agent-geo-country": "KOR", "x-agent-geo-city": "Seoul"}, "k", (None, None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "<script>"}, "k", ("KR", None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "%ED%99%8D%EA%B8%B8%EB%8F%99"}, "k",
         ("KR", None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "a%0A%22b"}, "k", ("KR", None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "x" * 65}, "k", ("KR", None)),
        ({"x-agent-geo-country": "KR"}, "k", ("KR", None)),
        ({"x-agent-geo-country": "KR", "x-agent-geo-city": "Seoul"}, "k\u00e9", (None, None)),
    ],
)  # fmt: skip
def test_geo_headers_need_the_proxy_key_and_a_valid_format(
    monkeypatch, headers, agent_key, expected
) -> None:
    monkeypatch.setattr(config, "AGENT_API_KEY", "k")
    assert records.geo_from_headers(_Headers(headers), agent_key) == expected


def test_geo_headers_are_ignored_without_a_configured_proxy_key(monkeypatch) -> None:
    monkeypatch.setattr(config, "AGENT_API_KEY", "")
    headers = _Headers({"x-agent-geo-country": "KR", "x-agent-geo-city": "Seoul"})
    assert records.geo_from_headers(headers, "") == (None, None)


def test_request_id_is_bounded() -> None:
    assert (
        records.request_id(_Headers({"x-trace-id": "0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b"}))
        == "0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b"
    )
    assert records.request_id(_Headers({"x-trace-id": "ab" * 16})) == "ab" * 16
    # A student id or any other free-form value never reaches the shipped line.
    assert records.request_id(_Headers({"x-trace-id": "20235555"})) == "none"
    assert records.request_id(_Headers({"x-trace-id": "abc-123"})) == "none"
    assert records.request_id(_Headers({"x-trace-id": "a" * 65})) == "none"
    assert records.request_id(_Headers({})) == "none"


def test_line_goes_to_stdout_through_the_listener(monkeypatch) -> None:
    out = io.StringIO()
    previous = records._stdout.setStream(out)
    records._line_listener.start()
    try:
        records.record_chat(records.ChatRequest(), records.ChatResult(route="none", outcome="ok"))
    finally:
        records._line_listener.stop()
        records._stdout.setStream(previous)
    [line] = out.getvalue().splitlines()
    assert line.startswith('{"kind":"access","v":1,') and json.loads(line)["type"] == "chat"


def test_a_full_line_queue_drops_and_counts_instead_of_blocking(monkeypatch) -> None:
    import queue

    full = queue.Queue(maxsize=1)
    full.put_nowait("occupied")
    handler = records._DroppingQueueHandler(full)
    before = observability.RECORDS_DROPPED.labels("access_line", "queue_full")._value.get()
    handler.handle(logging.LogRecord("ssuai.access", logging.INFO, "", 0, "{}", None, None))
    after = observability.RECORDS_DROPPED.labels("access_line", "queue_full")._value.get()
    assert after == before + 1


@pytest.mark.asyncio
async def test_database_rows_are_queued_and_a_full_queue_drops(monkeypatch) -> None:
    queued: asyncio.Queue = asyncio.Queue(maxsize=2)
    monkeypatch.setattr(records, "_db_queue", queued)
    admitted = records.ChatResult(route="supervisor", outcome="ok", admitted=True)
    refused = records.ChatResult(route="none", outcome="service_busy")

    records.record_chat(records.ChatRequest(principal="20231234"), admitted)
    assert [kind for _sql, _row, kind in queued._queue] == ["access", "conversation"]
    before = observability.RECORDS_DROPPED.labels("access", "queue_full")._value.get()
    records.record_chat(records.ChatRequest(), refused)
    after = observability.RECORDS_DROPPED.labels("access", "queue_full")._value.get()
    assert after == before + 1 and queued.qsize() == 2
    _sql, event_row, _kind = queued._queue[0]
    assert event_row[0] == "20231234"  # the database row is identifiable


def test_refused_requests_leave_an_access_event(client, monkeypatch) -> None:  # noqa: F811
    seen: list[tuple] = []
    monkeypatch.setattr(records, "record_chat", lambda req, res: seen.append((req, res)))
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)

    assert client.post("/agent/stream", json={"message": "안녕"}).status_code == 401
    assert (
        client.post("/agent/resume", json={"thread_id": "t1", "approved": True}).status_code == 401
    )

    assert [(res.route, res.outcome, res.admitted) for _req, res in seen] == [
        ("none", "login_required", False),
        ("resume", "login_required", False),
    ]
    assert seen[0][0].question == "안녕" and seen[0][0].principal is None


def test_a_turn_records_its_request_context(client, monkeypatch) -> None:  # noqa: F811
    seen: list[tuple] = []
    monkeypatch.setattr(records, "record_chat", lambda req, res: seen.append((req, res)))
    monkeypatch.setattr(config, "AGENT_API_KEY", "proxy-key")

    response = client.post(
        "/agent/stream",
        json={"message": "안녕", "thread_id": "thread-9", "principal": "20231234"},
        headers={
            "X-Agent-Key": "proxy-key",
            "X-Agent-Geo-Country": "KR",
            "X-Agent-Geo-City": "Seoul",
            "X-Trace-Id": "0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b",
        },
    )

    assert response.status_code == 200
    [(request, _result)] = seen
    assert (request.principal, request.thread_id, request.question) == (
        "20231234",
        "thread-9",
        "안녕",
    )
    assert (request.geo_country, request.geo_city, request.rid) == (
        "KR",
        "Seoul",
        "0f8e2c4a-1b3d-4e5f-8a9b-0c1d2e3f4a5b",
    )
    assert main._REFUSAL_REASONS[409] == "no_pending_action"


def test_text_postgres_rejects_is_removed_from_every_row_value() -> None:
    request = records.ChatRequest(
        principal="20231234", thread_id="t", question="hi\x00 there\ud800"
    )
    result = records.ChatResult(
        route="supervisor", outcome="ok", admitted=True, tools=["get_today_meal"], answer="a\x00b"
    )
    event = records.access_event(request, result, TS)

    row = records._conversation_row(request, result, event, TS)
    assert row[8] == "hi there?" and row[9] == "ab"
    for value in (*row, *records._event_row(event, "2023\x001234", TS)):
        assert "\x00" not in str(value)


def test_turns_finished_after_shutdown_are_counted_as_dropped(monkeypatch) -> None:
    monkeypatch.setattr(records, "_db_queue", None)
    monkeypatch.setattr(records, "_stopped", True)
    before = observability.RECORDS_DROPPED.labels("access", "stopped")._value.get()
    records.record_chat(records.ChatRequest(), records.ChatResult(route="none", outcome="ok"))
    assert observability.RECORDS_DROPPED.labels("access", "stopped")._value.get() == before + 1


def test_uvicorn_access_lines_do_not_carry_thread_ids() -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "",
        0,
        '%s - "%s %s HTTP/%s" %d',
        ("172.18.0.5:41000", "DELETE", "/agent/threads/thread-secret-1?x=1", "1.1", 204),
        None,
    )
    observability.ThreadIdMask().filter(record)
    assert "thread-secret-1" not in record.getMessage()
    assert "/agent/threads/{thread_id}?x=1" in record.getMessage()
