"""Chat access events and the conversation store (ADR 0030).

Every chat turn, admitted or refused, and every resume produces one access event
in the shape of the shared ssuAI access-event contract (``type: "chat"``):

- a pseudonymous JSON line on stdout (logger ``ssuai.access``), which the log
  collector ships off the VM: the user is ``u:<ref>`` or ``anon``, never a
  student id, name, message text or tool argument;
- an identifiable row in ``agent_access_events`` (the same fields plus the
  student id), kept ACCESS_EVENT_RETENTION_DAYS in this database only.

Each admitted turn also writes one ``agent_conversations`` row (question, answer,
tools called, outcome), kept CHAT_LOG_RETENTION_DAYS. A turn that called a tool
returning grades or academic records (privacy.ACADEMIC_RECORD_TOOLS) keeps no
question or answer text, only the metadata.

Both writes are asynchronous and lossy under overload: a bounded queue, a drop
counter, and never a failed or delayed turn.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import logging.handlers
import queue
import re
import secrets
import sys
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from urllib.parse import unquote

from ssu_agent import config, observability, privacy, usage

logger = logging.getLogger(__name__)

# ── Request context ───────────────────────────────────────────────────────────

_COUNTRY_RE = re.compile(r"[A-Z]{2}")
# English (Latin-script) city names, as the hosting platform sends them: a Hangul
# value would more likely be a name than a city, so it is dropped.
_CITY_RE = re.compile(r"[A-Za-z0-9\u00c0-\u024f .'-]{1,64}")
# A UUID or 16-64 hex digits: a request id, never a free-form value such as a student id.
_RID_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
    r"|[0-9a-fA-F]{16,64}"
)


def geo_from_headers(headers, agent_key: str | None) -> tuple[str | None, str | None]:
    """Country and city forwarded by the web proxy; only from a request with the proxy key."""
    expected = config.AGENT_API_KEY
    if (
        not expected
        or not agent_key
        or not secrets.compare_digest(agent_key.encode(), expected.encode())
    ):
        return None, None
    country = (headers.get("x-agent-geo-country") or "").strip().upper()
    if not _COUNTRY_RE.fullmatch(country):
        return None, None
    city = unquote(headers.get("x-agent-geo-city") or "").strip()
    return country, city if _CITY_RE.fullmatch(city) and city.strip(" .'-") else None


def request_id(headers) -> str:
    value = headers.get("x-trace-id") or ""
    return value if _RID_RE.fullmatch(value) else "none"


@dataclass
class ChatRequest:
    """What a turn's records need to know about its request."""

    principal: str | None = None
    thread_id: str | None = None
    question: str | None = None
    geo_country: str | None = None
    geo_city: str | None = None
    rid: str = "none"


@dataclass
class ChatResult:
    route: str
    outcome: str  # observability.TurnTrace outcome or a rejection reason
    duration_ms: int = 0
    admitted: bool = False
    usage: usage.TurnUsage = field(default_factory=usage.TurnUsage)
    tools: list[str] = field(default_factory=list)
    answer: str = ""


# ── The contract event ────────────────────────────────────────────────────────

_OK_OUTCOMES = {"ok", "interrupted"}
_REFUSED_OUTCOMES = {
    "turn_in_progress",
    "service_busy",
    "usage_limit_user",
    "usage_limit_global",
    "turn_budget",
    "login_required",
    "no_pending_action",
    "forbidden",
    "deleted",
}
_ROUTE_PROVIDERS = {"academic": "saint", "lms": "lms", "library": "library"}
_process_session_key = secrets.token_bytes(32)


def _session_ref(thread_id: str | None) -> str:
    if not thread_id:
        return "none"
    key = config.USAGE_HMAC_KEY.encode("utf-8") or _process_session_key
    digest = hmac.new(key, f"access-session:v1:{thread_id}".encode(), hashlib.sha256)
    return "s:" + digest.hexdigest()[:16]


def _user(principal: str | None) -> str:
    ref = usage.user_ref(principal)
    return usage.display_ref(ref) if ref else "anon"


