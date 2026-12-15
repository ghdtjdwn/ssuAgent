# ssuAgent 설정

로컬 예시는 [`.env.example`](../.env.example)에 있다. 실제 API key, database password, agent shared
key는 `.env`나 배포 호스트의 env file에만 두고 저장소에 커밋하지 않는다.

## 필수 설정

| 변수 | 로컬 기본값 | 역할 |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql://ssuai:dev@localhost:5432/ssuai` | LangGraph checkpoint와 thread owner 저장소 |
| `SSUMCP_URL` | `https://ssumcp.duckdns.org/mcp` | upstream MCP endpoint |
| `LLM_PROVIDERS` | `anthropic` | 요청마다 순서대로 시도할 LLM provider 목록(쉼표 구분) |
| LLM provider key | 없음 | `LLM_PROVIDERS`에 넣은 provider의 키. 기본값에서는 `ANTHROPIC_API_KEY` |

`LLM_PROVIDERS`의 이름은 `anthropic`, `groq`, `gemini`, `openrouter`이고 적은 순서가 fallback
순서다. `anthropic`은 `ANTHROPIC_MODEL`과 그 뒤의 `ANTHROPIC_FALLBACK_MODEL` 두 모델로 펼쳐진다. 기본값은
Claude만 쓴다. `anthropic,groq,gemini,openrouter`로 바꾸면 Groq·Gemini·OpenRouter가 이전과 같은 설정으로
같은 순서에 붙는다. Anthropic 항목을 이전에 가깝게 하려면 `ANTHROPIC_MODEL=claude-haiku-4-5`, `ANTHROPIC_EFFORT=`,
`ANTHROPIC_FALLBACK_MODEL=`도 둔다. 그래도 다음 항목은 이전과 다르다
([ADR 0027](adr/0027-claude-only-provider-selection.md)).

- `max_tokens` 4096
- SDK 재시도 0회
- httpx timeout 10초
- prompt caching
- thinking block 제거

Claude 요청은 SDK 재시도 없이 실패를 바로 다음 모델에 넘긴다. 10초 timeout은 연결과 streaming chunk 사이
대기에만 걸리며, 응답 전체나 fallback이 다시 실행하는 도구 시간은 제한하지 않는다. 턴 전체의 상한은
`AGENT_TURN_DEADLINE_SECONDS`다.

`LLM_PROVIDERS`의 모르는 이름은 startup에서 `ValueError`로 실패하고, 중복된 이름은 하나로 합친다. 목록의
provider 중 키가 없는 것은 경고 로그를 남기고 건너뛴다. 그 결과 사용할 provider가 하나도 없으면 선택한
목록과 필요한 키 이름을 담은 runtime error로 startup이 실패한다.

## HTTP와 신뢰 경계

| 변수 | 로컬 기본값 | 운영 계약 |
| --- | --- | --- |
| `AGENT_API_KEY` | 비어 있음 | ssuAI server proxy와 공유하는 server-to-server credential |
| `AGENT_API_KEY_REQUIRED` | `false` | production은 `true`; 키가 없으면 startup을 거부 |
| `ALLOWED_ORIGINS` | `*` (code default) | production은 실제 ssuAI origin으로 제한 |
| `AGENT_RATE_LIMIT` | `30/minute` | 검증된 proxy client identity별 process-local limit; multi-replica 전 shared store 필요 |
| `AGENT_MAX_REQUEST_BYTES` | `32768` | JSON decode 전 `/agent/*` request body byte 상한 |
| `AGENT_MAX_MESSAGE_CHARS` | `8000` | 단일 user message의 입력 상한 |
| `AGENT_TURN_DEADLINE_SECONDS` | `50` | 한 턴 stream의 상한. 넘기면 graph 실행을 취소하고 capacity 안내로 끝낸다. 웹 프록시의 60초 제한보다 짧게 둔다 |

브라우저가 보낸 `principal`을 직접 신뢰하지 않는다. 운영에서는 API key를 검증한 ssuAI proxy만
`principal`을 전달한다. proxy는 principal 또는 Vercel이 보장한 client IP로 만든 pseudonym을
`AGENT_API_KEY`로 서명하고, agent는 서명을 검증한 identity만 rate-limit key로 사용한다. thread owner는
principal과 legacy MCP session 모두 원문 대신 digest를 저장한다.

