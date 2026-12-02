# ssuAgent

[![CI](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/ci.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/ci.yml)
[![Security](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/security.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/security.yml)
[![CodeQL](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/codeql.yml/badge.svg)](https://github.com/ghdtjdwn/ssuAgent/actions/workflows/codeql.yml)

**한국어** · [English](README.en.md)

ssuAI의 자연어 요청을 도메인별 MCP 도구로 라우팅하고, 대화 상태·SSE 스트림·사용자 승인 흐름을
관리하는 FastAPI/LangGraph 오케스트레이션 서비스다.

[라이브 챗봇](https://ssuai.vercel.app/chat) ·
[문서 지도](docs/README.md)

## 플랫폼에서 맡는 역할

| 서비스 | 책임 | 저장소 |
| --- | --- | --- |
| ssuAI | 사용자 화면, same-origin BFF, 인증 상태와 SSE/HITL UX | [ghdtjdwn/ssuAI](https://github.com/ghdtjdwn/ssuAI) |
| **ssuAgent** | **의도 라우팅, 도구 조합, 대화 checkpoint, HITL 오케스트레이션** | 현재 저장소 |
| ssuMCP | 캠퍼스 도메인 로직, MCP/REST 계약, 인증과 상태 변경 | [ghdtjdwn/ssuMCP](https://github.com/ghdtjdwn/ssuMCP) |
| ssu-ai-service | 격리된 임베딩 요청 게이트웨이 | [ghdtjdwn/ssu-ai-service](https://github.com/ghdtjdwn/ssu-ai-service) |

이 서비스는 학교 시스템을 직접 호출하지 않는다. 도메인 기능은 MCP로만 소비하며, 브라우저 인증은
ssuAI BFF가 검증한 뒤 최소한의 principal과 MCP session context만 전달한다.

## 아키텍처

![ssuAgent 오케스트레이션 아키텍처 — 신뢰 경계, LangGraph 라우팅, 체크포인트, MCP와 LLM 폴백](docs/assets/architecture.svg)

```text
browser
  → ssuAI same-origin agent proxy
  → FastAPI stream/resume boundary
  → LangGraph supervisor
  → academic · library · LMS specialist
  → ssuMCP tools over Streamable HTTP
```

- Supervisor는 현재 사용자 turn을 도메인 specialist로 라우팅한다. startup에 ssuMCP의 도구 목록을 받아
  도메인별로 나누며, 각 specialist는 자기 도메인 도구만 쓴다.
- LangGraph PostgreSQL checkpointer가 대화와 interrupt 상태를 저장한다. 검증된 principal의 HMAC
  digest(`USAGE_HMAC_KEY`가 없으면 SHA-256)와 `thread_id`를 결합해 다른 사용자의 checkpoint
  읽기·resume·삭제를 차단한다. MCP bearer capability는
  요청 실행 context에만 두고 checkpoint에는 저장하지 않는다. 성적·학사 정보로 만든 답변도
  checkpoint에는 대체 문장으로만 남는다.
- LMS specialist는 강의자료·과제 설명·과목 공지·강의계획서 본문을 ssuMCP의 읽기 도구로 읽는다. 본문
  읽기는 질문당 3번까지, 한 번에 하나씩이다.
- routing 도구(`transfer_to_*`)는 `return_direct`라서 routing된 turn의 supervisor 모델 호출은 한 번이다.
  supervisor와 하위 agent의 요청에는 캐시되는 prompt 뒤에 현재 한국 시각이 붙는다.
- 도서관 write는 `prepare_*` 결과에서 graph를 interrupt하고, ssuAI의 명시적 승인 이후에만
  `confirm_action`으로 재개한다.
- 기본 LLM은 Claude만 쓴다. `claude-haiku-5-5`(effort `low`)가 답하고, 한도·과부하·장애로 실패하면
  같은 키의 `claude-sonnet-5-5`가 이어받는다. `LLM_PROVIDERS=anthropic,groq,gemini,openrouter`로 바꾸면
  Groq·Gemini·OpenRouter가 그 뒤에 붙는다([ADR 0027](docs/adr/0027-claude-only-provider-selection.md)).
  각 agent의 수동 `bind_tools` loop가 provider별 tool-call 차이와 fallback을 통제한다. 한 turn은
  50초 deadline과 0.15달러 비용 상한 안에서 끝나며, 넘으면 graph 실행을 취소한다. Groq는 tool-call turn의
  content 호환성 때문에 범용 `ChatOpenAI` 대신 `ChatGroq`를 사용한다. 가격·모델 제공 여부·조직별
  한도는 외부 runtime constraint이며, 이 순서는 비용이나 정확도 우위를 뜻하지 않는다.

요청·신뢰·상태 경계와 현재 단일 replica 제약은 [아키텍처 문서](docs/architecture.md)에 정리했다.

## 스트림에서 흐르는 것

`/agent/stream`은 `data: {json}` 줄이 이어지는 SSE다. 도서관 좌석 예약처럼 승인이 필요한 요청은
`interrupt`에서 스트림을 멈추고, ssuAI가 사용자 결정을 `/agent/resume`으로 보내면 같은 `thread_id`에서
이어진다. 아래 이벤트 이름과 순서는 [stream contract tests](tests/test_stream_interrupt.py)가 고정하는
계약이다.

```text
POST /agent/stream   {"message": "B-007 예약해줘", "thread_id": "…", "library_connected": true}
  data: {"type": "handoff",   "agent": "library", …}
  data: {"type": "interrupt", "data": {"action_id": 314, …}}
  (스트림 종료 — done 없음, 사용자 승인 대기)

POST /agent/resume   {"thread_id": "…", "approved": true, "action_id": 314}
  data: {"type": "text",      "content": "…"}
  data: {"type": "done"}
```

- resume 스트림은 새 `handoff`나 두 번째 `interrupt`를 내지 않고 `done`으로 끝난다.
- 거부(`approved: false`)는 `confirm_action`을 호출하지 않고 취소 안내 `text`와 `done`만 보낸다.
- graph 실행이 실패하면 예외 문자열을 반사하지 않는 고정 `error` 이벤트를 보낸다.
- turn을 실행하지 않거나 중간에 멈추면 `{"type": "error", "code": …, "message": …}` 다음에 `done`을
  보낸다. code는 `USAGE_LIMIT`(사용자 또는 서비스 일일 한도), `TURN_IN_PROGRESS`(같은 사용자의 이전
  turn이 진행 중), `SERVICE_BUSY`(동시 turn 상한 또는 저장소 지연), `TURN_BUDGET`(turn 비용 상한)이다.
- 대기 중인 승인이 없는 thread의 `/agent/resume`은 `409 {"detail": "no_pending_action"}`이다.

## 로그인과 사용량 한도

채팅은 운영자의 Anthropic 키로 돌아가므로 사용자별로 기록하고 제한한다
([ADR 0028](docs/adr/0028-usage-ledger-limits-and-login-gate.md)).

- `AGENT_REQUIRE_PRINCIPAL=true`면 ssuAI 프록시가 검증한 principal이 없는 `/agent/*` 요청을
  `401 login_required`로 거절한다. 코드 기본값은 꺼져 있고, 운영에서는 켜져 있어 u-SAINT로 로그인한
  사용자만 채팅한다.
- 모든 turn의 token과 추정 비용을 한국 날짜별로 `agent_usage_daily`에 쌓는다. 사용자는 HMAC 가명
  `user_ref`로만 기록하며 학번·메시지·도구 인자는 저장하지 않는다. 보존 기간은 90일이다.
- 새 turn은 입장할 때 원자적으로 세고 한도를 판정한다.
  - 기본 한도: 사용자 0.50달러 또는 400 turn, 서비스 10달러
  - 사용자(또는 비로그인 호출자)당 실행 중인 turn은 하나다.
  - 서비스 전체 동시 turn은 18개다.
  - 그래서 사용자 한도는 turn 하나만큼, 서비스 한도는 약 4.9달러까지만 넘을 수 있다.
- 사용자 0.15달러·150 turn, 서비스 3달러, 그리고 각 한도에 닿으면 Discord로 알린다.
- 운영자는 컨테이너에서 `python -m ssu_agent.usage top | show u:<ref> | whois | test-alert`로 사용량을
  확인한다. `whois`는 학번을 화면에 표시하지 않고 입력받아 ref만 계산한다.

## 저장하는 데이터

[ADR 0030](docs/adr/0030-access-events-conversation-store-and-academic-redaction.md)과
[저장하는 데이터 문서](docs/privacy.md)가 기준이다. 이용자에게 공개한 처리방침은
[ssuai.vercel.app/privacy](https://ssuai.vercel.app/privacy)에 있다.

- **접속 기록(1년)**: turn과 resume마다 한 건씩 남긴다.
  - stdout에는 가명 `u:<ref>`만 담은 `{"kind":"access",…}` 줄을 쓴다. 이 줄만 수집기를 거쳐 VM 밖으로
    나간다.
  - `agent_access_events`에는 학번을 포함한 행을 쓴다.
  - 담는 값은 route, 결과, 처리 시간, token, 비용, 웹 proxy가 보낸 국가·도시다.
- **질문과 답변(1년)**: 입장한 turn마다 `agent_conversations`에 남긴다. u-SAINT·LMS 조회 도구
  (`ssu_agent/privacy.py`)를 부른 turn은 본문 없이 시각, route, 도구 이름, 결과만 남긴다.
- **저장하지 않는 것**: u-SAINT·LMS 조회 결과, 학교 시스템 비밀번호와 세션, IP 주소. 조회 turn의 질문 문장은
  30일 대화 맥락에만 남는다.
- 열람과 삭제: `python -m ssu_agent.usage person [--show-text]`, `forget [--apply]`(기본 dry run).

## 엔지니어링 근거

| 문제 | 구현과 검증 근거 |
| --- | --- |
| 다른 사용자가 기존 대화를 resume할 위험 | stable principal hash와 thread owner binding — [ADR 0010](docs/adr/0010-agent-thread-ownership-binding.md) · [security tests](tests/test_main_security.py) |
| 장기 checkpoint의 capability·개인 데이터 노출 | request-scoped MCP capability, 소유권 검증 삭제 API, 30일 bounded retention — [ADR 0023](docs/adr/0023-conversation-lifecycle-and-edge-identity.md) |
| proxy egress가 하나의 rate-limit bucket을 공유하는 문제 | BFF가 서명한 principal/IP pseudonym을 검증해 사용자별 bucket 선택 — [edge tests](tests/test_main_security.py) |
| stream 재연결 또는 interrupt 뒤 resume 계약 오류 | stable thread와 명시적 `resume` event ordering — [stream contract tests](tests/test_stream_interrupt.py) |
| 명확한 LMS export가 추가 LLM turn에서 timeout되는 문제 | 보수적 직접 라우팅과 결정적 링크 생성 — [ADR 0022](docs/adr/0022-deterministic-lms-export-download.md) · [LMS tests](tests/test_lms_agent.py) |
| provider별 tool-call 형식 차이와 장애 전파 | 설정 기반 provider sequence, Claude 대체 모델, agent-local fallback — [factory tests](tests/test_llm_factory.py) · [ADR 0027](docs/adr/0027-claude-only-provider-selection.md) |
| 개인 API 키의 비용 폭주 | 입장 시 원자적 turn 계수, 호출자당 1 turn, turn 비용 상한, 일일 한도와 알림 — [ADR 0028](docs/adr/0028-usage-ledger-limits-and-login-gate.md) · [usage tests](tests/test_usage.py) |
| 사용량·오류·지연을 볼 수 없는 운영 | 내부 전용 metrics listener와 JSON 로그 — [ADR 0029](docs/adr/0029-internal-metrics-and-json-logs.md) · [observability tests](tests/test_observability.py) |
| 처리방침의 보관·비저장 약속을 코드가 지키는지 | 가명 stdout 줄과 학번 DB 행의 접속 기록, 학사 정보 turn의 본문 제외와 checkpoint 대체 문장, ssuMCP 도구 목록 대조 테스트 — [ADR 0030](docs/adr/0030-access-events-conversation-store-and-academic-redaction.md) · [privacy tests](tests/test_privacy.py) |
| handoff가 답변을 중복하거나 잘못된 도구를 고르는 문제 | routing/safety 평가 세트 — [routing eval](tests/test_eval_routing.py) · [safety eval](tests/test_eval_safety.py) |
| 검증되지 않은 이미지의 자동 배포 | Ruff·format·pytest 뒤 ARM64 image publish, PR에서는 빌드한 이미지 안에서 `import ssu_agent.main` smoke 실행 — [CI workflow](.github/workflows/ci.yml) · [deployment guide](docs/deploy.md) |
| 정적 보안 회귀와 stale dependency | CodeQL v4 Python 분석 — [CodeQL](.github/workflows/codeql.yml) |

주요 스택은 Python 3.12, FastAPI, LangGraph, LangChain, PostgreSQL checkpointer, MCP Streamable
HTTP, SSE, uv, Ruff, pytest, Docker와 Docker Compose다.

## 로컬 실행과 검증

PostgreSQL과 `ANTHROPIC_API_KEY`가 필요하다. 다른 provider를 쓰려면 `LLM_PROVIDERS`에 넣고 그 키를
설정한다. 실제 값은 `.env`에만 두고 커밋하지 않는다.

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
uv run pytest                     # 2026-12-02 기준 490 passed, 28 skipped
# PostgreSQL 통합 테스트까지(일회용 DB): 518 passed
SSUAGENT_TEST_DATABASE_URL=postgresql://user:pass@localhost:5432/ssuagent_test uv run pytest
uv run pytest tests/test_eval_routing.py
```

실제 graph와 Claude, ssuMCP 도구로 질문 35개를 채점하는 live eval은 과금되는 별도 실행이다. 키가 없으면
실행하지 않는다. 그중 LMS 질문 3개는 로그인한 사용자의 MCP session 파일(`--mcp-session-file`)을 줄 때만
돈다.

```bash
ANTHROPIC_API_KEY=... uv run python evals/live_eval.py --model claude-haiku-5-5 --effort low
```

환경 변수의 보안 의미와 운영 차이는 [설정 문서](docs/configuration.md)에 있다.

Supervisor 라우팅 계약은 `evals/routing_contract.v1.json`의 버전 고정 corpus로 검증한다. corpus는
9개 질의(도메인 라우팅 6, 직접 응답 3)와 네 가지 실패 유형을 포함한다. 테스트는 fake chat model이
도구를 선택한 뒤의 실제 라우팅 도구, marker parser, graph 목적지를 확인하며 외부 LLM을 호출하지
않는다. 따라서 결과는 live-model 도구 선택 정확도가 아니라 결정론적 후속 라우팅 계약의 회귀 근거다.
경계와 재현 방법, live eval 결과는 [`evals/README.md`](evals/README.md)에 기록했다.

## 배포와 운영

production은 단일 ARM64 VM의 Docker Compose service다. 2026-10-15에 k3s + ArgoCD에서 옮겼으며 이유와
trade-off는 [ADR 0024](docs/adr/0024-single-vm-compose-timer-deploy.md)에 있다.

```text
main merge → CI (Ruff·pytest) → ARM64 image → ghcr.io/ghdtjdwn/ssuagent:sha-<commit>
  → 호스트 timer(15분)가 새 sha tag 감지 → digest 고정 pull → compose up -d --wait
  → 공개 /ready 200 확인 → 실패 시 이전 image로 복귀
```

- 호스트는 GitHub·registry 자격증명 없이 공개 image만 당긴다. Compose 정의와 env는 비공개 인프라
  저장소에서 관리한다.
- `GET /health` → `{"status":"UP","version":"0.2.0","build_sha":"<commit>"}`: process liveness와 실행 중인
  commit. `GET /ready`: PostgreSQL pool과 checkpointer를 bounded query로 확인(자동 반영의 성공 기준).
  `GET /healthz/deep`: upstream MCP 진단.
- metrics는 별도 listener `:9464/metrics`에서만 제공한다. 공개 port와 reverse proxy로는 노출되지 않는다.
  턴 수와 지연, 모델 호출·token·추정 비용, 도구 호출 결과, HITL, 알림, 기록 누락, 오늘의 원장 값을 담는다.
- compose network 안의 수집기(Grafana Alloy)가 metrics와 stdout 로그를 Grafana Cloud로 보낸다. 로그 줄에는
  학번·메시지·도구 인자가 없고, 사용자는 가명 `u:<ref>`로만 나타난다.
- 로그는 한 줄에 JSON 하나(`ts`, `level`, `logger`, `msg`, `turn_id`)다. `LOG_FORMAT=text`로 바꿀 수 있다.
  접속 기록 줄은 이와 별도로 `{"kind":"access","v":1,`로 시작한다.
- 배포가 반영되지 않았을 때의 확인 순서는 [배포 문서](docs/deploy.md)에 있다.

## 문서

- [문서 지도](docs/README.md)
- [아키텍처와 신뢰 경계](docs/architecture.md)
- [설정과 환경 변수](docs/configuration.md)
- [저장하는 데이터와 보존 기간](docs/privacy.md)
- [Docker Compose 배포와 운영 검증](docs/deploy.md)
- [운영 장애 기록](docs/troubleshooting.md)
- [ADR 색인](docs/adr/README.md)

## 범위와 제약

- ssuAI 스위트와 함께 운영하는 비공식 프로젝트이며, 학교 시스템 데이터는 ssuMCP를 거쳐서만 다룬다.
- 현재 production은 단일 replica이고 inbound rate limit과 동시 turn 자리는 process-local이다. scale-out 전에 shared
  limiter가 필요하다. 서명된 identity는 현재 process 안에서 사용자를 정확히 나누지만 replica 간 counter를
  공유하지 않는다.
- CI의 stream/HITL 단위 테스트는 `MemorySaver`를 사용한다. 실제 PostgreSQL을 재시작한 뒤 resume하는
  container integration test는 현재 gate에 포함되지 않는다.
- 사용량 비용은 요금표 기반 추정치이며 청구 기준은 Anthropic Console이다.
- LLM과 학교 시스템의 가용성에 의존한다. 도구 실패 시 응답을 추측하지 않고 제한이나 연결 필요 상태를
  반환한다.
- 직접 `/agent/*` 호출은 운영에서 server-to-server API key가 필요하며, 공개 사용자는 ssuAI를 통해
  접근한다.

## 라이선스

[MIT](LICENSE)