def access_event(request: ChatRequest, result: ChatResult, ts: datetime) -> dict:
    """The contract's field set, in its order; no student id or text in it."""
    if result.outcome in _OK_OUTCOMES:
        outcome = "ok"
    elif result.outcome in _REFUSED_OUTCOMES:
        outcome = "refused"
    else:
        outcome = "error"
    turn = result.usage
    event = {
        "kind": "access",
        "v": 1,
        "ts": ts.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "service": "ssuagent",
        "type": "chat",
        "channel": "web",
        "user": _user(request.principal),
        "session": _session_ref(request.thread_id),
        "client": "browser",
        "provider": _ROUTE_PROVIDERS.get(result.route, "none"),
        "action": result.route,
        "outcome": outcome,
        "status": result.outcome.upper()[:32],
        "duration_ms": max(int(result.duration_ms), 0),
        # No client IP reaches ssuAgent: location comes from the web proxy's headers.
        "ip_prefix": "none",
        "geo_country": request.geo_country or "none",
        "geo_city": (request.geo_city if request.geo_country else None) or "none",
        "geo_lat": None,
        "geo_lon": None,
        "net_org": "none",
        "via": "proxy",
        "ua": "none",
        "rid": request.rid,
        "tokens": turn.input_tokens
        + turn.output_tokens
        + turn.cache_read_tokens
        + turn.cache_write_tokens,
        "cost_usd": round(turn.cost_microusd / 1_000_000, 6),
    }
    return event


def access_line(event: dict) -> str:
    return json.dumps(event, ensure_ascii=False, separators=(",", ":"))


# ── stdout line: its own logger, bounded queue, drop instead of block ─────────

_LINE_QUEUE_SIZE = 10_000


class _DroppingQueueHandler(logging.handlers.QueueHandler):
    def enqueue(self, record: logging.LogRecord) -> None:
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            observability.record_dropped("access_line", "queue_full")


access_logger = logging.getLogger("ssuai.access")
access_logger.setLevel(logging.INFO)
access_logger.propagate = False
_line_queue: queue.Queue = queue.Queue(maxsize=_LINE_QUEUE_SIZE)
if not access_logger.handlers:
    access_logger.addHandler(_DroppingQueueHandler(_line_queue))
_stdout = logging.StreamHandler(sys.stdout)
_stdout.setFormatter(logging.Formatter("%(message)s"))
_line_listener = logging.handlers.QueueListener(_line_queue, _stdout)
_listening = False


# ── Database ──────────────────────────────────────────────────────────────────

# The contract's shared row columns, in its order (name and major live in ssuMCP's students).
_EVENT_COLUMNS = (
    "ts",
    "service",
    "type",
    "channel",
    "user_ref",
    "session",
    "client",
    "provider",
    "action",
    "outcome",
    "status",
    "duration_ms",
    "ip_prefix",
    "geo_country",
    "geo_city",
    "geo_lat",
    "geo_lon",
    "net_org",
    "via",
    "ua",
    "rid",
    "tokens",
    "cost_usd",
)

