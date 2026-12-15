"""Per-user LLM usage ledger, daily limits and heavy-use alerts (ADR 0028).

The chat runs on the owner's Anthropic key, so every turn is metered here, where
the model usage is visible. A user is known only by a keyed pseudonym
(``user_ref``); raw student ids, names, message text and tool arguments never
reach the table, the logs or Discord.

Operators run ``python -m ssu_agent.usage`` inside the ssu-agent container:

    show <ref> [--days N]   daily rows of one user (ref from an alert)
    whois [studentId]       the ref of a suspected student id (prompted if omitted)
    top [--day YYYY-MM-DD]  today's heaviest users, refs only
    test-alert              send a test message to the alert webhook

Personal data requests (ADR 0030; the student id is prompted when omitted):

    person [studentId] [--days N] [--show-text]
                            access events and stored conversations of a person;
                            question and answer text only with --show-text
    forget [studentId] [--apply]
                            count (dry run) or delete everything kept about a person
    purge-academic-checkpoints [--apply]
                            one-time: drop checkpoints of threads that ran the
                            academic or LMS agent before answers were redacted
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import hashlib
import hmac
import logging
import sys
import time
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx

from ssu_agent import config, observability

logger = logging.getLogger(__name__)
# httpx logs every request URL at INFO, and the alert webhook URL is a secret.
logging.getLogger("httpx").setLevel(logging.WARNING)

KST = timezone(timedelta(hours=9))  # Korea has no DST; no tz database needed
GLOBAL_REF = "__global__"
LIMIT_CODE = "USAGE_LIMIT"
USER_LIMIT_MESSAGE = (
    "오늘 사용할 수 있는 AI 대화량을 모두 사용했어요. 내일 0시(한국 시간)에 다시 이용할 수 "
    "있어요. 학식·공지·도서관 좌석 같은 화면 기능은 계속 쓸 수 있어요."
)
GLOBAL_LIMIT_MESSAGE = (
    "오늘 AI 대화 서비스 사용량이 많아 잠시 멈췄어요. 내일 0시(한국 시간)에 다시 열려요."
)


# ── Pricing ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Rate:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write_5m: float
    cache_write_1h: float


# Claude API list prices from https://platform.claude.com/docs/en/about-claude/pricing
# (checked 2026-12-02; matches the claude-api skill table cached 2026-11-03).
# Each entry is (prompt-token ceiling or None, rate); Haiku 5.5 bills a prompt over
# 100,000 tokens, cache reads and writes included, at the higher row.
PRICES: dict[str, tuple[tuple[int | None, Rate], ...]] = {
    "claude-haiku-5-5": (
        (100_000, Rate(0.10, 0.50, 0.01, 0.125, 0.20)),
        (None, Rate(0.50, 2.50, 0.05, 0.625, 1.00)),
    ),
    "claude-sonnet-5-5": ((None, Rate(2.00, 10.00, 0.10, 2.50, 4.00)),),
    "claude-haiku-4-5": ((None, Rate(1.00, 5.00, 0.10, 1.25, 2.00)),),
}
# An unknown model is never free: each component at the highest known rate.
_MOST_EXPENSIVE = Rate(
    *(
        max(getattr(rate, item.name) for tiers in PRICES.values() for _, rate in tiers)
        for item in fields(Rate)
    )
)
_warned_unknown_models: set[str] = set()


def rate_for(model: str, prompt_tokens: int) -> Rate:
    # Responses may name a dated snapshot of a known alias.
    known = next((name for name in PRICES if model.startswith(name)), None)
    if known is None:
        if model not in _warned_unknown_models:
            _warned_unknown_models.add(model)
            logger.warning("usage: no price for model=%s; charging the highest known rate", model)
        return _MOST_EXPENSIVE
    return next(
        rate for ceiling, rate in PRICES[known] if ceiling is None or prompt_tokens <= ceiling
    )


@dataclass
class TurnUsage:
    """Tokens and cost of one HTTP turn, summed over every model call in it."""

    llm_calls: int = 0
    input_tokens: int = 0  # uncached input
    output_tokens: int = 0  # includes thinking
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    tool_calls: int = 0
    cost_microusd: float = 0.0
    models: dict[str, int] = field(default_factory=dict)
    # Charge the same KST day even if streaming ends after midnight.
    usage_day: date = field(default_factory=lambda: kst_today())

    def add_model_call(self, message: Any, default_model: str) -> None:
        """Add one finished model call (an on_chat_model_end output message).

        langchain-anthropic reports ``input_tokens`` as the whole prompt, cache
        reads and writes included (recorded in tests/fixtures). It moves cache
        writes into the ``ephemeral_5m/1h`` details and zeroes ``cache_creation``
        when those are present, so the three are summed without double counting.
        """
        meta = getattr(message, "usage_metadata", None)
        if not meta:
            return
        details = meta.get("input_token_details") or {}
        prompt = int(meta.get("input_tokens") or 0)
        read = int(details.get("cache_read") or 0)
        # langchain-anthropic fills one of these and zeroes the other; max() keeps a
        # future version that fills both from charging the same tokens twice.
        write_5m = max(
            int(details.get("cache_creation") or 0),
            int(details.get("ephemeral_5m_input_tokens") or 0),
        )
        write_1h = int(details.get("ephemeral_1h_input_tokens") or 0)
        uncached = max(prompt - read - write_5m - write_1h, 0)
        output = int(meta.get("output_tokens") or 0)
        metadata = getattr(message, "response_metadata", None) or {}
        model = str(metadata.get("model_name") or default_model)
        rate = rate_for(model, prompt)
        # USD per million tokens times tokens is micro-USD.
        self.cost_microusd += (
            uncached * rate.input
            + read * rate.cache_read
            + write_5m * rate.cache_write_5m
            + write_1h * rate.cache_write_1h
            + output * rate.output
        )
        self.llm_calls += 1
        self.input_tokens += uncached
        self.output_tokens += output
        self.cache_read_tokens += read
        self.cache_write_tokens += write_5m + write_1h
        self.models[model] = self.models.get(model, 0) + 1


# ── Identity ──────────────────────────────────────────────────────────────────


def keyed_digest(purpose: str, principal: str) -> str:
    return hmac.new(
        config.USAGE_HMAC_KEY.encode("utf-8"),
        f"{purpose}:{principal}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def user_ref(principal: str | None) -> str | None:
    """16-hex keyed pseudonym of a principal, or None without a principal or key."""
    if not principal or not config.USAGE_HMAC_KEY:
        return None
    return keyed_digest("usage-ref:v1", principal)[:16]


def display_ref(ref: str) -> str:
    return f"u:{ref}"


def kst_today() -> date:
    return datetime.now(KST).date()


# ── Storage ───────────────────────────────────────────────────────────────────

_COUNTERS = (
    "turns",
    "llm_calls",
    "input_tokens",
    "output_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "tool_calls",
    "cost_microusd",
)

TABLE_DDL = """
CREATE TABLE IF NOT EXISTS agent_usage_daily (
    usage_day          date        NOT NULL,
    user_ref           varchar(32) NOT NULL,
    turns              integer     NOT NULL DEFAULT 0,
    llm_calls          integer     NOT NULL DEFAULT 0,
    input_tokens       bigint      NOT NULL DEFAULT 0,
    output_tokens      bigint      NOT NULL DEFAULT 0,
    cache_read_tokens  bigint      NOT NULL DEFAULT 0,
    cache_write_tokens bigint      NOT NULL DEFAULT 0,
    tool_calls         integer     NOT NULL DEFAULT 0,
    cost_microusd      bigint      NOT NULL DEFAULT 0,
    alert_level        smallint    NOT NULL DEFAULT 0,
    updated_at         timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (usage_day, user_ref)
)
"""

_UPSERT_SQL = f"""
INSERT INTO agent_usage_daily (usage_day, user_ref, {", ".join(_COUNTERS)})
VALUES (%s, %s, {", ".join(["%s"] * len(_COUNTERS))})
ON CONFLICT (usage_day, user_ref) DO UPDATE SET
    {", ".join(f"{c} = agent_usage_daily.{c} + EXCLUDED.{c}" for c in _COUNTERS)},
    updated_at = now()
