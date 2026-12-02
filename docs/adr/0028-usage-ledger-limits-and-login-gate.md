# ADR 0028 - 사용자별 LLM 사용량 기록, 일일 한도, 로그인 게이트

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-12-02 |
| 상태 | Accepted |
| 범위 | `ssu_agent/usage.py`, `ssu_agent/main.py`, `ssu_agent/config.py`, `tests/test_usage.py`, `tests/test_usage_postgres.py`, `.env.example`, `docs/configuration.md` |
| 관련 | [ADR 0011](0011-thread-stable-principal-binding.md), [ADR 0023](0023-conversation-lifecycle-and-edge-identity.md), [ADR 0027](0027-claude-only-provider-selection.md) |

## 배경

채팅은 운영자 개인의 Anthropic 키로 돈다(ADR 0027). 운영자는 세 가지를 정했다.

- 로그인한 사람만 채팅을 쓴다.
- 로그인으로 누구인지 알 수 있으니 누가 얼마나 썼는지 기록한다.
- 많이 쓰는 사람이 있으면 알림이 와야 한다.

ssuAI 프록시는 이미 검증된 사용자가 없는 채팅 요청에 `401 login_required`를 반환한다. 그러나 실제
경계는 ssuAgent이고, ssuAgent에는 분당 rate limit만 있었다. 일·사용자·전체 비용 한도는 없었다.

## 결정

1. **로그인 게이트**: `AGENT_REQUIRE_PRINCIPAL`(기본 `false`)이 켜지면 다음 경로는 principal이 없는
   요청을 `401 {"detail":"login_required"}`로 거절한다.
   - `/agent/stream`, `/agent/resume`, `DELETE /agent/threads/{id}`
   - principal은 `X-Agent-Key`를 가진 ssuAI 프록시만 넣는다.
   - `/health`, `/ready`, `/healthz/deep`은 그대로 열려 있다.
   - 게이트를 켜려면 `USAGE_HMAC_KEY`(32자 이상)와 `AGENT_API_KEY`가 모두 있어야 한다. 하나라도 없으면
     startup에서 실패한다. 프록시 키가 없으면 누구나 principal을 직접 넣을 수 있기 때문이다.
2. **가명 식별자**: 사용자는 `user_ref = HMAC-SHA256(USAGE_HMAC_KEY, "usage-ref:v1:" + principal)`의 앞
   16 hex로만 기록한다. 학번은 8자리라 키 없는 해시는 전수 대입으로 되돌릴 수 있다.
   - thread owner digest도 같은 키로 바꾼다(`thread-owner:v1:` 접두어로 용도 분리).
   - 기존 `sha256(principal)` 행은 다음 검증 접근에서 일치를 확인한 뒤 키 기반 digest로 다시 쓴다(lazy
     migration). 삭제 경로도 두 digest를 모두 인정한다.
   - 키가 없으면 두 값 모두 이전 동작 그대로다(사용자별 한도는 꺼지고 전체 한도만 동작).
   - `user_ref`는 익명정보가 아니라 **가명정보**다. 키가 있으면 학번 공간(최대 1e8)을 몇 분 안에 대입해
     되돌릴 수 있다. 보호는 키를 비밀로 두는 데 달려 있다.
     - 키는 DB와 DB 백업에 들어가지 않는 곳(root 전용 `_FILE`)에 둔다.
     - 키 없이 테이블만 유출되면 되돌릴 수 없다.
     - CodeQL `py/weak-sensitive-data-hashing`은 비밀번호 저장용 규칙이다. 키 기반 HMAC 가명화에는 맞지
       않아 오탐으로 처리한다.
   - 아직 접근되지 않은 기존 `sha256` owner 행은 다음 접근이나 30일 대화 보존 기간이 끝날 때까지 남는다.
   - 키를 잃거나 바꾸면 그 키로 다시 쓴 thread는 소유자도 열 수 없다. ChatPanel은 403이면 새 thread를
     만든다. 키가 빠진 채 시작했는데 사용자별 사용량 행이 있으면 startup에서 ERROR를 남긴다. 키를 바꾼
     경우는 감지하지 못한다.
