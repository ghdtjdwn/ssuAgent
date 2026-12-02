# ssuAgent

[![CI](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/ci.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/ci.yml)
[![Security](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/security.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/security.yml)
[![CodeQL](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/codeql.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/codeql.yml)

[한국어](README.md) · **English**

A FastAPI/LangGraph orchestration service that routes ssuAI requests to domain-specific MCP tools
and manages conversation state, SSE streams, and user-approval flows.

[Live chat](https://ssuai.vercel.app/chat) ·
[Documentation map](docs/README.md)

## Role in the platform

| Service | Responsibility | Repository |
| --- | --- | --- |
| ssuAI | User interface, same-origin BFF, authentication state, and SSE/HITL UX | [ghdtjdwn/ssuAI](https://github.com/ghdtjdwn/ssuAI) |
| **ssuAgent** | **Intent routing, tool composition, conversation checkpoints, and HITL orchestration** | This repository |
| ssuMCP | Campus domain logic, MCP/REST contracts, authentication, and state changes | [ghdtjdwn/ssuMCP](https://github.com/ghdtjdwn/ssuMCP) |
| ssu-ai-service | Isolated embedding-request gateway | [ghdtjdwn/ssu-ai-service](https://github.com/ghdtjdwn/ssu-ai-service) |

This service never calls university systems directly. It consumes domain capabilities only through
MCP. The ssuAI BFF verifies browser authentication and forwards only the minimum principal and MCP
session context.

## Architecture

![ssuAgent orchestration architecture showing trust boundaries, LangGraph routing, checkpoints, MCP, and LLM fallback](docs/assets/architecture.svg)

```text
browser
  → ssuAI same-origin agent proxy
  → FastAPI stream/resume boundary
  → LangGraph supervisor
  → academic · library · LMS specialist
  → ssuMCP tools over Streamable HTTP
```

- The supervisor routes the current user turn to a domain specialist. At startup the service lists
  ssuMCP's tools and splits them by domain; each specialist uses only its domain's tools.
- A LangGraph PostgreSQL checkpointer persists conversations and interrupts. An HMAC digest of the
  verified principal (SHA-256 when `USAGE_HMAC_KEY` is unset) is bound to `thread_id`, preventing another user from reading, resuming, or deleting it. The
  live MCP bearer capability stays in request context and is not checkpointed. An answer built from
  grades or academic records is checkpointed only as a stand-in sentence.
- The LMS specialist reads lecture materials, assignment descriptions, course announcements, and
  syllabi through ssuMCP's read tools, at most three body reads per question and one at a time.
- Routing tools (`transfer_to_*`) are `return_direct`, so a routed turn calls the supervisor model
  once. Supervisor and sub-agent requests carry the current Korean time after the cached prompt.
- Library writes interrupt after `prepare_*` and resume with `confirm_action` only after explicit
  approval in ssuAI.
- The default LLM is Claude only: `claude-haiku-5-5` (effort `low`) answers, and when it is
  rate-limited, overloaded, or down, `claude-sonnet-5-5` takes over with the same key.
  `LLM_PROVIDERS=anthropic,groq,gemini,openrouter` appends Groq, Gemini, and OpenRouter
  ([ADR 0027](docs/adr/0027-claude-only-provider-selection.md)). Each agent's manual `bind_tools` loop
  controls provider-specific tool-call differences and fallback. A turn ends within a 50-second
  deadline and a $0.15 cost ceiling; past either, its graph run is cancelled. Groq uses
  `ChatGroq` instead of the generic `ChatOpenAI` wrapper for tool-call content compatibility.
  Pricing, model availability, and organization quotas are external runtime constraints; this order
  does not claim a cost or accuracy advantage.

See the [architecture document](docs/architecture.md) for request, trust, and state boundaries and
the current single-replica constraint.

## What flows through the stream

`/agent/stream` is SSE: a sequence of `data: {json}` lines. A request that needs approval, such as a
library seat reservation, pauses the stream at `interrupt`; ssuAI sends the user's decision to
`/agent/resume` and the conversation continues on the same `thread_id`. The event names and order
below are the contract fixed by the [stream contract tests](tests/test_stream_interrupt.py).

```text
POST /agent/stream   {"message": "B-007 예약해줘", "thread_id": "…", "library_connected": true}
  data: {"type": "handoff",   "agent": "library", …}
  data: {"type": "interrupt", "data": {"action_id": 314, …}}
  (stream ends without done — waiting for the user's decision)

POST /agent/resume   {"thread_id": "…", "approved": true, "action_id": 314}
  data: {"type": "text",      "content": "…"}
  data: {"type": "done"}
```

- The resume stream emits no fresh `handoff` and no second `interrupt`; it ends with `done`.
- Denial (`approved: false`) never calls `confirm_action`; it streams a cancellation `text` and `done`.
- If graph execution fails, a fixed `error` event is sent instead of the exception text.
- A turn that is not run, or is stopped, ends with `{"type": "error", "code": …, "message": …}` and
  `done`. The codes are `USAGE_LIMIT` (user or service daily cap), `TURN_IN_PROGRESS` (the same user's
  previous turn is still running), `SERVICE_BUSY` (concurrent-turn bound or slow storage), and
  `TURN_BUDGET` (per-turn cost ceiling).
- `/agent/resume` on a thread with no pending approval returns `409 {"detail": "no_pending_action"}`.

## Login and usage limits

The chat runs on the operator's Anthropic key, so usage is recorded and capped per user
([ADR 0028](docs/adr/0028-usage-ledger-limits-and-login-gate.md), Korean).

- With `AGENT_REQUIRE_PRINCIPAL=true`, `/agent/*` requests without a principal verified by the ssuAI
  proxy get `401 login_required`. It is off in the code default and on in production, so only users
  signed in with u-SAINT can chat.
- Every turn's tokens and estimated cost go to `agent_usage_daily` per Korean calendar day. Users
  are recorded only as an HMAC pseudonym (`user_ref`); student ids, messages, and tool arguments are
  not stored. Rows are kept 90 days.
- A new turn is counted atomically at admission and judged against the caps.
  - Default caps: $0.50 or 400 turns per user, $10 for the service.
  - One running turn per user (or anonymous caller).
  - 18 concurrent turns overall.
  - A user cap is therefore passed by at most one turn, and the service cap by about $4.9.
- Discord alerts fire at $0.15 / 150 turns per user, $3 for the service, and at each cap.
- Operators run `python -m ssu_agent.usage top | show u:<ref> | whois | test-alert` in the container.
  `whois` reads the student id without echoing it and prints only the ref.

## Stored data

See [ADR 0030](docs/adr/0030-access-events-conversation-store-and-academic-redaction.md) and
[stored data](docs/privacy.md) (both Korean). The privacy notice shown to users is at
[ssuai.vercel.app/privacy](https://ssuai.vercel.app/privacy).

- **Access events (1 year)**: one per turn and resume.
  - stdout gets a `{"kind":"access",…}` line with only the pseudonym `u:<ref>`. Only this line leaves
    the VM, through the log collector.
  - `agent_access_events` gets a row that includes the student id.
  - Both carry route, outcome, duration, tokens, cost, and the country and city sent by the web proxy.
- **Questions and answers (1 year)**: one `agent_conversations` row per admitted turn. A turn that
  called a u-SAINT or LMS lookup tool (`ssu_agent/privacy.py`) keeps only time, route, tool
  names, and outcome, without text.
- **Not stored**: u-SAINT and LMS lookup results, school-system passwords and sessions, IP
  addresses. The question of such a turn stays only in the 30-day conversation context.
- Access and deletion: `python -m ssu_agent.usage person [--show-text]`, `forget [--apply]` (dry run
  by default).

## Engineering evidence

| Problem | Implementation and verification |
| --- | --- |
| Another user resuming an existing conversation | Stable principal hash and thread-owner binding — [ADR 0010](docs/adr/0010-agent-thread-ownership-binding.md) · [security tests](tests/test_main_security.py) |
| Long-lived checkpoints retaining capabilities or personal data | Request-scoped capabilities, ownership-checked deletion, and bounded 30-day retention — [ADR 0023](docs/adr/0023-conversation-lifecycle-and-edge-identity.md) |
| Proxy egress sharing a single rate-limit bucket | Verified BFF-signed principal/IP pseudonym selects a per-user bucket — [edge tests](tests/test_main_security.py) |
| Broken resume semantics after stream reconnect or interrupt | Stable thread and explicit `resume` event ordering — [stream contract tests](tests/test_stream_interrupt.py) |
| A clear LMS export timing out in another LLM turn | Conservative direct routing and deterministic link generation — [ADR 0022](docs/adr/0022-deterministic-lms-export-download.md) · [LMS tests](tests/test_lms_agent.py) |
| Provider-specific tool-call formats and cascading failures | Configuration-driven provider sequence, an in-Claude fallback model, and agent-local fallback — [factory tests](tests/test_llm_factory.py) · [ADR 0027](docs/adr/0027-claude-only-provider-selection.md) |
| Runaway spend on a personal API key | Atomic admission counting, one turn per caller, per-turn cost ceiling, daily caps and alerts — [ADR 0028](docs/adr/0028-usage-ledger-limits-and-login-gate.md) · [usage tests](tests/test_usage.py) |
| No view of usage, errors, or latency | Internal-only metrics listener and JSON logs — [ADR 0029](docs/adr/0029-internal-metrics-and-json-logs.md) · [observability tests](tests/test_observability.py) |
| Keeping the privacy notice's retention and no-storage promises in code | Access events as a pseudonymous stdout line and a student-id DB row, no text for academic-record turns, a stand-in in checkpoints, and a test against ssuMCP's tool inventory — [ADR 0030](docs/adr/0030-access-events-conversation-store-and-academic-redaction.md) · [privacy tests](tests/test_privacy.py) |
| Handoffs duplicating answers or choosing the wrong tool | Routing and safety evaluation sets — [routing eval](tests/test_eval_routing.py) · [safety eval](tests/test_eval_safety.py) |
| Deployment of an unverified image | ARM64 image publication follows Ruff, formatting, and pytest; pull requests also run `import ssu_agent.main` inside the built image — [CI workflow](.github/workflows/ci.yml) · [deployment guide](docs/deploy.md) |
| Static security regressions and stale dependencies | CodeQL v4 Python analysis — [CodeQL](.github/workflows/codeql.yml) |

The main stack is Python 3.12, FastAPI, LangGraph, LangChain, PostgreSQL checkpointer, MCP
Streamable HTTP, SSE, uv, Ruff, pytest, Docker, and Docker Compose.

## Local development and verification

PostgreSQL and `ANTHROPIC_API_KEY` are required; to use another provider, list it in
`LLM_PROVIDERS` and set its key. Keep real values in `.env` and never commit them.

```bash
git clone https://github.com/ghdtjdwn/ssuAgent.git
cd ssuAgent
cp .env.example .env
set -a && source .env && set +a

uv sync --extra dev
uv run uvicorn ssu_agent.main:app --host 0.0.0.0 --port 8000
```

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest                     # 490 passed, 28 skipped as of 2026-12-02
# including PostgreSQL integration tests (disposable database): 518 passed
SSUAGENT_TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/ssuagent_test uv run pytest
uv run pytest tests/test_eval_routing.py
```

The live eval scores 35 questions through the real graph, Claude, and ssuMCP's tools. It is a separate,
billed run and does nothing without a key. Three LMS questions run only when a signed-in user's MCP
session file is given (`--mcp-session-file`).

```bash
ANTHROPIC_API_KEY=... uv run python evals/live_eval.py --model claude-haiku-5-5 --effort low
```

See the [configuration guide](docs/configuration.md) for each variable's security meaning and the
difference between local and production settings.

The versioned routing corpus contains nine prompts: six domain handoffs and
three direct answers, classified against four failure types. The test uses a fake chat model while
executing the real routing tools, markers, parser, and graph destinations after tool selection. It
is not a live-model tool-selection accuracy result. See [`evals/README.md`](evals/README.md) for the
evidence boundary and the live-eval results.

## Deployment and operations

Production is a Docker Compose service on a single ARM64 VM. It moved off k3s + ArgoCD on 2026-10-15;
the reasons and trade-offs are in [ADR 0024](docs/adr/0024-single-vm-compose-timer-deploy.md) (Korean).

```text
main merge → CI (Ruff, pytest) → ARM64 image → ghcr.io/ghdtjdwn/ssuagent:sha-<commit>
  → host timer (every 15 min) detects the new sha tag → digest-pinned pull → compose up -d --wait
  → public /ready returns 200 → on failure, revert to the previous image
```

- The host holds no GitHub or registry credentials and pulls public images only. The Compose
  definition and env live in a private infrastructure repository.
- `GET /health` → `{"status":"UP","version":"0.2.0","build_sha":"<commit>"}`: process liveness plus the
  running commit. `GET /ready`: bounded PostgreSQL pool and checkpointer probe (the success criterion of
  the automatic rollout). `GET /healthz/deep`: upstream MCP diagnostics.
- Metrics are served only by a separate listener on `:9464/metrics`, never through the public port or
  the reverse proxy. They cover turn counts and latency, model calls, tokens and estimated cost, tool
  outcomes, HITL, alerts, dropped records, and today's ledger values.
- A collector inside the compose network (Grafana Alloy) ships the metrics and stdout logs to Grafana
  Cloud. Log lines carry no student id, message, or tool argument; users appear only as `u:<ref>`.
- Logs are one JSON object per line (`ts`, `level`, `logger`, `msg`, `turn_id`); `LOG_FORMAT=text`
  switches back to text. Access-event lines start with `{"kind":"access","v":1,` instead.
- The [deployment guide](docs/deploy.md) (Korean) lists what to check when a deploy did not land.

## Documentation

- [Documentation map](docs/README.md)
- [Architecture and trust boundaries](docs/architecture.md) (Korean)
- [Configuration and environment variables](docs/configuration.md) (Korean)
- [Stored data and retention](docs/privacy.md) (Korean)
- [Docker Compose deployment and operational verification](docs/deploy.md) (Korean)
- [Operational incident records](docs/troubleshooting.md) (Korean)
- [ADR index](docs/adr/README.md) (Korean)

## Scope and limitations

- This is an unofficial project operated alongside the ssuAI suite; university data is handled only
  through ssuMCP.
- Production currently runs one replica; inbound rate limiting and concurrent-turn slots are
  process-local. Signed client
  identities provide correct per-user buckets within that process; scale-out still needs a shared store.
- CI stream/HITL unit tests use `MemorySaver`; the current gate does not include a container-backed
  restart-and-resume test against real PostgreSQL.
- Usage cost is an estimate from the price table; the Anthropic Console is the billing source of truth.
- The service depends on LLM providers and university systems. On tool failure, it reports the
  limitation or required connection instead of guessing.
- Production `/agent/*` endpoints require a server-to-server API key. Public users access them
  through ssuAI.

## License

[MIT](LICENSE)