RETURNING {", ".join(_COUNTERS)}
"""


async def cleanup(pool) -> int:
    """Delete rows older than the retention window (USAGE_RETENTION_DAYS)."""
    if config.USAGE_RETENTION_DAYS <= 0:
        return 0
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "DELETE FROM agent_usage_daily WHERE usage_day < %s",
                (kst_today() - timedelta(days=config.USAGE_RETENTION_DAYS),),
            )
            return cur.rowcount or 0


async def _today_rows(pool, day: date, refs: list[str]) -> dict[str, dict[str, int]]:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT user_ref, {', '.join(_COUNTERS)} FROM agent_usage_daily "
                "WHERE usage_day = %s AND user_ref = ANY(%s)",
                (day, refs),
            )
            rows = await cur.fetchall()
    return {row[0]: dict(zip(_COUNTERS, row[1:], strict=True)) for row in rows}


@dataclass(frozen=True)
class LimitHit:
    scope: str  # "user" or "global"
    kind: str  # "cost" or "turns"

    @property
    def message(self) -> str:
        return USER_LIMIT_MESSAGE if self.scope == "user" else GLOBAL_LIMIT_MESSAGE


def _usd(microusd: float) -> float:
    return microusd / 1_000_000


def _limit_hit(user: dict[str, int] | None, glob: dict[str, int] | None) -> LimitHit | None:
    if glob and _usd(glob["cost_microusd"]) >= config.USAGE_GLOBAL_DAILY_USD:
        return LimitHit("global", "cost")
    if user:
        if _usd(user["cost_microusd"]) >= config.USAGE_USER_DAILY_USD:
            return LimitHit("user", "cost")
        if user["turns"] >= config.USAGE_USER_DAILY_TURNS:
            return LimitHit("user", "turns")
    return None


class _Rejected(Exception):
    def __init__(self, hit: LimitHit) -> None:
        self.hit = hit


_ADMIT_SQL = """
INSERT INTO agent_usage_daily (usage_day, user_ref, turns) VALUES (%s, %s, 1)
ON CONFLICT (usage_day, user_ref) DO UPDATE SET
    turns = agent_usage_daily.turns + 1, updated_at = now()