3. **기록 지점**: `_stream_graph`가 `on_chat_model_end` 이벤트마다 그 호출의 usage를 더하고,
   `transfer_to_*`를 뺀 `on_tool_start`를 센다.
   - 턴이 끝나면 `_metered`의 `finally`가 background task로 저장한다. 턴 중 오류, 클라이언트 연결 끊김,
     턴 deadline(ADR 0027) 취소에도 기록된다.
   - 대체 모델이 처리한 호출은 응답의 `model_name` 요금으로 계산한다.
   - supervisor 재시도는 별개의 호출이므로 두 번 세지 않는다.
   - 실제 호출 두 번(일반 턴, 기본 모델 404 → Sonnet 대체)에서 이벤트 합계가 호출별 callback 합계와
     정확히 같았다.
   - 응답 도중 실패한 호출의 부분 출력 token은 usage가 오지 않아 기록하지 못한다. 이 부분은 Console
     청구액이 기준이다.
4. **usage 형태(설계의 `[unverified]` 항목)**: langchain-anthropic 1.7.12의 `usage_metadata.input_tokens`는
   cache read와 cache write를 포함한 전체 prompt다.
   - cache write가 `ephemeral_5m/1h` 세부 항목에 있으면 `cache_creation`은 0으로 둔다.
   - 그래서 uncached 입력은 `input_tokens − cache_read − cache_creation − ephemeral_5m − ephemeral_1h`로
     계산한다.
   - 근거는 실제 응답 기록 `tests/fixtures/anthropic_usage_haiku55.json`(non-streaming 한 번, streaming
     한 번)이다. 설치된 변환 함수가 이 기록을 그대로 재현하는지 테스트가 고정한다.
5. **요금표**: `usage.PRICES`, USD/MTok. 출처는 Claude 요금 페이지(2026-12-02 확인)이며 claude-api skill
   표(2026-11-03)와 같다.

   | 모델 | 입력 | 출력 | cache read | cache write 5m | cache write 1h |
   |---|---|---|---|---|---|
   | `claude-haiku-5-5` (prompt ≤ 100K) | 0.10 | 0.50 | 0.01 | 0.125 | 0.20 |
   | `claude-haiku-5-5` (prompt > 100K) | 0.50 | 2.50 | 0.05 | 0.625 | 1.00 |
   | `claude-sonnet-5-5` | 2.00 | 10.00 | 0.10 | 2.50 | 4.00 |
   | `claude-haiku-4-5` | 1.00 | 5.00 | 0.10 | 1.25 | 2.00 |

   - 모르는 모델은 항목별 최고 요금으로 계산하고 한 번 경고한다.
   - 요금표는 코드 리뷰를 거치는 값으로 두고 env override(`LLM_PRICES_JSON`)는 만들지 않았다.
6. **저장**: `agent_usage_daily(usage_day, user_ref)` 행에 다음을 누적한다.
   - 턴 수, LLM 호출 수, uncached·출력·cache read·cache write token, 도구 호출 수, 비용(micro-USD),
     alert level
   - `usage_day`는 한국 시간 날짜다. 전체 합계는 `user_ref='__global__'` 행에 쌓인다.
   - 테이블은 `thread_owners`와 같은 startup DDL로 만든다.
   - 보존 기간은 `USAGE_RETENTION_DAYS`(90일)이며 기존 retention loop가 지운다.
   - 학번, 이름, 메시지, 도구 인자는 테이블·로그·Discord 어디에도 남기지 않는다.
