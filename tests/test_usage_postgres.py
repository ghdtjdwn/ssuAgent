"""PostgreSQL behaviour of the usage ledger and thread-owner rekeying (ADR 0028).

Runs only with ``SSUAGENT_TEST_DATABASE_URL`` pointing at a disposable database,
like tests/test_postgres_conversation_lifecycle.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import uuid
from datetime import date, timedelta

import pytest
from fastapi import HTTPException
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from ssu_agent import config, main, usage
from tests.test_postgres_conversation_lifecycle import TEST_DATABASE_URL, requires_postgres

pytestmark = [requires_postgres, pytest.mark.asyncio]


@pytest.fixture
async def pool():
    async with AsyncConnectionPool(
        conninfo=TEST_DATABASE_URL,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0},
    ) as opened:
        await AsyncPostgresSaver(opened).setup()
        await main._setup_thread_owners(opened)
        yield opened


@pytest.fixture
def day(monkeypatch) -> date:
    # A private past day per test keeps the shared __global__ row isolated.
    chosen = date(2001, 1, 1) + timedelta(days=random.randrange(0, 20_000))
    monkeypatch.setattr(usage, "kst_today", lambda: chosen)
    return chosen


def _turn(cost_microusd: float = 1_000, calls: int = 2) -> usage.TurnUsage:
    return usage.TurnUsage(
        llm_calls=calls,
        input_tokens=10,
        output_tokens=20,
        cache_read_tokens=300,
        cache_write_tokens=40,
        tool_calls=1,
        cost_microusd=cost_microusd,
    )


async def test_record_turn_accumulates_user_and_service_rows(pool, day):
    ref = uuid.uuid4().hex[:16]
    await usage.record_turn(pool, ref, _turn(1_000.4), True, day)
    totals = await usage.record_turn(pool, ref, _turn(2_000.2), False, day)

    assert totals[ref]["turns"] == 1  # the resume half of a HITL turn adds no turn
    assert totals[ref]["llm_calls"] == 4
    assert totals[ref]["cost_microusd"] == 3_000
    assert totals[usage.GLOBAL_REF]["cost_microusd"] == 3_000
    anonymous = await usage.record_turn(pool, None, _turn(500), True, day)
    assert set(anonymous) == {usage.GLOBAL_REF}
    assert anonymous[usage.GLOBAL_REF]["turns"] == 2


async def test_admission_judges_cost_on_counted_rows(pool, day, monkeypatch):
    monkeypatch.setattr(config, "USAGE_USER_DAILY_USD", 0.002)
    ref = uuid.uuid4().hex[:16]
    assert await usage.admit_turn(pool, ref, day) is None
    await usage.record_turn(pool, ref, _turn(2_000), False, day)
    assert await usage.admit_turn(pool, ref, day) == usage.LimitHit("user", "cost")
    assert await usage.admit_turn(pool, uuid.uuid4().hex[:16], day) is None
    rows = await usage._today_rows(pool, day, [ref])
    assert rows[ref]["turns"] == 1  # the refused turn was rolled back


async def test_turn_cap_is_exact_under_concurrent_admission(pool, day, monkeypatch):
    monkeypatch.setattr(config, "USAGE_USER_DAILY_TURNS", 3)
    ref = uuid.uuid4().hex[:16]
    results = await asyncio.gather(*(usage.admit_turn(pool, ref, day) for _ in range(10)))
    assert results.count(None) == 3
    assert set(results) - {None} == {usage.LimitHit("user", "turns")}
    rows = await usage._today_rows(pool, day, [ref, usage.GLOBAL_REF])
    assert rows[ref]["turns"] == 3
    assert rows[usage.GLOBAL_REF]["turns"] == 3


async def test_alert_claim_is_atomic_across_concurrent_turns(pool, day):
    ref = uuid.uuid4().hex[:16]
    await usage.record_turn(pool, ref, _turn(), True, day)

    first = await asyncio.gather(*(usage.claim_alert(pool, day, ref, 1) for _ in range(8)))
    assert [p for p in first if p is not None] == [0]
    assert await usage.claim_alert(pool, day, ref, 1) is None
    assert await usage.claim_alert(pool, day, ref, 2) == 1
    assert await usage.claim_alert(pool, day, ref, 1) is None


def _flaky_send(monkeypatch, outcomes: list[bool]) -> list[tuple[bool, str]]:
    sent: list[tuple[bool, str]] = []
    results = iter(outcomes)

    async def send(text: str) -> bool:
        ok = next(results)
        sent.append((ok, text.splitlines()[0]))
        return ok

    monkeypatch.setattr(usage, "send_discord", send)
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/x")
    usage._failed_alerts.clear()
    return sent


async def test_undelivered_alert_is_retried_by_the_retry_loop(pool, day, monkeypatch):
    sent = _flaky_send(monkeypatch, [False, True, True])
    monkeypatch.setattr(config, "USAGE_ALERT_GLOBAL_USD", 5.0)
    ref = uuid.uuid4().hex[:16]
    for cost in (160_000, 10_000, 10_000):  # crosses $0.15 on the first turn
        await usage.record_and_alert(pool, ref, _turn(cost), False)
    # Later turns inside the retry interval leave the outage to the retry loop.
    assert [ok for ok, _ in sent] == [False]

    await usage.retry_pending_alerts(pool)
    await usage.retry_pending_alerts(pool)

    assert [ok for ok, _ in sent] == [False, True]
    assert all("1단계" in line for _, line in sent)


async def test_capped_users_level_2_alert_is_retried_without_a_turn(pool, day, monkeypatch):
    """Review R2-M1: once capped, every turn of the ref is refused at admission."""
    sent = _flaky_send(monkeypatch, [True, False, True, True])
    monkeypatch.setattr(config, "USAGE_ALERT_GLOBAL_USD", 5.0)
    ref = uuid.uuid4().hex[:16]
    await usage.record_and_alert(pool, ref, _turn(200_000), False)  # level 1, delivered
    await usage.record_and_alert(pool, ref, _turn(350_000), False)  # level 2, send fails
    for _ in range(3):
        assert await usage.admit_turn(pool, ref, day) == usage.LimitHit("user", "cost")

    await usage.retry_pending_alerts(pool)
    await usage.retry_pending_alerts(pool)

    assert [(ok, "2단계" in line) for ok, line in sent] == [
        (True, False),
        (False, True),
        (True, True),
    ]


async def test_service_stop_alert_is_retried_without_a_turn(pool, day, monkeypatch):
    sent = _flaky_send(monkeypatch, [False, True, True])
    monkeypatch.setattr(config, "USAGE_GLOBAL_DAILY_USD", 0.10)
    monkeypatch.setattr(config, "USAGE_ALERT_GLOBAL_USD", 0.05)
    monkeypatch.setattr(config, "USAGE_ALERT_USER_USD", 1.0)
    monkeypatch.setattr(config, "USAGE_USER_DAILY_USD", 2.0)
    await usage.record_and_alert(pool, uuid.uuid4().hex[:16], _turn(120_000), False)
    assert await usage.admit_turn(pool, uuid.uuid4().hex[:16], day) == usage.LimitHit(
        "global", "cost"
    )

    await usage.retry_pending_alerts(pool)

    assert [(ok, "오늘 AI 채팅 중지" in line) for ok, line in sent] == [(False, True), (True, True)]


async def test_no_webhook_claims_nothing(pool, day, monkeypatch, caplog):
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "")
    ref = uuid.uuid4().hex[:16]
    with caplog.at_level("ERROR"):
        await usage.record_and_alert(pool, ref, _turn(600_000), False)
        await usage.retry_pending_alerts(pool)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT alert_level FROM agent_usage_daily WHERE usage_day = %s AND user_ref = %s",
                (day, ref),
            )
            assert (await cur.fetchone())[0] == 0  # sent once a webhook is configured
    assert "usage alert" not in caplog.text


async def test_heavy_use_alert_is_sent_once_per_level(pool, day, monkeypatch):
    monkeypatch.setattr(config, "DISCORD_WEBHOOK_URL", "https://discord.example/api/webhooks/1/x")
    sent: list[str] = []

    async def fake_send(text: str) -> bool:
        sent.append(text)
        return True

    monkeypatch.setattr(usage, "send_discord", fake_send)
    monkeypatch.setattr(config, "USAGE_ALERT_USER_USD", 0.002)
    monkeypatch.setattr(config, "USAGE_USER_DAILY_USD", 0.004)
    monkeypatch.setattr(config, "USAGE_ALERT_GLOBAL_USD", 100.0)
    ref = uuid.uuid4().hex[:16]

    await usage.record_and_alert(pool, ref, _turn(1_000), True)  # below the alert
    await usage.record_and_alert(pool, ref, _turn(1_500), True)  # crosses level 1
    await usage.record_and_alert(pool, ref, _turn(100), True)  # still level 1
    await asyncio.gather(*(usage.record_and_alert(pool, ref, _turn(800), True) for _ in range(3)))

    assert [("1단계" in t, "2단계" in t) for t in sent] == [(True, False), (False, True)]
    assert all(f"u:{ref}" in t for t in sent)


async def test_retention_deletes_only_old_rows(pool, day, monkeypatch):
    monkeypatch.setattr(config, "USAGE_RETENTION_DAYS", 90)
    ref = uuid.uuid4().hex[:16]
    await usage.record_turn(pool, ref, _turn(), True, day - timedelta(days=91))
    await usage.record_turn(pool, ref, _turn(), True, day - timedelta(days=89))

    await usage.cleanup(pool)

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT usage_day FROM agent_usage_daily WHERE user_ref = %s", (ref,))
            assert [row[0] for row in await cur.fetchall()] == [day - timedelta(days=89)]


async def test_legacy_thread_owner_digest_is_rekeyed_on_access(pool, monkeypatch):
    monkeypatch.setattr(main, "_pool", pool)
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    thread_id = f"rekey-{uuid.uuid4().hex}"
    legacy = hashlib.sha256(b"20261234").hexdigest()
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "INSERT INTO thread_owners (thread_id, owner, owner_kind) "
                "VALUES (%s, %s, 'principal')",
                (thread_id, legacy),
            )

    with pytest.raises(HTTPException) as denied:
        await main.claim_or_verify_thread_owner(thread_id, None, "20261235")
    assert denied.value.status_code == 403

    await main.claim_or_verify_thread_owner(thread_id, None, "20261234")
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT owner FROM thread_owners WHERE thread_id = %s", (thread_id,))
            (owner,) = await cur.fetchone()
    assert owner == main._hash_principal("20261234") != legacy
    await main.claim_or_verify_thread_owner(thread_id, None, "20261234")


async def test_cli_show_and_top_print_refs_only(pool, day, monkeypatch, capsys):
    import argparse

    monkeypatch.setattr(config, "DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    ref = usage.user_ref("20261234")
    await usage.record_turn(pool, ref, _turn(12_345), True, day)

    await usage._cli(argparse.Namespace(command="show", ref=f"u:{ref}", days=1))
    await usage._cli(argparse.Namespace(command="top", day=day.isoformat(), limit=5))

    out = capsys.readouterr().out
    assert f"u:{ref}" in out and usage.GLOBAL_REF in out and "0.0123" in out
    assert "20261234" not in out


async def test_parallel_turns_of_one_user_cannot_pass_the_cap(pool, monkeypatch):
    """Review H1 probe: 30 parallel turns from a user at $0.49 of a $0.50 cap."""
    import httpx
    from langchain_core.messages import AIMessage

    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "x" * 64)
    monkeypatch.setattr(config, "AGENT_API_KEY", "")
    monkeypatch.setattr(main.limiter, "enabled", False)  # the bound must not rely on it
    monkeypatch.setattr(main, "_pool", pool)
    today = date(1999, 1, 1) + timedelta(days=random.randrange(0, 300))
    monkeypatch.setattr(usage, "kst_today", lambda: today)
    principal = f"2023{random.randrange(10_000):04d}"
    ref = usage.user_ref(principal)

    class SlowGraph:
        async def astream_events(self, input_data, config=None, version=None):
            await asyncio.sleep(0.5)
            message = AIMessage(
                content="ok",
                usage_metadata={"input_tokens": 20_000, "output_tokens": 4096, "total_tokens": 0},
                response_metadata={"model_name": "claude-sonnet-5-5"},
            )
            yield {"event": "on_chat_model_end", "name": "m", "data": {"output": message}}

    monkeypatch.setattr(main, "_graph", SlowGraph())
    preload = usage.TurnUsage(cost_microusd=490_000)
    await usage.record_turn(pool, ref, preload, True, today)

    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t", timeout=60) as client:

        async def one(index: int) -> str:
            response = await client.post(
                "/agent/stream",
                json={
                    "message": "hi",
                    "thread_id": f"h1-{uuid.uuid4().hex}",
                    "principal": principal,
                },
            )
            first = json.loads(response.text.split("\n")[0].removeprefix("data: "))
            return first.get("code", "ran") if first["type"] == "error" else "ran"

        outcomes = await asyncio.gather(*(one(i) for i in range(30)))
    await usage.drain(timeout=5)

    assert outcomes.count("ran") == 1
    assert outcomes.count("TURN_IN_PROGRESS") == 29
    row = (await usage._today_rows(pool, today, [ref]))[ref]
    assert row["turns"] == 2
    # Past the cap by at most the one admitted turn (here $0.081).
    assert row["cost_microusd"] == 490_000 + round(20_000 * 2 + 4096 * 10)


async def test_today_summary_feeds_the_ledger_gauges(pool, day, monkeypatch):
    monkeypatch.setattr(config, "USAGE_USER_DAILY_USD", 0.002)
    capped, light = uuid.uuid4().hex[:16], uuid.uuid4().hex[:16]
    await usage.record_turn(pool, capped, _turn(2_500), True, day)
    await usage.record_turn(pool, light, _turn(100), True, day)
    await usage.record_turn(pool, None, _turn(400), True, day)  # anonymous: service row only

    cost, turns, users, at_cap = await usage.today_summary(pool)

    assert (round(cost, 6), turns, users, at_cap) == (0.003, 3, 2, 1)