RETURNING turns, cost_microusd
"""


async def admit_turn(pool, ref: str | None, day: date | None = None) -> LimitHit | None:
    """Count a new turn atomically and judge the limits on the counted values.

    The service row is locked before the user row, in the same order record_turn
    uses, so concurrent admissions serialize without deadlocking. A rejected turn
    rolls its increment back. An admitted turn stays counted even if it later
    fails, so the turn cap counts attempts, and its cost is added when it ends.
    """
    day = day or kst_today()
    try:
        async with pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    rows: dict[str, dict[str, int]] = {}
                    for row_ref in [GLOBAL_REF] + ([ref] if ref else []):
                        await cur.execute(_ADMIT_SQL, (day, row_ref))
                        turns, cost = await cur.fetchone()
                        rows[row_ref] = {"turns": turns, "cost_microusd": cost}
                    user = rows.get(ref) if ref else None
                    if user is not None:
                        # Judged after counting this turn, so "> cap" admits exactly cap turns.
                        user = {**user, "turns": user["turns"] - 1}
                    hit = _limit_hit(user, rows[GLOBAL_REF])
                    if hit is not None:
                        raise _Rejected(hit)
    except _Rejected as rejected:
        return rejected.hit
    return None


async def record_turn(
    pool, ref: str | None, usage: TurnUsage, count_turn: bool, day: date
) -> dict[str, dict[str, int]]:
    """Add a turn's usage to the service row and the user row; return new totals."""
    values = [
        1 if count_turn else 0,
        usage.llm_calls,
        usage.input_tokens,
        usage.output_tokens,
        usage.cache_read_tokens,
        usage.cache_write_tokens,
        usage.tool_calls,
        round(usage.cost_microusd),
    ]
    totals: dict[str, dict[str, int]] = {}
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                for row_ref in [GLOBAL_REF] + ([ref] if ref else []):
                    await cur.execute(_UPSERT_SQL, (day, row_ref, *values))
                    totals[row_ref] = dict(zip(_COUNTERS, await cur.fetchone(), strict=True))
    return totals


