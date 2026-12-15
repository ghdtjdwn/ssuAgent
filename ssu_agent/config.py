import os

# Strip whitespace/CRLF from env vars — secrets copied on Windows can carry
# a trailing \r, which produces an illegal HTTP Authorization header and
# causes httpcore.LocalProtocolError on every request to Groq/OpenRouter.
SSUMCP_URL: str = os.getenv("SSUMCP_URL", "https://ssumcp.duckdns.org/mcp").strip()
GOOGLE_API_KEY: str = os.getenv("GOOGLE_API_KEY", "").strip()
GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-2.5-flash").strip()
GROQ_API_KEY: str = os.getenv("GROQ_API_KEY", "").strip()
GROQ_MODEL: str = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "").strip()
OPENROUTER_MODEL: str = os.getenv("OPENROUTER_MODEL", "openrouter/free").strip()
ANTHROPIC_API_KEY: str = os.getenv("ANTHROPIC_API_KEY", "").strip()
ANTHROPIC_MODEL: str = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5").strip()
# output_config.effort for ANTHROPIC_MODEL. Empty sends no effort (and no thinking
# setting), which models without effort support such as claude-haiku-4-5 require.
ANTHROPIC_EFFORT: str = os.getenv("ANTHROPIC_EFFORT", "low").strip().lower()
# Second Claude model tried after ANTHROPIC_MODEL with the same key, so an overload
# or rate limit on one model's capacity pool does not fail the turn. Empty disables.
ANTHROPIC_FALLBACK_MODEL: str = os.getenv("ANTHROPIC_FALLBACK_MODEL", "claude-sonnet-5-5").strip()

# Ordered, comma-separated provider sequence for the per-agent fallback loops
# (ADR 0027). Default is Claude only; "anthropic,groq,gemini,openrouter" restores
# the multi-provider chain. llm_factory rejects unknown names.
LLM_PROVIDERS: tuple[str, ...] = tuple(
    dict.fromkeys(
        name.strip().lower()
        for name in os.getenv("LLM_PROVIDERS", "anthropic").split(",")
        if name.strip()
    )
)
DATABASE_URL: str = os.getenv(
    "DATABASE_URL",
    "postgresql://ssuai:dev@localhost:5432/ssuai",
).strip()

# Commit the running image was built from. The Dockerfile sets it from the CI
# build-arg GIT_SHA; local runs and images built without the arg report
# "unknown". Exposed read-only on GET /health so a deploy can be verified
# against the GHCR sha-<commit> tag without host access.
BUILD_SHA: str = os.getenv("SSUAGENT_BUILD_SHA", "unknown").strip() or "unknown"

# CORS allow-list. Comma-separated origins; a lone "*" means allow all.
# Default "*" preserves the previous wide-open behavior until configured.
ALLOWED_ORIGINS: list[str] = [
    origin.strip()
    for origin in os.getenv("ALLOWED_ORIGINS", "*").strip().split(",")
    if origin.strip()
]

