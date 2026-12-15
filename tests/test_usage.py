"""Usage ledger, limits, alerts and the login gate (ADR 0028).

No test calls a provider or Discord: usage comes from a recorded response fixture
and fake graph events, and the webhook is a fake httpx transport.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from anthropic.types import Usage
from langchain_anthropic.chat_models import _create_usage_metadata
from langchain_core.messages import AIMessage
from psycopg import OperationalError

from ssu_agent import config, main, usage
from tests.test_main_security import client, owner_pool  # noqa: F401 - fixtures

_FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "anthropic_usage_haiku55.json").read_text("utf-8")
)
_WEBHOOK = "https://discord.example/api/webhooks/1/SECRET-WEBHOOK-TOKEN"


def _message(recorded: dict) -> AIMessage:
    return AIMessage(
        content="안녕하세요",
        usage_metadata=recorded["usage_metadata"],
        response_metadata={"model_name": recorded["model_name"]},
    )


# ── Recorded usage shape ──────────────────────────────────────────────────────


def test_langchain_input_tokens_include_cache_tokens():
    """Pins the [unverified] design item against a real recorded response."""
    raw = _FIXTURE["nonstream"]["raw_usage"]
    meta = _FIXTURE["nonstream"]["usage_metadata"]
    assert meta["input_tokens"] == (
        raw["input_tokens"] + raw["cache_creation_input_tokens"] + raw["cache_read_input_tokens"]
    )
    # Cache writes move to the TTL details and the generic key is zeroed.
    assert meta["input_token_details"]["cache_creation"] == 0
    assert meta["input_token_details"]["ephemeral_5m_input_tokens"] == 3408
    # One of the two cache-write fields is filled; add_model_call takes the max anyway.
    details = meta["input_token_details"]
    assert not (details["cache_creation"] and details["ephemeral_5m_input_tokens"])
    # The installed adapter still converts raw usage the same way.
    assert dict(_create_usage_metadata(Usage(**raw))) == meta
    # Streaming reports the same prompt size once (no double counting).
    assert _FIXTURE["stream"]["usage_metadata"]["input_tokens"] == meta["input_tokens"]


def test_turn_usage_splits_and_prices_the_recorded_calls():
    turn = usage.TurnUsage()
    turn.add_model_call(_message(_FIXTURE["nonstream"]), "unused")
    turn.add_model_call(_message(_FIXTURE["stream"]), "unused")

    assert turn.llm_calls == 2
    assert turn.input_tokens == 8  # 4 uncached per call
    assert turn.cache_write_tokens == 3408
    assert turn.cache_read_tokens == 3408
    assert turn.output_tokens == 18
    # micro-USD: write call 4*0.10 + 3408*0.125 + 9*0.50; read call 4*0.10 + 3408*0.01 + 9*0.50
    assert turn.cost_microusd == pytest.approx(430.9 + 38.98)
    assert turn.models == {"claude-haiku-5-5": 2}


def test_message_without_usage_is_ignored():
    turn = usage.TurnUsage()
    turn.add_model_call(AIMessage(content="x"), "claude-haiku-5-5")
    turn.add_model_call(None, "claude-haiku-5-5")
    assert turn.llm_calls == 0


def test_each_model_is_priced_at_its_own_rate():
    def call(model: str) -> AIMessage:
        return AIMessage(
            content="",
            usage_metadata={"input_tokens": 1_000, "output_tokens": 100, "total_tokens": 1_100},
            response_metadata={"model_name": model},
        )

    turn = usage.TurnUsage()
    turn.add_model_call(call("claude-haiku-5-5"), "x")
    turn.add_model_call(call("claude-sonnet-5-5"), "x")
    assert turn.cost_microusd == pytest.approx((1_000 * 0.10 + 100 * 0.50) + (1_000 * 2 + 100 * 10))


@pytest.mark.parametrize(
    ("prompt", "expected_input"),
    [(100_000, 0.10), (100_001, 0.50)],
)
def test_haiku_55_long_prompt_tier(prompt: int, expected_input: float):
    assert usage.rate_for("claude-haiku-5-5", prompt).input == expected_input


def test_dated_snapshot_uses_the_alias_price():
    assert usage.rate_for("claude-haiku-4-5-20251001", 10).output == 5.00


def test_unknown_model_is_charged_the_highest_rate_and_logged_once(caplog):
    usage._warned_unknown_models.discard("mystery-model")
    with caplog.at_level("WARNING", logger="ssu_agent.usage"):
        first = usage.rate_for("mystery-model", 10)
        usage.rate_for("mystery-model", 10)
    assert first == usage.Rate(2.00, 10.00, 0.10, 2.50, 4.00)
    assert len([r for r in caplog.records if "mystery-model" in r.getMessage()]) == 1


# ── Identity ──────────────────────────────────────────────────────────────────


def test_user_ref_is_keyed_and_short(monkeypatch):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "")
    assert usage.user_ref("20261234") is None
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    ref = usage.user_ref("20261234")
    assert ref is not None and len(ref) == 16 and int(ref, 16) >= 0
    assert ref == usage.user_ref("20261234")
    assert ref not in hashlib.sha256(b"20261234").hexdigest()
    assert usage.user_ref(None) is None


def test_thread_owner_digest_is_keyed_when_the_key_is_set(monkeypatch):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "")
    legacy = main._hash_principal("20261234")
    assert legacy == hashlib.sha256(b"20261234").hexdigest()
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    keyed = main._hash_principal("20261234")
    assert keyed != legacy
    assert main._owner_matches(legacy, "principal", None, "20261234")
    assert main._owner_matches(keyed, "principal", None, "20261234")
    assert not main._owner_matches(keyed, "principal", None, "20261235")


# ── Limits and alert levels ───────────────────────────────────────────────────


def _row(cost_usd: float = 0.0, turns: int = 0, **extra: int) -> dict[str, int]:
    row = dict.fromkeys(usage._COUNTERS, 0)
    row.update(cost_microusd=round(cost_usd * 1_000_000), turns=turns, **extra)
    return row


def test_default_limits_are_the_owner_decisions():
    assert (config.USAGE_USER_DAILY_USD, config.USAGE_USER_DAILY_TURNS) == (0.50, 400)
    assert config.USAGE_GLOBAL_DAILY_USD == 10
    assert (config.USAGE_ALERT_USER_USD, config.USAGE_ALERT_USER_TURNS) == (0.15, 150)
    assert config.USAGE_ALERT_GLOBAL_USD == 3
    assert config.USAGE_RETENTION_DAYS == 90


@pytest.mark.parametrize(
    ("user", "glob", "expected"),
    [
        (_row(0.49, 399), _row(9.99), None),
        (_row(0.50), _row(1), usage.LimitHit("user", "cost")),
        (_row(0.01, 400), _row(1), usage.LimitHit("user", "turns")),
        (_row(0.01), _row(10.0), usage.LimitHit("global", "cost")),
        (None, _row(10.0), usage.LimitHit("global", "cost")),
        (None, None, None),
    ],
)
def test_limit_hit(user, glob, expected):
    assert usage._limit_hit(user, glob) == expected


@pytest.mark.parametrize(
    ("row", "level"),
    [(_row(0.14, 149), 0), (_row(0.15), 1), (_row(0, 150), 1), (_row(0.5), 2), (_row(0, 400), 2)],
)
def test_user_alert_levels(row, level):
    assert usage._user_level(row) == level


@pytest.mark.parametrize(("cost", "level"), [(2.99, 0), (3.0, 1), (10.0, 2)])
def test_global_alert_levels(cost, level):
    assert usage._global_level(_row(cost)) == level


def test_alert_text_carries_only_the_pseudonym(monkeypatch):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    ref = usage.user_ref("20261234")
    row = _row(0.16, 152, llm_calls=400, tool_calls=210, input_tokens=100, cache_read_tokens=900)
    text = usage.format_alert(ref, 1, usage.kst_today(), row, service_usd=1.234)
    assert "20261234" not in text
    assert f"u:{ref}" in text
    assert "$0.160 / 한도 $0.50" in text and "대화 152회 / 한도 400회" in text
    assert "캐시 읽기 비율 90%" in text and "서비스 전체 오늘 $1.23" in text
    assert f"python -m ssu_agent.usage show u:{ref}" in text


# ── Discord delivery ──────────────────────────────────────────────────────────


def _fake_discord(monkeypatch, responses: list):
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        item = responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    real_client = httpx.AsyncClient

    def client_factory(**kwargs):
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(usage.httpx, "AsyncClient", client_factory)
    monkeypatch.setattr(usage.asyncio, "sleep", _no_sleep)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", _WEBHOOK)
    return sent


async def _no_sleep(_seconds):
    return None


async def test_discord_retries_once_on_429_and_never_logs_the_url(monkeypatch, caplog):
    sent = _fake_discord(
        monkeypatch,
        [httpx.Response(429, json={"retry_after": 0.2}), httpx.Response(204)],
    )
    with caplog.at_level("INFO"):
        assert await usage.send_discord("hello") is True
    assert len(sent) == 2
    assert sent[0]["allowed_mentions"] == {"parse": []}
    assert "SECRET-WEBHOOK-TOKEN" not in caplog.text


async def test_discord_failure_does_not_raise_or_leak_the_url(monkeypatch, caplog):
    _fake_discord(monkeypatch, [httpx.ConnectError(f"cannot reach {_WEBHOOK}")])
    with caplog.at_level("INFO"):
        assert await usage.send_discord("hello") is False
    assert "SECRET-WEBHOOK-TOKEN" not in caplog.text
    assert "type=ConnectError" in caplog.text


async def test_discord_disabled_without_url(monkeypatch):
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "")
    assert await usage.send_discord("hello") is False


# ── Stream metering ───────────────────────────────────────────────────────────


def _model_end(model: str, prompt: int, output: int) -> dict:
    return {
        "event": "on_chat_model_end",
        "name": "ChatAnthropic",
        "data": {
            "output": AIMessage(
                content="",
                usage_metadata={
                    "input_tokens": prompt,
                    "output_tokens": output,
                    "total_tokens": prompt + output,
                    "input_token_details": {"cache_read": prompt - 10},
                },
                response_metadata={"model_name": model},
            )
        },
    }


class _Graph:
    def __init__(self, events: list, fail_after: int | None = None, hang_after: int | None = None):
        self.events = events
        self.fail_after = fail_after
        self.hang_after = hang_after

    async def astream_events(self, input_data, config, version):  # noqa: ARG002
        for index, event in enumerate(self.events):
            if index == self.fail_after:
                raise RuntimeError("upstream broke")
            if index == self.hang_after:
                await asyncio.sleep(30)
            yield event


_TURN_EVENTS = [
    _model_end("claude-haiku-5-5", 4_000, 50),  # supervisor attempt on the primary
    {"event": "on_tool_start", "name": "transfer_to_academic_agent", "data": {}},
    {"event": "on_tool_start", "name": "search_academic_policy_sources", "data": {}},
    _model_end("claude-sonnet-5-5", 3_000, 400),  # fallback served the sub-agent
]


async def _admit_everything(pool, ref, day=None):
    return None


@pytest.fixture
def recorded(monkeypatch):
    calls: list[tuple] = []
    monkeypatch.setattr(main, "_pool", object())
    monkeypatch.setattr(usage, "admit_turn", _admit_everything)
    monkeypatch.setattr(
        usage,
        "record_in_background",
        lambda pool, ref, turn, count_turn: calls.append((ref, turn, count_turn)),
    )
    yield calls
    # Every path must hand its admission slots back.
    assert main._running_turns == 0 and not main._running_callers


def _state() -> dict:
    return {
        "messages": [],
        "mcp_session_id": None,
        "library_connected": False,
        "active_agent": None,
    }


async def _drain(frames) -> list[dict]:
    return [json.loads(f.removeprefix("data: ").strip()) async for f in frames]


async def test_completed_turn_records_every_model_call_and_tool(monkeypatch, recorded):
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS))
    await _drain(main._metered(main._stream_graph(_state(), {}, None), "abc"))

    ((ref, turn, count_turn),) = recorded
    assert (ref, count_turn) == ("abc", False)  # the turn was counted at admission
    assert turn.llm_calls == 2 and turn.tool_calls == 1  # transfer_to_* is routing
    assert turn.models == {"claude-haiku-5-5": 1, "claude-sonnet-5-5": 1}
    expected = (10 * 0.10 + 3_990 * 0.01 + 50 * 0.50) + (10 * 2 + 2_990 * 0.10 + 400 * 10)
    assert turn.cost_microusd == pytest.approx(expected)


async def test_turn_failing_midway_is_still_recorded(monkeypatch, recorded):
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS, fail_after=2))
    events = await _drain(main._metered(main._stream_graph(_state(), {}, None), "abc"))

    assert events[-1]["type"] == "error"
    ((_, turn, _),) = recorded
    assert turn.llm_calls == 1


async def test_deadline_cancelled_turn_is_still_recorded(monkeypatch, recorded):
    monkeypatch.setattr(config, "AGENT_TURN_DEADLINE_SECONDS", 0.05)
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS, hang_after=1))
    events = await _drain(main._metered(main._stream_graph(_state(), {}, None), "abc"))

    assert events[-1]["type"] == "error"
    ((_, turn, _),) = recorded
    assert turn.llm_calls == 1


async def test_client_disconnect_is_still_recorded(monkeypatch, recorded):
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS))
    frames = main._metered(main._stream_graph(_state(), {}, None), "abc")
    await anext(frames)  # the first SSE frame reaches the client, then it hangs up
    await frames.aclose()

    ((_, turn, _),) = recorded
    assert turn.llm_calls == 1


# ── HTTP: limits, resume and the login gate ───────────────────────────────────


def _sse_events(response) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


def test_user_over_cap_gets_a_usage_limit_sse(client, monkeypatch):  # noqa: F811
    async def over_cap(pool, ref, day=None):
        return usage.LimitHit("user", "cost")

    monkeypatch.setattr(usage, "admit_turn", over_cap)
    response = client.post("/agent/stream", json={"message": "안녕", "principal": "20261234"})

    assert response.status_code == 200
    assert _sse_events(response) == [
        {
            "type": "error",
            "code": "USAGE_LIMIT",
            "scope": "user",
            "message": usage.USER_LIMIT_MESSAGE,
        },
        {"type": "done"},
    ]


def test_global_cap_message(client, monkeypatch):  # noqa: F811
    async def over_cap(pool, ref, day=None):
        return usage.LimitHit("global", "cost")

    monkeypatch.setattr(usage, "admit_turn", over_cap)
    response = client.post("/agent/stream", json={"message": "안녕"})
    assert _sse_events(response)[0]["message"] == usage.GLOBAL_LIMIT_MESSAGE


def test_resume_is_not_blocked_by_the_daily_cap(client, monkeypatch):  # noqa: F811
    async def over_cap(pool, ref, day=None):
        raise AssertionError("resume must not be limit-checked")

    monkeypatch.setattr(usage, "admit_turn", over_cap)
    response = client.post(
        "/agent/resume",
        json={"thread_id": "t-resume", "approved": False, "principal": "20261234"},
    )
    assert response.status_code == 200
    assert _sse_events(response) == [{"type": "done"}]


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("post", "/agent/stream", {"message": "안녕"}),
        ("post", "/agent/resume", {"thread_id": "t1", "approved": True}),
        ("delete", "/agent/threads/t1", {}),
    ],
)
def test_login_gate_refuses_requests_without_a_principal(
    client,  # noqa: F811
    monkeypatch,
    method,
    path,
    body,
):
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)
    response = client.request(method.upper(), path, json=body)
    assert response.status_code == 401
    assert response.json() == {"detail": "login_required"}


def test_login_gate_allows_a_principal_and_keeps_health_open(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)
    response = client.post("/agent/stream", json={"message": "안녕", "principal": "20261234"})
    assert response.status_code == 200
    assert client.get("/health").status_code == 200


def test_login_gate_off_keeps_anonymous_chat(client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", False)
    assert client.post("/agent/stream", json={"message": "안녕"}).status_code == 200


def test_gate_requires_the_hmac_key_at_startup(monkeypatch):
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "")
    with pytest.raises(RuntimeError, match="USAGE_HMAC_KEY is required"):
        main._validate_security_config()


def test_cli_whois_prints_the_ref_without_storing_the_id(monkeypatch, capsys):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    assert usage.main(["whois", "20261234"]) == 0
    assert capsys.readouterr().out.strip() == f"u:{usage.user_ref('20261234')}"


def test_cli_test_alert_uses_the_webhook(monkeypatch, capsys):
    sent: list[str] = []

    async def fake_send(text: str) -> bool:
        sent.append(text)
        return True

    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", _WEBHOOK)
    monkeypatch.setattr(usage, "send_discord", fake_send)
    assert usage.main(["test-alert"]) == 0
    assert len(sent) == 1 and "테스트" in sent[0]
    assert "SECRET-WEBHOOK-TOKEN" not in capsys.readouterr().out


# ── Admission bounds (review H1) ──────────────────────────────────────────────


class _BlockingGraph:
    def __init__(self, release: asyncio.Event, events: list | None = None):
        self.release = release
        self.events = events or [_model_end("claude-haiku-5-5", 1_000, 10)]
        self.closed = 0

    async def astream_events(self, input_data, config, version):  # noqa: ARG002
        try:
            await self.release.wait()
            for event in self.events:
                yield event
        finally:
            self.closed += 1


async def _turn(ref: str | None) -> list[dict]:
    return await _drain(main._metered(main._stream_graph(_state(), {}, None), ref))


async def test_one_running_turn_per_user_and_a_service_wide_bound(monkeypatch, recorded):
    monkeypatch.setattr(config, "AGENT_MAX_CONCURRENT_TURNS", 3)
    release = asyncio.Event()
    monkeypatch.setattr(main, "_graph", _BlockingGraph(release))
    refs = ["same", "same", "same", "u1", "u2", "u3", "u4"]
    tasks = [asyncio.create_task(_turn(ref)) for ref in refs]
    await asyncio.sleep(0.05)  # every turn has been admitted or refused by now
    release.set()
    results = await asyncio.gather(*tasks)

    codes = [r[0].get("code") if r[0]["type"] == "error" else "ran" for r in results]
    assert codes == [
        "ran",
        "TURN_IN_PROGRESS",
        "TURN_IN_PROGRESS",
        "ran",
        "ran",
        "SERVICE_BUSY",
        "SERVICE_BUSY",
    ]
    assert all(r[-1] == {"type": "done"} for r in results)
    assert len(recorded) == 3  # refused turns are neither counted nor recorded
    # The slots are free again: the same user can send the next question.
    assert (await _turn("same"))[-1] == {"type": "done"}


async def test_turn_over_its_cost_ceiling_is_stopped(monkeypatch, recorded):
    monkeypatch.setattr(config, "AGENT_TURN_MAX_USD", 0.15)
    release = asyncio.Event()
    release.set()
    expensive = _model_end("claude-sonnet-5-5", 20_000, 4_096)
    # Uncached, about $0.081 per call: the second call crosses $0.15.
    expensive["data"]["output"].usage_metadata["input_token_details"] = {}
    graph = _BlockingGraph(release, [expensive, expensive, expensive])
    monkeypatch.setattr(main, "_graph", graph)

    events = await _turn("abc")

    assert events[-1]["code"] == "TURN_BUDGET"
    assert graph.closed == 1  # the graph run was cancelled, not left suspended
    ((_, turn, _),) = recorded
    assert turn.llm_calls == 2


async def test_admission_storage_failure_fails_closed(monkeypatch, recorded):
    failures: list[str] = []

    async def broken(pool, ref, day=None):
        raise TimeoutError

    async def count_failure(what: str) -> None:
        failures.append(what)

    monkeypatch.setattr(usage, "admit_turn", broken)
    monkeypatch.setattr(usage.storage_failures, "failed", count_failure)
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS))

    events = await _turn("abc")

    assert events[0]["code"] == "SERVICE_BUSY"
    assert failures == ["usage admission"]
    assert recorded == []


def test_resume_without_a_pending_approval_is_refused(client, monkeypatch):  # noqa: F811
    class Finished:
        async def aget_state(self, config):
            return SimpleNamespace(tasks=(SimpleNamespace(interrupts=()),))

    monkeypatch.setattr(main, "_graph", Finished())
    response = client.post("/agent/resume", json={"thread_id": "t-done", "approved": True})
    assert response.status_code == 409
    assert response.json() == {"detail": "no_pending_action"}


async def test_a_failed_turn_leaves_no_pending_approval_to_resume(monkeypatch):
    """Review M1 probe: a turn that died in a sub-agent keeps `next` but no interrupt."""
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import HumanMessage
    from langgraph.checkpoint.memory import MemorySaver

    from ssu_agent.agents import academic, library, lms
    from ssu_agent.supervisor import graph as supervisor_graph

    class Failing(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            raise RuntimeError("boom")

    class Router(FakeMessagesListChatModel):
        def bind_tools(self, tools, **kwargs):
            return self

    route = AIMessage(
        content="",
        tool_calls=[{"id": "c1", "name": "transfer_to_academic_agent", "args": {"query": "q"}}],
    )
    monkeypatch.setattr(
        supervisor_graph, "get_llm_sequence", lambda: [Router(responses=[route, AIMessage("")])]
    )
    for module in (academic, library, lms):
        monkeypatch.setattr(module, "get_llm_sequence", lambda: [Failing(responses=[])])
    graph = await supervisor_graph.build_supervisor_graph(all_tools=[], checkpointer=MemorySaver())
    monkeypatch.setattr(main, "_graph", graph)
    cfg = {"configurable": {"thread_id": "m1-probe"}}
    state = {**_state(), "messages": [HumanMessage("졸업 학점 기준 알려줘")]}

    events = await _drain(main._stream_graph(state, cfg, None))

    assert events[-1]["type"] == "error"
    assert (await graph.aget_state(cfg)).next  # resumable nodes remain ...
    assert not await main._has_pending_interrupt(cfg)  # ... but nothing to approve


# ── Startup validation (review M3, L1, L4) ───────────────────────────────────


def _valid_startup(monkeypatch):
    monkeypatch.setattr(config, "AGENT_API_KEY", "proxy-key")
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 64)
    monkeypatch.setattr(config, "AGENT_REQUIRE_PRINCIPAL", True)


def test_gate_requires_the_proxy_key(monkeypatch):
    _valid_startup(monkeypatch)
    main._validate_security_config()
    monkeypatch.setattr(config, "AGENT_API_KEY", "")
    with pytest.raises(RuntimeError, match="AGENT_API_KEY is required"):
        main._validate_security_config()


def test_short_hmac_key_is_rejected(monkeypatch):
    _valid_startup(monkeypatch)
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "abc")
    with pytest.raises(RuntimeError, match="at least 32"):
        main._validate_security_config()


@pytest.mark.parametrize(
    ("name", "value", "error"),
    [
        ("USAGE_USER_DAILY_USD", 0.0, "must be positive"),
        ("USAGE_GLOBAL_DAILY_USD", -1.0, "must be positive"),
        ("AGENT_MAX_CONCURRENT_TURNS", 0, "must be positive"),
        ("USAGE_ALERT_USER_USD", 0.5, "must be below USAGE_USER_DAILY_USD"),
        ("USAGE_ALERT_USER_TURNS", 400, "must be below USAGE_USER_DAILY_TURNS"),
        ("USAGE_ALERT_GLOBAL_USD", 12.0, "must be below USAGE_GLOBAL_DAILY_USD"),
    ],
)
def test_limit_settings_are_validated(monkeypatch, name, value, error):
    _valid_startup(monkeypatch)
    monkeypatch.setattr(config, name, value)
    with pytest.raises(RuntimeError, match=error):
        main._validate_security_config()


def test_cache_write_reported_in_both_fields_is_counted_once():
    message = AIMessage(
        content="",
        usage_metadata={
            "input_tokens": 1_004,
            "output_tokens": 0,
            "total_tokens": 1_004,
            "input_token_details": {"cache_creation": 1_000, "ephemeral_5m_input_tokens": 1_000},
        },
        response_metadata={"model_name": "claude-haiku-5-5"},
    )
    turn = usage.TurnUsage()
    turn.add_model_call(message, "x")
    assert (turn.cache_write_tokens, turn.input_tokens) == (1_000, 4)


async def test_callers_without_a_user_ref_get_one_slot_each(monkeypatch, recorded):
    """Review R2-M2: one anonymous client could take every service slot."""
    release = asyncio.Event()
    monkeypatch.setattr(main, "_graph", _BlockingGraph(release))

    async def turn(caller: str) -> list[dict]:
        frames = main._metered(main._stream_graph(_state(), {}, None), None, caller=caller)
        return await _drain(frames)

    tasks = [asyncio.create_task(turn(c)) for c in ("socket:a", "socket:a", "socket:a", "proxy:b")]
    await asyncio.sleep(0.05)
    release.set()
    results = await asyncio.gather(*tasks)

    codes = [r[0].get("code") if r[0]["type"] == "error" else "ran" for r in results]
    assert codes == ["ran", "TURN_IN_PROGRESS", "TURN_IN_PROGRESS", "ran"]


def test_service_bound_is_sized_from_the_accepted_overshoot():
    # 18 concurrent turns x ~$0.27 worst-case turn ~= $4.9, within the ~$5 the owner accepts.
    assert config.AGENT_MAX_CONCURRENT_TURNS == 18
    worst_turn = config.AGENT_TURN_MAX_USD + (30_000 * 2.50 + 4_096 * 10.00) / 1_000_000
    assert config.AGENT_MAX_CONCURRENT_TURNS * worst_turn <= 5.0


@pytest.mark.parametrize("disconnect", [False, True])
def test_storage_failure_before_turn_returns_busy(client, monkeypatch, disconnect):  # noqa: F811
    async def stuck(*args, **kwargs):
        if disconnect:
            raise OperationalError("private database details")
        await asyncio.sleep(10)

    monkeypatch.setattr(config, "AGENT_STORAGE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(main, "claim_or_verify_thread_owner", stuck)
    for path, body in (
        ("/agent/stream", {"message": "안녕"}),
        ("/agent/resume", {"thread_id": "t1", "approved": True}),
    ):
        response = client.post(path, json=body)
        assert response.status_code == 200
        assert _sse_events(response) == [
            {"type": "error", **main._BUSY_SERVICE},
            {"type": "done"},
        ]


async def test_turn_cost_stays_on_admission_day_across_midnight(monkeypatch, recorded):
    from datetime import timedelta

    start = usage.kst_today()
    days = []

    async def admit(pool, ref, day=None):
        days.append(day)
        monkeypatch.setattr(usage, "kst_today", lambda: start + timedelta(days=1))

    async def save(pool, ref, turn, count_turn, day):
        days.append(day)
        return {}

    monkeypatch.setattr(usage, "admit_turn", admit)
    monkeypatch.setattr(usage, "record_turn", save)
    monkeypatch.setattr(main, "_graph", _Graph(_TURN_EVENTS))
    await _turn("midnight")
    _, turn, _ = recorded[0]
    await usage.record_and_alert(main._pool, "midnight", turn, False)
    assert days == [start, start]


async def test_flash_crowd_releases_capacity_after_refusing_excess(monkeypatch, recorded):
    release = asyncio.Event()
    monkeypatch.setattr(main, "_graph", _BlockingGraph(release))
    monkeypatch.setattr(config, "AGENT_MAX_CONCURRENT_TURNS", 18)
    tasks = [asyncio.create_task(_turn(f"visitor-{i}")) for i in range(100)]
    try:
        async with asyncio.timeout(3):
            while sum(t.done() for t in tasks) < 82:
                await asyncio.sleep(0.01)
        assert main._running_turns == 18
    finally:
        release.set()
        results = await asyncio.gather(*tasks)
    assert sum(r[0].get("code") == "SERVICE_BUSY" for r in results) == 82
    assert len(recorded) == 18
    await _turn("after-burst")
    assert len(recorded) == 19