async def claim_alert(pool, day: date, ref: str, level: int) -> int | None:
    """Atomically raise a row's alert level; return the previous level to its claimer.

    Only one caller per level gets a value back. If its delivery fails it calls
    release_alert, so a later turn claims and sends the same level again.
    """
    async with pool.connection() as conn:
        async with conn.transaction():
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT alert_level FROM agent_usage_daily "
                    "WHERE usage_day = %s AND user_ref = %s FOR UPDATE",
                    (day, ref),
                )
                row = await cur.fetchone()
                if row is None or row[0] >= level:
                    return None
                await cur.execute(
                    "UPDATE agent_usage_daily SET alert_level = %s "
                    "WHERE usage_day = %s AND user_ref = %s",
                    (level, day, ref),
                )
                return row[0]


async def release_alert(pool, day: date, ref: str, level: int, previous: int) -> None:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE agent_usage_daily SET alert_level = %s "
                "WHERE usage_day = %s AND user_ref = %s AND alert_level = %s",
                (previous, day, ref, level),
            )


# ── Alerts ────────────────────────────────────────────────────────────────────


def _user_level(row: dict[str, int]) -> int:
    cost = _usd(row["cost_microusd"])
    if cost >= config.USAGE_USER_DAILY_USD or row["turns"] >= config.USAGE_USER_DAILY_TURNS:
        return 2
    if cost >= config.USAGE_ALERT_USER_USD or row["turns"] >= config.USAGE_ALERT_USER_TURNS:
        return 1
    return 0


def _global_level(row: dict[str, int]) -> int:
    cost = _usd(row["cost_microusd"])
    if cost >= config.USAGE_GLOBAL_DAILY_USD:
        return 2
    return 1 if cost >= config.USAGE_ALERT_GLOBAL_USD else 0


def _cache_share(row: dict[str, int]) -> int:
    prompt = row["input_tokens"] + row["cache_read_tokens"] + row["cache_write_tokens"]
    return round(100 * row["cache_read_tokens"] / prompt) if prompt else 0


def format_alert(ref: str, level: int, day: date, row: dict[str, int], service_usd: float) -> str:
    """Discord text for one alert; carries only pseudonymous and aggregate values."""
    cost = _usd(row["cost_microusd"])
    if ref == GLOBAL_REF:
        title = (
            "서비스 일일 한도 도달 — 오늘 AI 채팅 중지" if level == 2 else "서비스 전체 사용량 경고"
        )
        return (
            f"[ssuAI 챗봇] {title}\n"
            f"오늘(KST) {day} · 비용 ${cost:.3f} / 한도 ${config.USAGE_GLOBAL_DAILY_USD:.2f} · "
            f"대화 {row['turns']}회 · LLM 호출 {row['llm_calls']}회\n"
            "조회: ssu-agent 컨테이너에서 python -m ssu_agent.usage top"
        )
    title = "2단계: 일일 한도 도달" if level == 2 else "1단계: 많이 사용"
    return (
        f"[ssuAI 챗봇] 사용량 경고 ({title})\n"
        f"사용자: {display_ref(ref)} · 오늘(KST) {day}\n"
        f"비용 ${cost:.3f} / 한도 ${config.USAGE_USER_DAILY_USD:.2f} · "
        f"대화 {row['turns']}회 / 한도 {config.USAGE_USER_DAILY_TURNS}회 · "
        f"LLM 호출 {row['llm_calls']}회 · 도구 {row['tool_calls']}회\n"
        f"캐시 읽기 비율 {_cache_share(row)}% · 서비스 전체 오늘 ${service_usd:.2f}\n"
        f"조회: ssu-agent 컨테이너에서 python -m ssu_agent.usage show {display_ref(ref)}"
    )