## 로그인 게이트와 사용량 한도

[ADR 0028](adr/0028-usage-ledger-limits-and-login-gate.md)의 설정이다. 비밀값은 `NAME` 대신 파일
경로를 담은 `NAME_FILE`로 줄 수 있다.

| 변수 | 기본값 | 역할 |
| --- | --- | --- |
| `AGENT_REQUIRE_PRINCIPAL` | `false` | `true`면 `/agent/stream`, `/agent/resume`, `DELETE /agent/threads/*`가 principal 없는 요청을 `401 login_required`로 거절한다. health·ready는 영향 없음 |
| `USAGE_HMAC_KEY` (secret) | 비어 있음 | 사용자 가명 `user_ref`와 thread owner digest의 HMAC 키. 게이트를 켜려면 필수. 없으면 사용자별 한도는 꺼지고 전체 한도만 동작 |
| `USAGE_USER_DAILY_USD` | `0.50` | 사용자 하루(한국 시간) 비용 한도 |
| `USAGE_USER_DAILY_TURNS` | `400` | 사용자 하루 대화 턴 한도. 요금표가 틀려도 동작하는 독립 상한 |
| `USAGE_GLOBAL_DAILY_USD` | `10` | 서비스 전체 하루 비용 한도. 넘으면 그날 채팅을 멈춤 |
| `USAGE_ALERT_USER_USD` / `USAGE_ALERT_USER_TURNS` | `0.15` / `150` | 사용자 1단계 사용량 알림 기준. 2단계는 한도 도달 |
| `USAGE_ALERT_GLOBAL_USD` | `3` | 서비스 전체 1단계 알림 기준. 2단계는 전체 한도 |
| `USAGE_RETENTION_DAYS` | `90` | `agent_usage_daily` 보존 기간 |
| `AGENT_MAX_CONCURRENT_TURNS` | `18` | 서비스 전체 동시 실행 턴 상한. 18 × 턴 최대 약 $0.27 ≈ $4.9가 서비스 한도를 넘을 수 있는 최대치. 넘으면 `SERVICE_BUSY` 안내 |
| `AGENT_TURN_MAX_USD` | `0.15` | 턴 하나의 비용 상한. 넘으면 그 턴을 멈추고 `TURN_BUDGET` 안내 |
| `DISCORD_WEBHOOK_URL` (secret) | 비어 있음 | 사용량 알림 webhook. 로그에 남기지 않으며 비어 있으면 알림만 꺼짐 |

새 대화 턴은 입장할 때 원자적으로 세고 한도를 판정한다. 넘으면 `error`(code `USAGE_LIMIT`)와 `done` SSE가
나간다. 같은 사용자(또는 비로그인 호출자)의 턴은 한 번에 하나만 실행되며(`TURN_IN_PROGRESS`), 입장 판정을
저장하지 못하면 턴을 실행하지 않는다. 그래서 사용자 한도는 실행 중인 턴 하나(최대 약 $0.27)만큼, 서비스
한도는 동시 턴 수 × 턴 최대 비용(약 $4.9)만큼만 넘을 수 있다(ADR 0028 결정 7). 이미 준비된 도서관 작업의 승인·취소(`/agent/resume`)는 한도와
무관하게 끝낼 수 있고, 대기 중인 승인이 없으면 `409 no_pending_action`이다.

게이트를 켜려면 `USAGE_HMAC_KEY`(32자 이상)와 `AGENT_API_KEY`가 필요하다. 한도·알림 값은 양수여야 하고
알림 값은 한도보다 작아야 한다. 어긋나면 startup에서 실패한다. `user_ref`는 가명정보다. 키는 DB 백업과
다른 곳에 두고, 잃거나 바꾸면 그 키로 묶인 대화를 소유자도 열 수 없다.

사용자 조회는 ssu-agent 컨테이너 안에서 다음 명령으로 한다. 출력과 저장 어디에도 학번이 남지 않는다.

```bash
python -m ssu_agent.usage top            # 오늘 사용량 상위 ref
python -m ssu_agent.usage show u:<ref>   # 알림에 나온 ref의 최근 7일
python -m ssu_agent.usage whois          # 의심 학번을 입력받아 ref 계산(입력은 화면에 표시되지 않음)
python -m ssu_agent.usage test-alert     # webhook 연결 확인
```