# Column names and sizes follow the access-event contract and ssuMCP's access_events, so
# the two tables UNION ALL on the shared columns. There is no IP column.
TABLE_DDL = (
    """
    CREATE TABLE IF NOT EXISTS agent_access_events (
        id          bigserial    PRIMARY KEY,
        ts          timestamptz  NOT NULL,
        service     varchar(16)  NOT NULL,
        type        varchar(8)   NOT NULL,
        channel     varchar(8)   NOT NULL,
        student_id  varchar(128),
        user_ref    varchar(18)  NOT NULL,
        session     varchar(18)  NOT NULL,
        client      varchar(32)  NOT NULL,
        provider    varchar(16)  NOT NULL,
        action      varchar(96)  NOT NULL,
        outcome     varchar(8)   NOT NULL,
        status      varchar(32)  NOT NULL,
        duration_ms integer      NOT NULL,
        ip_prefix   varchar(24)  NOT NULL,
        geo_country varchar(4)   NOT NULL,
        geo_city    varchar(64)  NOT NULL,
        geo_lat     real,
        geo_lon     real,
        net_org     varchar(96)  NOT NULL,
        via         varchar(8)   NOT NULL,
        ua          varchar(64)  NOT NULL,
        rid         varchar(64)  NOT NULL,
        tokens      integer,
        cost_usd    numeric(12, 6)
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_access_events_ts_idx ON agent_access_events USING brin (ts)",
    "CREATE INDEX IF NOT EXISTS agent_access_events_student_idx "
    "ON agent_access_events (student_id, ts) WHERE student_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS agent_access_events_user_idx ON agent_access_events (user_ref, ts)",
    # The same operator views as ssuMCP's access_events (ADR 0107), for chat turns.
    """
    CREATE OR REPLACE VIEW agent_access_daily_actives AS
    SELECT (ts AT TIME ZONE 'Asia/Seoul')::date AS kst_day,
           count(DISTINCT student_id) AS people,
           count(DISTINCT session)    AS sessions,
           count(*)                   AS events
    FROM agent_access_events
    GROUP BY 1
    """,
    """
    CREATE OR REPLACE VIEW agent_access_monthly_actives AS
    SELECT date_trunc('month', ts AT TIME ZONE 'Asia/Seoul')::date AS kst_month,
           count(DISTINCT student_id) AS people,
           count(*)                   AS events
    FROM agent_access_events
    GROUP BY 1
    """,
    """
    CREATE OR REPLACE VIEW agent_access_people AS
    SELECT student_id,
           min(user_ref)                                        AS user_ref,
           min(ts)                                              AS first_seen,
           max(ts)                                              AS last_seen,
           count(DISTINCT (ts AT TIME ZONE 'Asia/Seoul')::date) AS active_days,
           count(*)                                             AS turns,
           sum(cost_usd)                                        AS cost_usd
    FROM agent_access_events
    WHERE student_id IS NOT NULL
    GROUP BY student_id
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_conversations (
        id             bigserial    PRIMARY KEY,
        ts             timestamptz  NOT NULL,
        student_id     varchar(128),
        user_ref       varchar(18)  NOT NULL,
        thread_id      varchar(128),
        route          varchar(16)  NOT NULL,
        outcome        varchar(32)  NOT NULL,
        tools          text[]       NOT NULL,
        content_stored boolean      NOT NULL,
        question       text,
        answer         text
    )
    """,
    "CREATE INDEX IF NOT EXISTS agent_conversations_ts_idx ON agent_conversations (ts)",
    "CREATE INDEX IF NOT EXISTS agent_conversations_student_idx "
    "ON agent_conversations (student_id, ts)",
    "CREATE INDEX IF NOT EXISTS agent_conversations_thread_idx ON agent_conversations (thread_id)",
)

_INSERT_EVENT_SQL = (
    f"INSERT INTO agent_access_events (student_id, {', '.join(_EVENT_COLUMNS)}) "
    f"VALUES (%s, {', '.join(['%s'] * len(_EVENT_COLUMNS))})"
)
_INSERT_CONVERSATION_SQL = (
    "INSERT INTO agent_conversations (ts, student_id, user_ref, thread_id, route, outcome, "
    "tools, content_stored, question, answer) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
)

_DB_QUEUE_SIZE = 2_000
_BATCH = 100
_db_queue: asyncio.Queue | None = None
_writer: asyncio.Task | None = None
_stopped = False


def _clean(value):
    """Drop what PostgreSQL text rejects (NUL, lone surrogates), so no row can fail a batch."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _event_row(event: dict, principal: str | None, ts: datetime) -> tuple:
    values = {**event, "ts": ts, "user_ref": event["user"]}
    return tuple(_clean(v) for v in (principal, *(values.get(column) for column in _EVENT_COLUMNS)))


def _conversation_row(request: ChatRequest, result: ChatResult, event: dict, ts: datetime):
    stored = not privacy.looked_up_academic_records(result.tools)
    row = (
        ts,
        request.principal,
        event["user"],
        request.thread_id,
        result.route,
        result.outcome,
        list(dict.fromkeys(result.tools)),
        stored,
        request.question if stored else None,
        result.answer if stored else None,
    )
    return tuple(_clean(v) for v in row)


def record_chat(request: ChatRequest, result: ChatResult) -> None:
    """Emit one turn's access event and, when admitted, its conversation row. Never raises."""
    try:
        ts = datetime.now(UTC)
        event = access_event(request, result, ts)
        access_logger.info(access_line(event))
        items = [(_INSERT_EVENT_SQL, _event_row(event, request.principal, ts), "access")]
        if result.admitted:
            items.append(
                (
                    _INSERT_CONVERSATION_SQL,
                    _conversation_row(request, result, event, ts),
                    "conversation",
                )
            )
        for item in items:
            if _db_queue is None:
                if _stopped:  # a turn that finished after shutdown began
                    observability.record_dropped(item[2], "stopped")
                continue  # no database (local runs without the lifespan)
            try:
                _db_queue.put_nowait(item)
            except asyncio.QueueFull:
                observability.record_dropped(item[2], "queue_full")
    except Exception as exc:
        logger.warning("chat record not written: type=%s", type(exc).__name__)


async def _write_rows(pool, rows: list, *, together: bool) -> list:
    """Write rows in one transaction, or each in its own; return the rows not written."""
    async with asyncio.timeout(config.AGENT_STORAGE_TIMEOUT_SECONDS * 5):
        async with pool.connection() as conn:
            if together:
                async with conn.transaction():
                    async with conn.cursor() as cur:
                        for sql, row, _kind in rows:
                            await cur.execute(sql, row)
                return []
            failed = []
            for item in rows:
                try:
                    async with conn.transaction():
                        async with conn.cursor() as cur:
                            await cur.execute(item[0], item[1])
                except Exception as exc:
                    logger.warning("chat record row rejected: type=%s", type(exc).__name__)
                    failed.append(item)
            return failed


async def _write_batches(pool) -> None:
    while True:
        batch = [await _db_queue.get()]
        while len(batch) < _BATCH and not _db_queue.empty():
            batch.append(_db_queue.get_nowait())
        try:
            failed = await _write_rows(pool, batch, together=True)
        except Exception as exc:
            logger.warning(
                "chat records batch failed, retrying per row: type=%s rows=%d",
                type(exc).__name__,
                len(batch),
            )
            # One bad row must not take the others with it.
            try:
                failed = await _write_rows(pool, batch, together=False)
            except Exception as retry_exc:
                logger.warning("chat records write failed: type=%s", type(retry_exc).__name__)
                failed = batch
        for _sql, _row, kind in failed:
            observability.record_dropped(kind, "write_failed")
        for _ in batch:
            _db_queue.task_done()


def start(pool) -> None:
    """Start the stdout line listener and the database writer (FastAPI lifespan)."""
    global _db_queue, _listening, _stopped, _writer
    _stopped = False
    if not _listening:
        _line_listener.start()
        _listening = True
    _db_queue = asyncio.Queue(maxsize=_DB_QUEUE_SIZE)
    _writer = asyncio.create_task(_write_batches(pool))


async def stop(timeout: float) -> None:
    """Flush what is queued (shutdown, redeploy), then stop both writers."""
    global _db_queue, _listening, _stopped, _writer
    _stopped = True
    if _db_queue is not None and _writer is not None:
        try:
            await asyncio.wait_for(_db_queue.join(), timeout=timeout)
        except TimeoutError:
            logger.error("chat records still queued at shutdown: count=%d", _db_queue.qsize())
        _writer.cancel()
        with suppress(asyncio.CancelledError):
            await _writer
    _db_queue = _writer = None
    if _listening:
        _line_listener.stop()  # writes the lines still queued
        _listening = False


async def cleanup(pool) -> int:
    """Delete one batch per table of rows past their retention; return rows deleted."""
    deleted = 0
    for table, days in (
        ("agent_access_events", config.ACCESS_EVENT_RETENTION_DAYS),
        ("agent_conversations", config.CHAT_LOG_RETENTION_DAYS),
    ):
        if days <= 0:
            continue
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    f"DELETE FROM {table} WHERE id IN (SELECT id FROM {table} "
                    "WHERE ts < now() - (%s * interval '1 day') ORDER BY ts LIMIT %s)",
                    (days, 5_000),
                )
                deleted += cur.rowcount or 0
    return deleted