async def send_discord(text: str) -> bool:
    """POST one message to the alert webhook. Never raises; never logs the URL."""
    url = config.DISCORD_WEBHOOK_URL
    if not url:
        return False
    payload = {"content": text, "allowed_mentions": {"parse": []}}
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            for attempt in range(2):
                response = await client.post(url, json=payload)
                if response.status_code == 429 and attempt == 0:
                    retry_after = 1.0
                    try:
                        retry_after = float(response.json().get("retry_after", 1.0))
                    except ValueError:
                        pass
                    await asyncio.sleep(min(max(retry_after, 0.0), 5.0))
                    continue
                if response.is_success:
                    logger.info("usage alert sent: status=%d", response.status_code)
                    return True
                logger.error("usage alert rejected by webhook: status=%d", response.status_code)
                return False
    except Exception as exc:
        # httpx messages can quote the request URL, which embeds the webhook token.
        logger.error("usage alert failed: type=%s", type(exc).__name__)
    return False


# Minimum gap before a turn retries an alert whose delivery failed; the retry loop
# (retry_pending_alerts) runs at this interval regardless of turns.
ALERT_RETRY_SECONDS = 300
_failed_alerts: dict[tuple[date, str, int], float] = {}


async def _alert(
    pool, day: date, totals: dict[str, dict[str, int]], *, retry_now: bool = False
) -> None:
    if not config.DISCORD_WEBHOOK_URL:
        return  # nothing claimed, so alerts start once a webhook is configured
    service_usd = _usd(totals[GLOBAL_REF]["cost_microusd"]) if GLOBAL_REF in totals else 0.0
    for ref, row in totals.items():
        level = _global_level(row) if ref == GLOBAL_REF else _user_level(row)
        if not level:
            continue
        key = (day, ref, level)
        failed_at = _failed_alerts.get(key)
        if not retry_now and failed_at is not None:
            if time.monotonic() - failed_at < ALERT_RETRY_SECONDS:
                continue  # during an outage, leave retries to the retry loop
        previous = await claim_alert(pool, day, ref, level)
        if previous is None:
            continue
        delivered = await send_discord(format_alert(ref, level, day, row, service_usd))
        observability.record_alert("global" if ref == GLOBAL_REF else "user", str(level), delivered)
        if delivered:
            _failed_alerts.pop(key, None)
            continue
        # Give the level back so it is sent later, by a turn or the retry loop.
        await release_alert(pool, day, ref, level, previous)
        _failed_alerts[key] = time.monotonic()
        name = ref if ref == GLOBAL_REF else display_ref(ref)
        logger.error("usage alert not delivered, will retry: ref=%s level=%d", name, level)


async def retry_pending_alerts(pool) -> None:
    """Send today's alerts that are due but undelivered, without waiting for a turn.

    A capped user's or the stopped service's turns are all refused at admission,
    so their level-2 alert could otherwise never be retried. Also covers a
    restart: a released level is in the table, not only in this process.
    """
    if not config.DISCORD_WEBHOOK_URL:
        return
    day = kst_today()
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                f"SELECT user_ref, alert_level, {', '.join(_COUNTERS)} FROM agent_usage_daily "
                "WHERE usage_day = %s",
                (day,),
            )
            rows = await cur.fetchall()
    totals = {row[0]: dict(zip(_COUNTERS, row[2:], strict=True)) for row in rows}
    due = {
        ref: totals[ref]
        for ref, level, *_ in rows
        if (_global_level(totals[ref]) if ref == GLOBAL_REF else _user_level(totals[ref])) > level
    }
    if due:
        if GLOBAL_REF in totals:
            due.setdefault(GLOBAL_REF, totals[GLOBAL_REF])
        await _alert(pool, day, due, retry_now=True)


_STORE_OPERATIONS = {
    "usage admission": "admission",
    "usage record": "record",
    "owner check": "owner_check",
}


