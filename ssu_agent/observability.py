"""Prometheus metrics and JSON logs for ssuAgent (ADR 0029).

Metrics are served by prometheus_client's own HTTP listener on a separate,
container-internal port (METRICS_PORT, default 9464), never by the public
FastAPI app. The app runs as one uvicorn process, so the default single-process
registry is exact; no multiprocess mode is needed.

Every label has a closed value set: no user ref, thread id, student id, message
text or tool argument ever becomes a label. Tool and model names are bounded
(see _tool_label and _model_label).
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from prometheus_client import Counter, Gauge, Histogram, start_http_server

from ssu_agent import config

logger = logging.getLogger(__name__)

# ── Label vocabularies ────────────────────────────────────────────────────────

ROUTES = ("supervisor", "academic", "library", "lms", "resume", "none")
TURN_OUTCOMES = (
    "ok",  # the turn finished and its answer was streamed
    "interrupted",  # paused for a HITL approval
    "error",
    "capacity",  # every model of the sequence was busy / rate-limited
    "deadline",
    "turn_budget",
    "disconnected",  # the client left before the turn finished
    "usage_limit_user",
    "usage_limit_global",
    "turn_in_progress",
    "service_busy",
)
LLM_OUTCOMES = ("ok", "capacity", "error")
TOKEN_KINDS = ("input", "output", "cache_read", "cache_write")
TOOL_OUTCOMES = ("ok", "tool_error", "exception")
MCP_ERROR_KINDS = ("transport", "protocol", "timeout", "other")
HITL_EVENTS = ("interrupt", "approved", "cancelled")
ALERT_SCOPES = ("user", "global", "storage")
ALERT_LEVELS = ("1", "2", "storage")
ALERT_RESULTS = ("sent", "failed")
STORE_OPERATIONS = ("admission", "record", "owner_check")
REJECTION_REASONS = ("login_required", "no_pending_action")
RECORD_KINDS = ("access_line", "access", "conversation")
DROP_REASONS = ("queue_full", "write_failed", "stopped")
MODEL_OTHER = "other"
TOOL_OTHER = "other"
_MAX_TOOL_LABELS = 64  # the MCP catalog has about 50 tools
_TOOL_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")

# Turn latency measured in the live evals: deterministic replies ~0 s, p50 2-6 s,
# p95 12-21 s, slowest 27.7 s; the turn deadline is 50 s.
TURN_BUCKETS = (0.25, 0.5, 1, 2, 3, 5, 8, 12, 20, 30, 45, 60)

# ── Metrics ───────────────────────────────────────────────────────────────────

TURNS = Counter(
    "ssuagent_turns",
    "Chat turns by route and outcome, admission refusals included.",
    ["route", "outcome"],
)
TURN_DURATION = Histogram(
    "ssuagent_turn_duration_seconds",
    "Wall time of an admitted turn, from admission to its last SSE frame.",
    ["route", "outcome"],
    buckets=TURN_BUCKETS,
)
TURNS_IN_FLIGHT = Gauge("ssuagent_turns_in_flight", "Admitted turns currently streaming.")
LLM_CALLS = Counter("ssuagent_llm_calls", "Model calls by model and outcome.", ["model", "outcome"])
LLM_TOKENS = Counter(
    "ssuagent_llm_tokens", "Tokens of finished model calls by model and kind.", ["model", "kind"]
)
LLM_COST = Counter(
    "ssuagent_llm_cost_usd", "Estimated cost of finished model calls, list prices.", ["model"]
)
FALLBACK_SERVES = Counter(
    "ssuagent_fallback_serves",
    "Agent loops answered by a provider after the first one in the sequence.",
    ["agent", "model"],
)
TOOL_CALLS = Counter("ssuagent_tool_calls", "Tool calls by tool and outcome.", ["tool", "outcome"])
MCP_ERRORS = Counter("ssuagent_mcp_errors", "Exceptions raised by MCP tool calls.", ["kind"])
HITL = Counter("ssuagent_hitl", "HITL approvals: interrupts, approvals, cancellations.", ["event"])
ALERTS = Counter("ssuagent_usage_alerts", "Usage alert deliveries.", ["scope", "level", "result"])
STORE_FAILURES = Counter(
    "ssuagent_usage_store_failures", "Usage storage steps that failed.", ["operation"]
)
REJECTIONS = Counter("ssuagent_request_rejections", "Requests refused before a turn.", ["reason"])
RECORDS_DROPPED = Counter(
    "ssuagent_records_dropped",
    "Access events and conversation rows not written (queue full or write failed).",
    ["record", "reason"],
)
COST_TODAY = Gauge("ssuagent_chat_cost_today_usd", "Ledger: service cost today (KST).")
TURNS_TODAY = Gauge("ssuagent_chat_turns_today", "Ledger: admitted turns today (KST).")
ACTIVE_USERS_TODAY = Gauge(
    "ssuagent_chat_active_users_today", "Ledger: distinct signed-in users with a turn today."
)
USERS_AT_CAP_TODAY = Gauge(
    "ssuagent_chat_users_at_cap_today", "Ledger: users who reached a daily cap today."
)

# ── Label helpers ─────────────────────────────────────────────────────────────

_AGENT_ROUTES = {
    "academic_agent": "academic",
    "library_agent": "library",
    "lms_agent": "lms",
    "academic": "academic",
    "library": "library",
    "lms": "lms",
}
_SCOPE_AGENTS = {"학사 에이전트": "academic", "LMS 에이전트": "lms", "library": "library"}
_seen_tools: set[str] = set()


def route_label(agent: str | None) -> str:
    return _AGENT_ROUTES.get(agent or "", "supervisor")


def agent_label(scope: str) -> str:
    """Map a fallback-loop scope (supervisor, Korean sub-agent tag, library) to a route."""
    return _SCOPE_AGENTS.get(scope, "supervisor")


def _model_label(model: str | None) -> str:
    from ssu_agent.usage import PRICES

    name = str(model or "")
    return next((known for known in PRICES if name.startswith(known)), MODEL_OTHER)


def _tool_label(tool: str) -> str:
    """Bounded tool label: the first 64 well-formed names seen, the rest are "other"."""
    if tool in _seen_tools:
        return tool
    if len(_seen_tools) < _MAX_TOOL_LABELS and _TOOL_NAME_RE.fullmatch(tool or ""):
        _seen_tools.add(tool)
        return tool
    return TOOL_OTHER


# ── Recorders ─────────────────────────────────────────────────────────────────


def record_turn(route: str, outcome: str, duration: float | None) -> None:
    TURNS.labels(route, outcome).inc()
    if duration is not None:
        TURN_DURATION.labels(route, outcome).observe(duration)


def record_llm_call(message, default_model: str) -> None:
    """Count one finished call (an on_chat_model_end output) with its tokens and cost."""
    from ssu_agent.usage import TurnUsage

    meta = getattr(message, "usage_metadata", None)
    metadata = getattr(message, "response_metadata", None) or {}
    model = _model_label(metadata.get("model_name") or default_model)
    LLM_CALLS.labels(model, "ok").inc()
    if not meta:
        return
    call = TurnUsage()
    call.add_model_call(message, default_model)
    for kind, value in (
        ("input", call.input_tokens),
        ("output", call.output_tokens),
        ("cache_read", call.cache_read_tokens),
        ("cache_write", call.cache_write_tokens),
    ):
        if value:
            LLM_TOKENS.labels(model, kind).inc(value)
    LLM_COST.labels(model).inc(call.cost_microusd / 1_000_000)


def record_llm_failure(model: str | None, capacity: bool) -> None:
    LLM_CALLS.labels(_model_label(model), "capacity" if capacity else "error").inc()


def record_fallback_serve(scope: str, model: str | None) -> None:
    FALLBACK_SERVES.labels(agent_label(scope), _model_label(model)).inc()


def record_tool(tool: str, outcome: str) -> None:
    TOOL_CALLS.labels(_tool_label(tool), outcome).inc()


def record_mcp_error(error: BaseException) -> None:
    import httpx
    import httpx2
    from mcp.shared.exceptions import MCPError

    if isinstance(error, TimeoutError | httpx.TimeoutException | httpx2.TimeoutException):
        kind = "timeout"
    elif isinstance(error, httpx.TransportError | httpx2.TransportError):
        kind = "transport"
    elif isinstance(error, MCPError):
        kind = "protocol"
    else:
        kind = "other"
    MCP_ERRORS.labels(kind).inc()


def record_hitl(event: str) -> None:
    HITL.labels(event).inc()


def record_alert(scope: str, level: str, sent: bool) -> None:
    ALERTS.labels(scope, level, "sent" if sent else "failed").inc()


def record_store_failure(operation: str) -> None:
    STORE_FAILURES.labels(operation).inc()


def record_rejection(reason: str) -> None:
    REJECTIONS.labels(reason).inc()


def record_dropped(record: str, reason: str) -> None:
    RECORDS_DROPPED.labels(record, reason).inc()


def set_ledger_today(cost_usd: float, turns: int, active_users: int, users_at_cap: int) -> None:
    COST_TODAY.set(cost_usd)
    TURNS_TODAY.set(turns)
    ACTIVE_USERS_TODAY.set(active_users)
    USERS_AT_CAP_TODAY.set(users_at_cap)


def start_metrics_server():
    """Start the internal metrics listener; None when METRICS_PORT is 0."""
    if config.METRICS_PORT <= 0:
        logger.info("metrics listener disabled")
        return None
    server, _thread = start_http_server(config.METRICS_PORT, addr=config.METRICS_BIND_ADDRESS)
    logger.info("metrics listener on port %d", config.METRICS_PORT)
    return server


# ── JSON logs ─────────────────────────────────────────────────────────────────


@dataclass
class TurnTrace:
    """Route and outcome of the turn being streamed, read when it is recorded."""

    route: str = "none"
    outcome: str = "disconnected"  # stays so when the client leaves mid-turn
    tools: list[str] = field(default_factory=list)  # tools called, routing excluded
    answer: list[str] = field(default_factory=list)  # text frames sent to the client


turn_trace: contextvars.ContextVar[TurnTrace | None] = contextvars.ContextVar(
    "ssuagent_turn_trace", default=None
)

# Random per-turn correlation id (not derived from user identity), set by
# main._metered for the request task.
turn_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "ssuagent_turn_id", default=None
)


class JsonFormatter(logging.Formatter):
    """One JSON object per line: ts, level, logger, msg, and turn_id when set.

    A traceback is reduced to the exception type, like every log call in this
    service: exception text can carry tool arguments.
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        current = turn_id.get()
        if current:
            entry["turn_id"] = current
        if record.exc_info and record.exc_info[0] is not None:
            entry["exc_type"] = record.exc_info[0].__name__
        return json.dumps(entry, ensure_ascii=False)


def formatter() -> logging.Formatter:
    if config.LOG_FORMAT == "json":
        return JsonFormatter()
    return logging.Formatter("%(levelname)s:%(name)s:%(message)s")


_THREAD_PATH_RE = re.compile(r"(/agent/threads/)[^/?#\s\"]+")


class ThreadIdMask(logging.Filter):
    """Hide the thread id in uvicorn access lines (they leave the VM with the logs)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            path = _THREAD_PATH_RE.sub(r"\1{thread_id}", args[2])
            record.args = (*args[:2], path, *args[3:])
        return True


def apply_log_format(names: tuple[str, ...] = ("uvicorn", "uvicorn.error", "uvicorn.access")):
    """Give uvicorn's own handlers the same format, so every stdout line parses."""
    for name in names:
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(formatter())