# ── Operator commands (python -m ssu_agent.usage person|forget|purge-academic-checkpoints)

_CHECKPOINT_TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")


def _owner_digests(student_id: str) -> list[str]:
    # The two digests main._hash_principal has written for a principal-owned thread.
    digests = [hashlib.sha256(student_id.encode("utf-8")).hexdigest()]
    if config.USAGE_HMAC_KEY:
        digests.append(usage.keyed_digest("thread-owner:v1", student_id))
    return digests


async def print_person(cur, student_id: str, days: int, show_text: bool) -> None:
    """A person's access events and stored conversations; message text only on request."""
    ref = usage.user_ref(student_id)
    print(f"ref: {usage.display_ref(ref) if ref else '(USAGE_HMAC_KEY not set)'}")
    await cur.execute(
        "SELECT ts, action, outcome, status, duration_ms, tokens, cost_usd, geo_country, "
        "geo_city FROM agent_access_events WHERE student_id = %s "
        "AND ts >= now() - (%s * interval '1 day') ORDER BY ts",
        (student_id, days),
    )
    events = await cur.fetchall()
    print(f"access events ({len(events)}):")
    for ts, action, outcome, status, ms, tokens, cost, country, city in events:
        place = " ".join(part for part in (country, city) if part) or "-"
        print(
            f"  {ts:%Y-%m-%d %H:%M:%S%z}  {action:<10} {outcome:<7} {status:<18} "
            f"{ms:>6}ms  tokens={tokens or 0}  ${float(cost or 0):.6f}  {place}"
        )
    await cur.execute(
        "SELECT ts, thread_id, route, outcome, tools, content_stored, question, answer "
        "FROM agent_conversations WHERE student_id = %s "
        "AND ts >= now() - (%s * interval '1 day') ORDER BY ts",
        (student_id, days),
    )
    rows = await cur.fetchall()
    print(f"conversations ({len(rows)}):")
    for ts, thread, route, outcome, tools, stored, question, answer in rows:
        print(
            f"  {ts:%Y-%m-%d %H:%M:%S%z}  thread={thread}  {route:<10} {outcome:<12} "
            f"tools={','.join(tools) or '-'}"
        )
        if not stored:
            print("    (academic records looked up: no text kept)")
        elif show_text:
            print(f"    Q: {question or ''}")
            print(f"    A: {answer or ''}")
        else:
            print(
                f"    text: question {len(question or '')} chars, answer {len(answer or '')} chars"
            )