class _StorageFailures:
    """Counts usage storage failures and tells the owner when they repeat."""

    WINDOW_SECONDS = 600
    THRESHOLD = 3
    NOTIFY_EVERY_SECONDS = 1800

    def __init__(self) -> None:
        self.times: list[float] = []
        self.notified_at = float("-inf")

    async def failed(self, what: str) -> None:
        observability.record_store_failure(_STORE_OPERATIONS.get(what, "record"))
        now = time.monotonic()
        self.times = [t for t in self.times if now - t < self.WINDOW_SECONDS] + [now]
        if (
            len(self.times) >= self.THRESHOLD
            and now - self.notified_at >= self.NOTIFY_EVERY_SECONDS
        ):
            self.notified_at = now
            delivered = await send_discord(
                f"[ssuAI 챗봇] 사용량 저장소 장애: 최근 10분 동안 {len(self.times)}건 실패"
                f"(마지막: {what}). 이 동안 새 대화는 거절되고, 실패한 기록은 원장에서 빠집니다. "
                "ssu-agent 로그의 'usage ' 항목을 확인해 주세요."
            )
            observability.record_alert("storage", "storage", delivered)


storage_failures = _StorageFailures()


async def record_and_alert(pool, ref: str | None, usage: TurnUsage, count_turn: bool) -> None:
    """Persist a finished turn (one retry) and send any newly crossed alert. Never raises."""
    day = usage.usage_day
    totals = None
    for attempt in range(2):
        try:
            totals = await asyncio.wait_for(
                record_turn(pool, ref, usage, count_turn, day),
                timeout=config.AGENT_STORAGE_TIMEOUT_SECONDS,
            )
            break
        except Exception as exc:
            if attempt == 0:
                await asyncio.sleep(1.0)
                continue
            logger.error(
                "usage record failed: type=%s cost_microusd=%d llm_calls=%d",
                type(exc).__name__,
                round(usage.cost_microusd),
                usage.llm_calls,
            )
            await storage_failures.failed("usage record")
            return
    try:
        await _alert(pool, day, totals)
    except Exception as exc:
        logger.warning("usage alert check failed: type=%s", type(exc).__name__)


_background: set[asyncio.Task] = set()


def record_in_background(pool, ref: str | None, usage: TurnUsage, count_turn: bool) -> None:
    """Schedule recording so a disconnect or cancellation cannot drop or delay it."""
    task = asyncio.get_running_loop().create_task(record_and_alert(pool, ref, usage, count_turn))
    _background.add(task)
    task.add_done_callback(_background.discard)


async def drain(timeout: float) -> None:
    """Wait for pending usage writes before the pool closes (shutdown, redeploy)."""
    if _background:
        done, pending = await asyncio.wait(set(_background), timeout=timeout)
        if pending:
            logger.error("usage writes still pending at shutdown: count=%d", len(pending))


async def today_summary(pool) -> tuple[float, int, int, int]:
    """(service cost USD, turns, active users, users at a cap) for today, KST."""
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT"
                " coalesce(sum(cost_microusd) FILTER (WHERE user_ref = %(g)s), 0),"
                " coalesce(sum(turns) FILTER (WHERE user_ref = %(g)s), 0),"
                " count(*) FILTER (WHERE user_ref <> %(g)s),"
                " count(*) FILTER (WHERE user_ref <> %(g)s AND"
                "   (cost_microusd >= %(cost_cap)s OR turns >= %(turn_cap)s))"
                " FROM agent_usage_daily WHERE usage_day = %(day)s",
                {
                    "g": GLOBAL_REF,
                    "day": kst_today(),
                    "cost_cap": config.USAGE_USER_DAILY_USD * 1_000_000,
                    "turn_cap": config.USAGE_USER_DAILY_TURNS,
                },
            )
            cost, turns, users, capped = await cur.fetchone()
    return _usd(float(cost)), int(turns), int(users), int(capped)


# ── Operator CLI ──────────────────────────────────────────────────────────────


def _parse_ref(text: str) -> str:
    return text.removeprefix("u:").strip().lower()


def _print_rows(rows: list[tuple]) -> None:
    print("day         ref                 turns  llm  tools  cost_usd  cache_read%")
    for day, ref, turns, llm, tools, cost, inp, read, write in rows:
        share = _cache_share(
            {"input_tokens": inp, "cache_read_tokens": read, "cache_write_tokens": write}
        )
        name = ref if ref == GLOBAL_REF else display_ref(ref)
        print(f"{day}  {name:<18} {turns:>6} {llm:>4} {tools:>6}  {_usd(cost):>8.4f}  {share:>10}")