# API key gate for /agent endpoints. Local development may leave it empty while
# AGENT_API_KEY_REQUIRED is false. Production sets the required flag so a missing
# key fails startup instead of exposing caller-asserted principal fields.
AGENT_API_KEY: str = os.getenv("AGENT_API_KEY", "").strip()
AGENT_API_KEY_REQUIRED: bool = os.getenv("AGENT_API_KEY_REQUIRED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}
# /docs, /redoc and /openapi.json. Off unless set, so a deployed instance does not serve them.
AGENT_API_DOCS_ENABLED: bool = os.getenv("AGENT_API_DOCS_ENABLED", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}

# Per-IP inbound rate limit for /agent/* (slowapi syntax, e.g. "30/minute").
# Mirrors ssuMCP ADR 0061: these endpoints fan out to paid LLM providers, so an
# unauthenticated request flood is a cost-exhaustion / DoS vector.
AGENT_RATE_LIMIT: str = os.getenv("AGENT_RATE_LIMIT", "30/minute").strip()

# Upper bound for one streamed turn, below the web proxy's 60s cut. A turn still
# running then (for example a provider fallback re-running a slow tool loop) is
# cancelled and answered with the capacity message.
AGENT_TURN_DEADLINE_SECONDS: float = float(os.getenv("AGENT_TURN_DEADLINE_SECONDS", "50"))

# Request boundary limits. The byte cap is enforced before JSON decoding; the
# character cap remains a model-cost guard after decoding.
AGENT_MAX_REQUEST_BYTES: int = int(os.getenv("AGENT_MAX_REQUEST_BYTES", "32768"))
AGENT_MAX_MESSAGE_CHARS: int = int(os.getenv("AGENT_MAX_MESSAGE_CHARS", "8000"))

# Conversation data lifecycle. Cleanup removes at most one bounded batch per
# interval so it cannot monopolize the shared checkpointer pool.
AGENT_CONVERSATION_RETENTION_DAYS: int = int(os.getenv("AGENT_CONVERSATION_RETENTION_DAYS", "30"))
AGENT_RETENTION_CLEANUP_INTERVAL_SECONDS: int = int(
    os.getenv("AGENT_RETENTION_CLEANUP_INTERVAL_SECONDS", "3600")
)
AGENT_RETENTION_CLEANUP_BATCH_SIZE: int = int(
    os.getenv("AGENT_RETENTION_CLEANUP_BATCH_SIZE", "100")
)
# Chat access events and the conversation store (ADR 0030), in this database only.
ACCESS_EVENT_RETENTION_DAYS: int = int(os.getenv("ACCESS_EVENT_RETENTION_DAYS", "365"))
CHAT_LOG_RETENTION_DAYS: int = int(os.getenv("CHAT_LOG_RETENTION_DAYS", "365"))
AGENT_STORAGE_TIMEOUT_SECONDS: float = float(os.getenv("AGENT_STORAGE_TIMEOUT_SECONDS", "2"))

# Startup compatibility scrub for checkpoints written before request-scoped MCP
# capabilities. Work is chunked and fails closed if this total safety ceiling is
# insufficient, so old bearer values are never silently served.
AGENT_CAPABILITY_SCRUB_BATCH_SIZE: int = int(os.getenv("AGENT_CAPABILITY_SCRUB_BATCH_SIZE", "500"))
AGENT_CAPABILITY_SCRUB_MAX_ROWS: int = int(os.getenv("AGENT_CAPABILITY_SCRUB_MAX_ROWS", "100000"))

# psycopg AsyncConnectionPool ceiling. Every running turn uses it for owner checks, usage
# admission, checkpoint writes and records, so it must not be smaller than
# AGENT_MAX_CONCURRENT_TURNS (18): with 5, turns queued for a connection under load and the
# 2-second storage steps failed as SERVICE_BUSY. Connections open on demand (pool minimum 4).
AGENT_PG_POOL_MAX_SIZE: int = int(os.getenv("AGENT_PG_POOL_MAX_SIZE", "20"))


def _secret(name: str) -> str:
    """Read a secret from NAME or from the file named by NAME_FILE (compose secrets)."""
    path = os.getenv(f"{name}_FILE", "").strip()
    if path:
        with open(path, encoding="utf-8") as handle:
            return handle.read().strip()
    return os.getenv(name, "").strip()


# Login gate (ADR 0028). When true, /agent/* routes that run a model or expose a
# thread refuse a request without a proxy-supplied principal. Off by default.
AGENT_REQUIRE_PRINCIPAL: bool = os.getenv("AGENT_REQUIRE_PRINCIPAL", "false").strip().lower() in {
    "1",
    "true",
    "yes",
}

# Keyed pseudonym for a principal: the usage ledger ref and the thread owner digest.
# Student ids are 8 digits, so an unkeyed hash is reversible by enumeration.
USAGE_HMAC_KEY: str = _secret("USAGE_HMAC_KEY")

# Daily limits per Asia/Seoul calendar day, checked before a turn runs.
USAGE_USER_DAILY_USD: float = float(os.getenv("USAGE_USER_DAILY_USD", "0.50"))
USAGE_USER_DAILY_TURNS: int = int(os.getenv("USAGE_USER_DAILY_TURNS", "400"))
USAGE_GLOBAL_DAILY_USD: float = float(os.getenv("USAGE_GLOBAL_DAILY_USD", "10"))
# Heavy-use alert thresholds (one Discord message per user/level/day).
USAGE_ALERT_USER_USD: float = float(os.getenv("USAGE_ALERT_USER_USD", "0.15"))
USAGE_ALERT_USER_TURNS: int = int(os.getenv("USAGE_ALERT_USER_TURNS", "150"))
USAGE_ALERT_GLOBAL_USD: float = float(os.getenv("USAGE_ALERT_GLOBAL_USD", "3"))
USAGE_RETENTION_DAYS: int = int(os.getenv("USAGE_RETENTION_DAYS", "90"))
# Bounds on how far concurrent turns can pass a cap (ADR 0028): the cost one turn
# may reach before it is stopped, and turns running at once across the service,
# sized so all of them together pass the $10 daily stop by at most about $5
# (18 x $0.27 worst-case turn).
AGENT_MAX_CONCURRENT_TURNS: int = int(os.getenv("AGENT_MAX_CONCURRENT_TURNS", "18"))
AGENT_TURN_MAX_USD: float = float(os.getenv("AGENT_TURN_MAX_USD", "0.15"))
# Usage alert destination. Never logged; empty disables alerts.
DISCORD_WEBHOOK_URL: str = _secret("DISCORD_WEBHOOK_URL")

# Prometheus metrics on a separate, container-internal listener (ADR 0029). Never
# served by the public app; 0 disables it. Bind 0.0.0.0 so a collector on the same
# Docker network can scrape it; the port is not published.
METRICS_PORT: int = int(os.getenv("METRICS_PORT", "9464"))
METRICS_BIND_ADDRESS: str = os.getenv("METRICS_BIND_ADDRESS", "0.0.0.0").strip()
# "json" (one object per line, the production default) or "text".
LOG_FORMAT: str = os.getenv("LOG_FORMAT", "json").strip().lower()