7. **입장(admission)과 한도**: 새 턴은 입장할 때 세고 판정하며, 비용은 턴이 끝날 때 더한다.
   - **호출자(caller)당 실행 중인 턴은 하나뿐이다.**
     - 호출자는 user ref이고, ref가 없으면 프록시가 서명한 client id(없으면 socket 주소)다. 그래서 게이트가
       꺼진 동안 비로그인 클라이언트 하나도 서비스 자리를 둘 이상 차지하지 못한다.
     - 두 번째 `/agent/stream`은 `{"type":"error","code":"TURN_IN_PROGRESS",…}`과 `done`을 받는다.
       ChatPanel은 "이전 질문의 답변이 끝난 뒤에 다시 보내 주세요"를 오류로 보여 주고 입력을 다시 연다.
   - **서비스 전체 동시 턴은 `AGENT_MAX_CONCURRENT_TURNS`(18)개까지다.** connection pool이 아니라 운영자가
     받아들이는 서비스 한도 초과액(약 5달러)으로 정했다. 실행 중인 턴은 연결을 계속 잡지 않는다. 리뷰에서
     연결 5개로 60명 동시 실행을 오류 없이 처리했다. 넘으면 `SERVICE_BUSY` 안내를 보낸다.
   - 두 자리(slot)는 SSE stream 안에서 잡고 `finally`에서 돌려준다. 오류, 턴 deadline, 연결 끊김 모두
     같은 경로를 탄다. 이 process 안에서만 세므로 단일 replica 배포가 전제다.
     - ssuAI 프록시가 브라우저 종료 뒤에도 upstream 연결을 열어 두면, ssuAgent는 그 턴을 끝까지(최대 50초)
       실행해 기록하고 그동안 같은 사용자의 새 요청은 `TURN_IN_PROGRESS`를 받는다. 연결이 닫히면 즉시
       자리를 풀고 graph를 취소한다.
   - **턴 수는 입장 시 원자적으로 센다.** 한 트랜잭션에서 서비스 행과 사용자 행에 이 순서로
     `INSERT … ON CONFLICT DO UPDATE SET turns = turns + 1 RETURNING`을 실행하고, 그 값으로 판정한다.
     - 전체 비용이 한도 이상이거나, 사용자 비용이 한도 이상이거나, 이 턴 전 사용자 턴 수가 한도 이상이면
       거절한다.
     - 거절하면 트랜잭션을 되돌려 세지 않는다. 그래서 400턴 한도는 동시 요청에서도 정확하다.
     - 입장한 턴은 모델 호출 전에 실패해도 센다. 턴 한도는 시도 횟수에 대한 남용 방지 상한이다.
   - **턴 하나의 비용 상한은 `AGENT_TURN_MAX_USD`(0.15달러)다.** 넘으면 그 턴의 graph 실행을 취소하고
     `TURN_BUDGET` 안내를 보낸다.
     - 측정된 가장 비싼 턴은 Sonnet 대체 경로의 약 0.07달러다. Haiku 턴은 0.003달러 이하다.
   - 넘으면 HTTP 200 SSE `{"type":"error","code":"USAGE_LIMIT","scope":…,"message":…}`와 `done`을 보낸다.
   - **한도를 넘을 수 있는 최대치(유도)**: 한 턴은 비용 상한을 넘기는 호출 하나까지 끝낼 수 있다(모델
     호출은 턴 안에서 순차이고, 상한 검사는 호출이 끝난 뒤 한다).
     - 호출 하나의 최대 비용은 Sonnet 기준 약 0.116달러다. 자동 caching 때문에 첫 호출의 prompt는 cache
       write로 청구된다. 30K token × 2.50달러/M = 0.075달러, 출력 4,096 token × 10달러/M = 0.041달러다.
     - 코드에는 prompt 크기 상한이 없다. 30K는 측정한 최대 prompt(15K token 이하)의 두 배로 잡은 가정이며,
       도구 결과가 훨씬 크면 이 추정을 넘을 수 있다.
     - 그래서 턴 하나는 최대 약 0.27달러(0.15 + 0.116)다.
     - 사용자 한도는 실행 중인 턴 하나만큼, 즉 최대 약 0.27달러(Haiku에서는 약 0.01달러) 넘을 수 있다.
     - 서비스 한도 10달러는 동시 턴 18개 × 0.27달러 ≈ 4.9달러까지 넘을 수 있다. 운영자가 받아들인 약
       5달러에서 역산한 값이다.
     - 리뷰 probe 측정: $0.49 사용자에게 병렬 턴 30개(Sonnet 호출, 턴당 0.081달러)를 보냈다. 수정 전에는
       30턴이 모두 실행되어 2.92달러가 되었다. 수정 후에는 1턴만 실행되어 0.571달러다(턴 수 31 → 2).
   - **저장소 장애**: 입장 판정은 저장소가 실패하면 닫는다(`SERVICE_BUSY`). 셀 수 없는 턴은 제한할 수도
     없고, 그 턴의 checkpoint도 같은 DB에 있기 때문이다. 그래서 DB가 응답하지 않으면 새 턴이 실행되지 않는다.
     - 입장 전의 thread 소유자 확인과 resume의 승인 대기 확인도 `AGENT_STORAGE_TIMEOUT_SECONDS`(2초) 안에
       끝나지 않으면 같은 `SERVICE_BUSY` 안내를 보낸다. pool이 고갈되면 psycopg 기본값으로 30초를
       기다린 뒤 500을 내던 동작을 막는다.
     - 끝난 턴의 기록은 1초 뒤 한 번 재시도한다. 그래도 실패하면 그 턴의 비용(턴당 최대 약 0.27달러)이
       원장에서 빠진다.
     - 입장이나 기록이 10분 동안 3번 실패하면 같은 Discord webhook으로 "사용량 저장소 장애"를 보낸다
       (30분에 최대 1번).
     - 종료·재배포 때는 pool을 닫기 전에 남은 기록을 최대 5초 기다린다.
     - 마지막 상한은 Anthropic Console의 workspace 지출 한도다. 게이트를 켜기 전에 설정한다.