개인정보 열람·삭제 요청과 일회성 정리는 같은 명령의 다음 하위 명령으로 처리한다(ADR 0030). 학번을
인자로 주지 않으면 화면에 표시하지 않고 입력받는다. 질문·답변 본문은 `--show-text`일 때만 출력한다.

```bash
python -m ssu_agent.usage person [--days N] [--show-text]   # 접속 기록과 대화
python -m ssu_agent.usage forget [--apply]                  # 기본은 dry run
python -m ssu_agent.usage purge-academic-checkpoints [--apply]  # 배포 직후 한 번
```

## 대화 데이터 수명

무엇을 어디에 얼마 동안 두는지는 [저장하는 데이터](privacy.md)에 정리했다.

| 변수 | 기본값 | 역할 |
| --- | --- | --- |
| `ACCESS_EVENT_RETENTION_DAYS` | `365` | `agent_access_events`(학번 식별 접속 기록) 보존 기간. `0` 이하는 자동 정리 비활성 |
| `CHAT_LOG_RETENTION_DAYS` | `365` | `agent_conversations`(질문·답변, 학사 정보 조회 turn은 메타데이터만) 보존 기간. `0` 이하는 자동 정리 비활성 |
| `AGENT_CONVERSATION_RETENTION_DAYS` | `30` | 마지막 접근 이후 checkpoint와 owner 보존 기간; `0` 이하는 자동 정리 비활성 |
| `AGENT_RETENTION_CLEANUP_INTERVAL_SECONDS` | `3600` | bounded cleanup 실행 간격 |
| `AGENT_RETENTION_CLEANUP_BATCH_SIZE` | `100` | 한 transaction에서 삭제할 최대 thread 수 |
| `AGENT_STORAGE_TIMEOUT_SECONDS` | `2` | readiness와 storage lifecycle 작업의 시간 상한 |
| `AGENT_CAPABILITY_SCRUB_BATCH_SIZE` | `500` | startup에서 legacy capability를 치환할 transaction당 row 상한 |
| `AGENT_CAPABILITY_SCRUB_MAX_ROWS` | `100000` | 한 startup에서 치환할 총 row 안전 상한; 초과 잔여분이 있으면 startup 실패 |

접속 기록 위치 header `X-Agent-Geo-Country`(ISO 두 글자)와 `X-Agent-Geo-City`(URL 인코딩)는 올바른
`X-Agent-Key`를 가진 요청에서만 받는다. `AGENT_API_KEY`가 비어 있는 로컬 실행에서는 무시한다.

`DELETE /agent/threads/{thread_id}`는 stream/resume과 같은 API key 및 owner 검증을 거친 뒤 LangGraph
checkpoint 세 테이블을 한 transaction에서 삭제하고 owner 원문 없는 tombstone을 남긴다. concurrent
stream과 DELETE는 owner row lock으로 선형화되고, 세 checkpoint table의 trigger는 삭제 commit 이후
늦은 write를 거부한다. 따라서 성공한 DELETE 직후 세 table은 계속 비어 있다. 자동 retention이 tombstone을
포함한 owner row를 bounded batch로 최종 정리한다.

startup scrub은 LangGraph 1.2.4의 실제 저장 형식에 맞춰 `checkpoints.checkpoint` JSONB의
`channel_values.mcp_session_id`와 `checkpoint_blobs`/`checkpoint_writes`의 같은 이름 channel만 typed
`None`으로 치환한다. 다른 state나 대화는 삭제하지 않으며 재실행은 0건인 idempotent 작업이다. 설정된
총 row 상한 뒤에도 raw channel이 남으면 readiness 전에 startup이 실패한다. 운영자는 로그의 row 수를
확인해 `AGENT_CAPABILITY_SCRUB_MAX_ROWS`만 올려 재배포할 수 있다. 같은 DB trigger가 rolling rollout 중
old pod의 새 legacy write도 `None`으로 정규화해 startup 검사 직후 raw 값이 재유입되는 race를 막는다.
scrub, explicit DELETE, retention과 saver trigger는 모두 owner row를 먼저, checkpoint row를 나중에 lock한다.
여러 owner를 잡는 scrub/retention은 `thread_id` 순서로 통일해 rollout cleanup 사이의 교착을 피한다.