async def forget(conn, student_id: str, apply: bool) -> dict[str, int]:
    """Count, and with apply delete, everything this service keeps about a person."""
    ref = usage.user_ref(student_id)
    counts: dict[str, int] = {}
    async with conn.transaction():
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT thread_id FROM thread_owners WHERE owner_kind = 'principal' "
                "AND owner = ANY(%s) FOR UPDATE",
                (_owner_digests(student_id),),
            )
            threads = [row[0] for row in await cur.fetchall()]
            counts["threads"] = len(threads)
            # Rows of the person's threads from before they signed in carry no student
            # id; the thread links them (the access event through its session ref).
            sessions = [_session_ref(thread) for thread in threads] if config.USAGE_HMAC_KEY else []
            targets = [
                (
                    "agent_access_events",
                    "student_id = %s OR session = ANY(%s)",
                    (student_id, sessions),
                ),
                (
                    "agent_conversations",
                    "student_id = %s OR thread_id = ANY(%s)",
                    (student_id, threads),
                ),
                ("agent_usage_daily", "user_ref = %s", (ref,) if ref else None),
                *((table, "thread_id = ANY(%s)", (threads,)) for table in _CHECKPOINT_TABLES),
            ]
            for table, where, params in targets:
                if params is None:
                    counts[table] = 0
                    continue
                if apply:
                    await cur.execute(f"DELETE FROM {table} WHERE {where}", params)
                    counts[table] = cur.rowcount or 0
                else:
                    await cur.execute(f"SELECT count(*) FROM {table} WHERE {where}", params)
                    counts[table] = (await cur.fetchone())[0]
            if apply and threads:
                # Same tombstone as DELETE /agent/threads: no owner, late writes refused.
                await cur.execute(
                    "UPDATE thread_owners SET owner = NULL, owner_kind = 'deleted', "
                    "last_accessed_at = now() WHERE thread_id = ANY(%s)",
                    (threads,),
                )
    return counts


async def purge_academic_checkpoints(conn, apply: bool) -> int:
    """Delete the checkpoints of threads that ran the academic or LMS agent; return the count.

    For checkpoints written before answers built from u-SAINT and LMS results were
    redacted (ADR 0030). Each sub-agent checkpoints under its own namespace, which
    marks the thread; the thread's owner row is kept.
    """
    async with conn.transaction():
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT DISTINCT thread_id FROM checkpoints "
                "WHERE checkpoint_ns LIKE 'academic\\_agent:%' "
                "OR checkpoint_ns LIKE 'lms\\_agent:%'"
            )
            threads = [row[0] for row in await cur.fetchall()]
            if apply and threads:
                for table in _CHECKPOINT_TABLES:
                    await cur.execute(f"DELETE FROM {table} WHERE thread_id = ANY(%s)", (threads,))
    return len(threads)