8. **HITL resume**: `/agent/resume`은 입장 판정을 하지 않는다.
   - 승인과 취소는 이미 준비된 작업을 끝낼 뿐 모델을 부르지 않는다(`check_approval` → END).
   - 막으면 ssuAI가 카드를 지운 뒤 오류만 남아 대기 중인 작업이 멈춘다. 사용량은 기록하되 턴 수는 늘리지
     않는다.
   - 대기 중인 interrupt가 없는 thread의 resume은 `409 {"detail":"no_pending_action"}`로 거절한다. 그대로
     두면 중간에 실패·취소된 턴의 남은 노드를 한도 밖에서 다시 실행하기 때문이다.
   - 같은 승인 카드에 resume 두 개가 동시에 들어오면 둘 다 대기 중인 interrupt를 볼 수 있다. 이 경우
     `confirm_action`이 두 번 호출될 수 있으며, 결과는 ssuMCP `confirm_action`의 멱등성에 달려 있다. 한
     요청이 끝난 뒤의 두 번째 요청은 409로 거절된다.
9. **알림**: 턴을 기록한 뒤 단계를 계산해 Discord로 보낸다.
   - 사용자 1단계는 0.15달러 또는 150턴, 2단계는 한도다.
   - 전체 1단계는 3달러, 2단계는 10달러다.
   - 단계는 `SELECT … FOR UPDATE` 뒤 `alert_level`을 올린 claimer 하나만 보낸다.
   - **전송이 실패하면 그 단계를 이전 값으로 되돌린다.** 그래서 전송 성공은 사용자·단계·한국 날짜마다
     한 번이다.
     - 실패는 ERROR(가명 ref, 단계)로 남기고, 성공 로그는 성공했을 때만 남긴다.
     - 응답 없이 timeout된 전송이 실제로는 도착했다면 한 번 더 보낼 수 있다.
   - **재시도는 턴에 기대지 않는다.** `_alert_retry_loop`가 5분(`ALERT_RETRY_SECONDS`)마다 오늘 행 중
     계산한 단계가 `alert_level`보다 높은 행을 다시 claim해 보낸다. 한도에 닿은 사용자와 멈춘 서비스는 새
     턴이 모두 입장에서 거절되므로, 이 loop가 없으면 2단계 알림을 다시 보낼 수 없다.
     - 단계가 DB에 남아 있으므로 재시작 뒤에도 다시 보낸다.
     - 턴이 실패한 같은 단계를 다시 시도하는 간격도 5분으로 제한한다. Discord가 오래 멈춰도 매 턴
       claim·release·ERROR가 반복되지 않는다.
   - webhook이 설정되지 않았으면 알림 경로 전체를 건너뛴다. 단계를 claim하지 않으므로, 나중에 webhook을
     넣으면 그때 보낸다.
   - 전송은 기록 task 안에서 이루어져 사용자 턴을 막지 않는다. timeout은 3초이고 429면 한 번 재시도한다.
   - webhook URL은 env나 `_FILE`에서 읽고 로그에 남기지 않는다. httpx의 INFO 요청 로그는 URL을 담으므로
     해당 logger를 WARNING으로 올렸다.
   - 한도와 알림 값은 startup에서 검증한다: 모두 양수이고 알림 값이 한도보다 작아야 한다.