## 모델과 자원

| 변수 | 기본값 | 역할 |
| --- | --- | --- |
| `ANTHROPIC_MODEL` | `claude-haiku-5-5` | Anthropic provider model |
| `ANTHROPIC_FALLBACK_MODEL` | `claude-sonnet-5-5` | `ANTHROPIC_MODEL`이 한도·과부하·장애로 실패할 때 같은 키로 이어서 시도할 Claude 모델. 빈 값이면 끈다. 같은 `ANTHROPIC_EFFORT`를 받으므로 effort를 지원하는 모델이어야 한다 |
| `ANTHROPIC_EFFORT` | `low` | Claude `output_config.effort`. 값이 있으면 adaptive thinking과 함께 보낸다. effort를 지원하지 않는 `claude-haiku-4-5`로 되돌릴 때는 빈 값으로 둔다. 값이 남아 있으면 startup에서 실패한다 |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq provider model |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Google provider model |
| `OPENROUTER_MODEL` | `openrouter/free` | OpenRouter provider model (무료 모델 router slug) |
| `AGENT_PG_POOL_MAX_SIZE` | `20` | psycopg async connection pool 상한. 동시 대화 수(`AGENT_MAX_CONCURRENT_TURNS`)보다 작으면 안 된다 |

model 변경은 provider별 tool-call 형식과 routing/safety 평가를 함께 검증한다. Claude 모델과 effort는
실제 graph를 거치는 [live eval](../evals/README.md#live-model-eval)로 비교한다. Claude 요청은 system
prompt 끝과 요청 끝에 prompt cache breakpoint를 둔다.

## 관측성

[ADR 0029](adr/0029-internal-metrics-and-json-logs.md)의 설정이다.

| 변수 | 기본값 | 역할 |
| --- | --- | --- |
| `METRICS_PORT` | `9464` | 공개 app과 분리된 Prometheus metrics listener. `0`이면 열지 않는다. compose에서 publish하지 않는다 |
| `METRICS_BIND_ADDRESS` | `0.0.0.0` | 같은 Docker network의 수집기가 읽을 수 있도록 container 안의 모든 interface에 bind |
| `LOG_FORMAT` | `json` | `json`이면 stdout에 한 줄씩 `ts`·`level`·`logger`·`msg`·`turn_id`를 쓴다. `text`는 이전 형식 |

접속 기록 줄은 `LOG_FORMAT`과 무관하게 전용 logger `ssuai.access`가 stdout에 `{"kind":"access","v":1,`로
시작하는 JSON으로 쓴다. 학번 대신 가명 `u:<ref>`(키가 없으면 `anon`)만 담는다. 줄과 DB 행이 queue에서
버려지면 `ssuagent_records_dropped_total{record,reason}`이 오른다. reason은 `queue_full`, `write_failed`(DB가
행을 거부), `stopped`(종료가 시작된 뒤 끝난 turn) 중 하나다. uvicorn 접근 로그의 `/agent/threads/<id>`는 thread
id를 가려 쓴다.

metric 이름과 label은 dashboard·알림 규칙의 계약이다. label에는 사용자 ref, thread id, 학번, 메시지, 도구
인자가 들어가지 않는다. 로그의 `turn_id`는 turn마다 새로 만든 난수다. 예외는 종류(`exc_type`)만 남긴다.

## 빌드 메타데이터

| 변수 | 기본값 | 역할 |
| --- | --- | --- |
| `SSUAGENT_BUILD_SHA` | `unknown` | image를 만든 commit SHA. Dockerfile이 CI build-arg `GIT_SHA`로 채우며 `GET /health`의 `build_sha`로 노출된다. 운영자가 설정하는 값이 아니다 |

## 로컬 로딩

```bash
cp .env.example .env
set -a && source .env && set +a
uv sync --extra dev
uv run uvicorn ssu_agent.main:app --host 0.0.0.0 --port 8000
```

production 설정은 [배포 문서](deploy.md)를 기준으로 한다. production 값은 호스트의 env file에 있고 그
정의는 비공개 인프라 저장소에서 관리한다. 이 저장소에는 변수 이름과 계약만 둔다.
