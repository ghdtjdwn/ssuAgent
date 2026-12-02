# ssuAgent가 저장하는 데이터

ssuAgent가 무엇을, 어디에, 얼마 동안 저장하는지와 무엇을 저장하지 않는지 정리한다. 근거는
[ADR 0023](adr/0023-conversation-lifecycle-and-edge-identity.md),
[ADR 0028](adr/0028-usage-ledger-limits-and-login-gate.md),
[ADR 0030](adr/0030-access-events-conversation-store-and-academic-redaction.md)이다. 서비스 전체의 처리방침은
ssuAI의 `/privacy` 화면에 있다.

## 저장하는 것

모든 표는 서비스 VM 안의 PostgreSQL에 있다. 장애 복구용 DB 백업에는 아래 기간보다 최대 7일 더 남을 수 있다.

| 표 | 내용 | 식별 정보 | 보존 |
| --- | --- | --- | --- |
| `agent_access_events` | 채팅 turn·resume마다 한 건. 시각, route, 결과와 상태 코드, 처리 시간, token 수, 추정 비용, 접속 국가·도시(웹 proxy가 보낸 경우), 요청 id | 학번, 가명 ref(`u:…`) | 365일 (`ACCESS_EVENT_RETENTION_DAYS`) |
| `agent_conversations` | 입장한 turn마다 한 건. 시각, thread, route, 결과, 호출한 도구 이름, 질문, 받은 답변. 학교 시스템 조회 turn은 질문·답변 없음 | 학번, 가명 ref | 365일 (`CHAT_LOG_RETENTION_DAYS`) |
| `agent_usage_daily` | 한국 날짜별 turn 수, model 호출 수, token 수, 추정 비용 | 가명 ref만 | 90일 (`USAGE_RETENTION_DAYS`) |
| `checkpoints`, `checkpoint_blobs`, `checkpoint_writes` | 대화 맥락(LangGraph checkpoint)과 승인 대기 상태 | 없음 (thread id로 묶임) | 마지막 접근 뒤 30일 (`AGENT_CONVERSATION_RETENTION_DAYS`) |
| `thread_owners` | thread와 소유자 digest | 학번의 HMAC digest | checkpoint와 같음 |

보존 기간이 지난 행은 한 시간마다 도는 정리 작업이 지운다. 이름과 학과는 ssuAgent에 저장하지 않는다.

## 학교 시스템 조회 결과는 저장하지 않는다

u-SAINT와 LMS의 개인 조회 결과는 어디에도 저장하지 않는다. 해당 도구 목록은 `ssu_agent/privacy.py`의
`ACADEMIC_RECORD_TOOLS`다.

- 대상은 ssuMCP의 u-SAINT·LMS 개인 도구 전부다.
  - u-SAINT: 성적, 시간표(수강 내역), 졸업 요건, 채플, 장학
  - LMS: 수강 과목, 학기, 자료 목록과 본문, 과제, 공지, 강의계획서, 대시보드, 내보내기
- 도서관 도구는 대상이 아니다.
- 이 도구를 부른 turn은 저장소마다 다음과 같이 남는다.

| 저장소 | 질문 | 답변·조회 결과 |
| --- | --- | --- |
| 1년 대화 기록(`agent_conversations`) | 없음 | 없음. 시각, route, 도구 이름, 결과만 |
| 30일 대화 맥락(checkpoint) | **남음** | 없음. `[학사·LMS 조회 결과는 저장하지 않습니다. 필요하면 다시 조회하세요.]`만 |

- 30일 대화 맥락에 질문을 남기는 것은 이어지는 질문("그럼 3.5 넘어?")을 이해하기 위해서다. 다음 turn에
  이전 결과가 필요하면 모델이 다시 조회한다.
- 도구 결과 자체는 처음부터 checkpoint하지 않는다.
- 학교 시스템 도구 없이 끝난 turn에서 사용자가 직접 쓴 내용은 질문으로 저장된다.

## 그 밖에 저장하지 않는 것

- **학교 시스템 비밀번호와 로그인 세션.** ssuAgent는 받지 않는다. 요청마다 오는 MCP 세션 값은 그 요청을
  처리하는 동안 메모리에만 있고 checkpoint에 쓰지 않는다.