10. **운영 CLI**: ssu-agent 컨테이너에서 `python -m ssu_agent.usage` 아래 명령을 쓴다.
    - `show <ref>`, `whois [학번]`(생략하면 화면에 표시하지 않고 입력받음), `top`, `test-alert`
    - 학번은 CLI 입력으로만 쓰고 저장하지 않는다.

## 설계에서 바꾼 점

- 계측은 `_stream_graph` 안이 아니라 감싸는 `_metered`에서 저장한다. 누적은 ContextVar로 넘긴다.
  기존 테스트와 HTTP 경로의 `_stream_graph(input, config, session)` 시그니처를 유지하기 위해서다.
- 사용량 테이블 DDL은 별도 함수가 아니라 `_setup_thread_owners` 트랜잭션 안에서 실행한다.
- Prometheus 지표(B.1 끝 목록)는 이번에 넣지 않았다. ssuAgent 포트는 프록시 뒤 공개 경로라
  `/metrics`의 바인딩·인증이 별도 설계 질문이 되기 때문이다. 다음 관측성 작업에서 다룬다.
- 요금표 env override는 만들지 않았다(결정 5).
- 설계의 "턴이 끝난 뒤 기록, 입장 시 읽기만"은 병렬 턴이 모두 이전 합계를 보고 통과해 리뷰에서
  30배 초과가 재현되었다. 입장 시 원자적 계수, 사용자·서비스 동시 실행 상한, 턴 비용 상한으로 바꿨다
  (결정 7).
- 끊긴 호출의 비용 일부(응답 도중 연결이 끊긴 호출)는 기록되지 않는다. 턴은 입장할 때 이미 세었으므로
  매 턴 마지막 호출을 끊어도 턴 한도로 막힌다.
- 리뷰 중 확인: stream이 멈출 때 LangGraph `astream_events`가 닫히지 않아 graph 실행이 GC 전까지 남아
  있었다. `aclosing`으로 즉시 취소한다(deadline에도 적용된다).

## 결과

- 운영자는 Discord 알림의 `u:<ref>`로 `show`를 실행하고, 의심 학번은 `whois`로 맞춰 본다. 학번이 평문으로
  저장되지는 않는다.
- 비용은 추정치다. 청구 기준은 Anthropic Console이며 매월 비교한다.
- 로그인 게이트는 기본으로 꺼진 채 배포된다. 다음을 마친 뒤 켠다.
  - Anthropic Console 지출 한도 설정
  - `USAGE_HMAC_KEY`와 webhook 설정
  - `test-alert` 확인