_ROW_COLUMNS = (
    "usage_day, user_ref, turns, llm_calls, tool_calls, cost_microusd, "
    "input_tokens, cache_read_tokens, cache_write_tokens"
)


async def _cli(args: argparse.Namespace) -> int:
    from psycopg_pool import AsyncConnectionPool

    if args.command == "test-alert":
        if not config.DISCORD_WEBHOOK_URL:
            print("DISCORD_WEBHOOK_URL(_FILE) is not set", file=sys.stderr)
            return 1
        ok = await send_discord("[ssuAI 챗봇] 사용량 알림 연결 테스트입니다. 조치할 일은 없습니다.")
        print("sent" if ok else "failed")
        return 0 if ok else 1
    if args.command == "whois":
        if not config.USAGE_HMAC_KEY:
            print("USAGE_HMAC_KEY is not set", file=sys.stderr)
            return 1
        student_id = args.student_id or getpass.getpass("studentId (not echoed): ")
        print(display_ref(user_ref(student_id.strip())))
        return 0
    if args.command in {"person", "forget"}:
        args.student_id = (args.student_id or getpass.getpass("studentId (not echoed): ")).strip()
        if not args.student_id:
            print("a student id is required", file=sys.stderr)
            return 1
    from ssu_agent import records

    async with AsyncConnectionPool(
        conninfo=config.DATABASE_URL, min_size=1, max_size=1, open=False
    ) as pool:
        async with pool.connection() as conn:
            if args.command == "forget":
                counts = await records.forget(conn, args.student_id, args.apply)
                for name, count in counts.items():
                    print(f"{name:<22} {count}")
                print("deleted" if args.apply else "dry run: nothing deleted (add --apply)")
                return 0
            if args.command == "purge-academic-checkpoints":
                threads = await records.purge_academic_checkpoints(conn, args.apply)
                verb = "deleted checkpoints of" if args.apply else "dry run: would delete"
                print(f"{verb} {threads} thread(s)")
                return 0
            async with conn.cursor() as cur:
                if args.command == "person":
                    await records.print_person(cur, args.student_id, args.days, args.show_text)
                    return 0
                if args.command == "show":
                    since = kst_today() - timedelta(days=args.days - 1)
                    await cur.execute(
                        f"SELECT {_ROW_COLUMNS} FROM agent_usage_daily "
                        "WHERE user_ref = %s AND usage_day >= %s ORDER BY usage_day",
                        (_parse_ref(args.ref), since),
                    )
                else:  # top
                    day = date.fromisoformat(args.day) if args.day else kst_today()
                    await cur.execute(
                        f"SELECT {_ROW_COLUMNS} FROM agent_usage_daily WHERE usage_day = %s "
                        "ORDER BY user_ref = %s DESC, cost_microusd DESC, turns DESC LIMIT %s",
                        (day, GLOBAL_REF, args.limit + 1),
                    )
                _print_rows(await cur.fetchall())
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ssu_agent.usage", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="daily rows of one user ref")
    show.add_argument("ref")
    show.add_argument("--days", type=int, default=7)
    whois = commands.add_parser("whois", help="ref of a student id (prompted if omitted)")
    whois.add_argument("student_id", nargs="?")
    top = commands.add_parser("top", help="heaviest users of a day, refs only")
    top.add_argument("--day")
    top.add_argument("--limit", type=int, default=10)
    commands.add_parser("test-alert", help="send a test message to the alert webhook")
    person = commands.add_parser("person", help="a person's access events and conversations")
    person.add_argument("student_id", nargs="?")
    person.add_argument("--days", type=int, default=365)
    person.add_argument("--show-text", action="store_true", help="print question and answer text")
    forget = commands.add_parser("forget", help="delete everything kept about a person")
    forget.add_argument("student_id", nargs="?")
    forget.add_argument("--apply", action="store_true", help="delete; without it, only count")
    purge = commands.add_parser(
        "purge-academic-checkpoints", help="one-time: drop pre-redaction school-lookup checkpoints"
    )
    purge.add_argument("--apply", action="store_true", help="delete; without it, only count")
    return asyncio.run(_cli(parser.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