- **IP 주소.** ssuAgent는 이용자 IP를 받지 않으며 IP 열도 없다. 위치는 웹 proxy가 보낸 국가·도시뿐이다.
  `ip_prefix`와 `net_org`는 `none`, `geo_lat`과 `geo_lon`은 비어 있다.
- **NUL 같은 저장 불가 문자.** 쓰기 전에 지운다. 행 하나가 거부돼도 같은 묶음의 다른 기록은 따로 다시 쓴다.

## VM 밖으로 나가는 것

- **로그 수집기(Grafana Cloud).** stdout 줄이 나간다.
  - 접속 기록 줄(`{"kind":"access",…}`)의 내용은 다음과 같다. 가명 ref(`u:…` 또는 `anon`), thread의 HMAC
    `s:…`, route, 결과, 처리 시간, token 수, 비용, 국가·도시, 요청 id(UUID 또는 hex일 때만).
  - 학번, 이름, 메시지, 도구 인자는 접속 기록 줄에 들어가지 않는다.
  - 일반 로그 줄에도 학번·메시지·도구 인자·예외 문자열을 쓰지 않는다.
  - uvicorn 접근 로그의 `/agent/threads/<id>`는 `/agent/threads/{thread_id}`로 바꿔 쓴다.
- **metrics.** 닫힌 label 집합의 수치만 있다([ADR 0029](adr/0029-internal-metrics-and-json-logs.md)).
- **Anthropic.** 답변을 만들려고 질문, 대화 맥락, 도구 결과를 모델 API로 보낸다. 성적을 물으면 그 결과도
  이 요청에 들어간다.
- **Discord.** 사용량 경고에는 가명 ref와 사용량 수치만 담는다.

## 운영자 조회

`agent_access_events`는 ssuMCP의 `access_events`와 열 이름·크기가 같다. 운영 view도 같은 모양으로 둔다:
`agent_access_daily_actives`, `agent_access_monthly_actives`, `agent_access_people`. 두 서비스를 함께 보려면
공통 열로 합친다. ssuAgent 쪽에는 이름·학과가 없으므로 `NULL`로 둔다.

```sql
SELECT ts, service, type, channel, student_id, name, major, user_ref, session, client, provider,
       action, outcome, status, duration_ms, ip_prefix, geo_country, geo_city, geo_lat, geo_lon,
       net_org, via, ua, rid, NULL::int AS tokens, NULL::numeric AS cost_usd
FROM access_events
UNION ALL
SELECT ts, service, type, channel, student_id, NULL, NULL, user_ref, session, client, provider,
       action, outcome, status, duration_ms, ip_prefix, geo_country, geo_city, geo_lat, geo_lon,
       net_org, via, ua, rid, tokens, cost_usd
FROM agent_access_events
ORDER BY ts DESC;
```

두 표가 서로 다른 데이터베이스에 있으면 이 쿼리를 각 데이터베이스에서 따로 실행한다.

## 열람과 삭제 요청

ssu-agent 컨테이너 안에서 실행한다. 학번을 인자로 주지 않으면 화면에 표시하지 않고 입력받는다.

```bash
python -m ssu_agent.usage person              # 접속 기록과 대화 메타데이터 (본문 제외)
python -m ssu_agent.usage person --show-text  # 질문·답변 본문까지
python -m ssu_agent.usage forget              # 삭제 대상 개수만 보여 줌 (dry run)
python -m ssu_agent.usage forget --apply      # 접속 기록·대화·사용량·소유 thread checkpoint 삭제
```

- `forget --apply`가 지우는 범위:
  - 그 사람이 소유한 thread에서 로그인 전에 남은 대화·접속 기록도 함께 지운다.
  - 접속 기록은 `USAGE_HMAC_KEY`가 있어야 thread로 찾을 수 있다.
  - 운영은 2026-12-02부터 로그인한 사용자만 채팅하므로(`AGENT_REQUIRE_PRINCIPAL=true`), 로그인 전 행은
    그 전 것뿐이다.
- `forget --apply`는 소유한 thread에 삭제 tombstone을 남긴다. 그래서 같은 thread에 늦게 오는 쓰기도 거부된다.
- 가명 ref로만 남은 Grafana Cloud 로그는 14일 뒤 사라진다.
