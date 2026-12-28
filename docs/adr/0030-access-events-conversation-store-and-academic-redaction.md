# ADR 0030 - 채팅 접속 기록, 1년 대화 저장, 학사 정보 비저장

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-12-02 |
| 상태 | Accepted |
| 범위 | `ssu_agent/records.py`, `ssu_agent/privacy.py`, `ssu_agent/agents/auth_guard.py`, `ssu_agent/main.py`, `ssu_agent/agents/react_loop.py`, `ssu_agent/agents/library.py`, `ssu_agent/agents/lms.py`, `ssu_agent/supervisor/graph.py`, `ssu_agent/llm_factory.py`, `ssu_agent/usage.py`, `ssu_agent/observability.py`, `ssu_agent/config.py` |
| 관련 | [ADR 0023](0023-conversation-lifecycle-and-edge-identity.md), [ADR 0028](0028-usage-ledger-limits-and-login-gate.md), [ADR 0029](0029-internal-metrics-and-json-logs.md) |

## 배경

ssuAI는 개인정보 처리방침(`/privacy`)을 게시한다. 처리방침이 ssuAgent에 요구하는 것은 다음과 같다.

- 접속 기록은 1년 보관한다. 서비스 DB에는 학번으로 식별되는 형태로 둔다. VM 밖(로그 수집기가 Grafana
  Cloud로 보내는 stdout)으로는 가명 식별자만 나간다.
- 챗봇 질문과 답변은 1년 보관한다. 성적·학사 정보를 조회한 대화는 내용 없이 메타데이터만 남긴다.
- 성적·학사 정보는 어디에도 저장하지 않는다. 30일 대화 checkpoint도 예외가 아니다.
- 이용자가 요청하면 자기 정보를 열람하고 삭제할 수 있어야 한다.

이 결정 전에는 다음과 같았다.

- 채팅 접속 기록이 없었다.
- checkpoint에는 학사 agent의 최종 답변이 그대로 남았다. 하위 agent loop는 도구 결과(ToolMessage)를
  checkpoint하지 않지만, 성적을 옮겨 적은 답변 문장은 30일 동안 남았다.

## 결정

1. **접속 기록은 하나의 사건을 두 곳에 쓴다.** 형식은 ssuAI 공통 접속 기록 계약(`type: "chat"`)을 따른다.
   대상은 입장했거나 거절된 turn 하나와 resume 하나마다 한 건이다.
   - stdout: 전용 logger `ssuai.access`가 `{"kind":"access","v":1,`로 시작하는 한 줄을 쓴다.
     - `user`는 `u:<ref>` 또는 `anon`이다.
     - `session`은 thread id의 HMAC이다.
     - `tokens`와 `cost_usd`가 들어간다.
     - `geo_country`·`geo_city`는 웹 proxy가 보낸 값이고, 없으면 `none`이다.
     - ssuAgent는 이용자 IP를 받지 않는다. 그래서 `ip_prefix`·`net_org`는 `none`, `geo_lat`·`geo_lon`은
       `null`이다. 계약대로 `ip` 필드는 없다.
     - 학번, 이름, 메시지, 도구 인자는 들어가지 않는다.
     - `rid`는 UUID 또는 16~64자리 hex일 때만 싣고, 그 밖의 값은 `none`이다. 학번 같은 임의 값이 줄에 실리지
       않게 하기 위해서다.
   - DB: `agent_access_events`에 계약의 공통 열과 `student_id`를 저장한다.
     - 열 이름과 크기는 ssuMCP `access_events`와 같다. `user`만 예약어라 `user_ref`다. IP 열은 없다.
     - 이름·학과는 저장하지 않는다. 운영자는 ssuMCP의 `students`와 합쳐 본다.
     - ssuMCP와 같은 운영 view 세 개를 둔다: `agent_access_daily_actives`, `agent_access_monthly_actives`,
       `agent_access_people`.
     - 두 서비스를 함께 보는 `UNION ALL` 쿼리는 [docs/privacy.md](../privacy.md)에 있다.
   - 위치 header `X-Agent-Geo-Country`·`X-Agent-Geo-City`는 올바른 `X-Agent-Key`를 가진 요청에서만 받는다.
     - 나라는 대문자 두 글자다.
     - 도시는 URL decode 뒤 64자 이하의 라틴 문자·숫자·공백·`.-'`다(hosting platform의 영문 도시 이름). 한글 값은 사람 이름일 수 있어 버린다.
     - 형식이 틀리면 버린다.
   - outcome 대응: `ok`와 `interrupted`는 `ok`다. 한도, 진행 중 turn, 혼잡, turn 비용 상한, 로그인 필요,
     승인 대기 없음, 소유권 불일치, 삭제된 대화는 `refused`다. 나머지는 `error`다. `status`는 원래 outcome의
     대문자다.
2. **대화는 1년 저장한다.** 입장한 turn과 resume마다 `agent_conversations`에 한 행을 쓴다. 담는 값은 시각,
   학번, ref, thread, route, outcome, 호출한 도구, 질문, 답변이다.
   - 답변은 사용자가 실제로 받은 text frame을 이은 것이다.
   - `privacy.ACADEMIC_RECORD_TOOLS`(u-SAINT·LMS 개인 도구) 중 하나라도 부른 turn은 질문과 답변을 `NULL`로
     둔다. 이때 `content_stored=false`이고, 메타데이터만 남긴다.
3. **두 기록 모두 turn을 막지 않는다.**
   - stdout 줄은 크기 10,000의 queue와 listener thread를 거친다.
   - DB 행은 크기 2,000의 asyncio queue와 writer task가 100건씩 쓴다.
   - queue가 차거나 쓰기가 실패하면 버리고 `ssuagent_records_dropped_total{record,reason}`을 올린다.
   - 종료할 때는 5초 동안 남은 행을 쓴다. 그 뒤에 끝난 turn은 `reason="stopped"`로 센다.
   - PostgreSQL text가 받지 않는 문자(NUL, 짝 없는 surrogate)는 쓰기 전에 지운다.
   - 묶음 쓰기가 실패하면 행마다 따로 다시 쓴다. 그래서 거부된 행만 `write_failed`로 빠지고 같은 묶음의 다른
     사용자 기록은 남는다. 리뷰에서 NUL 하나로 42행이 모두 사라지는 것을 재현해 고쳤다.
4. **보존 기간은 365일이다.** `ACCESS_EVENT_RETENTION_DAYS`와 `CHAT_LOG_RETENTION_DAYS`로 정한다. 기존
   retention loop가 한 시간마다 표마다 최대 5,000행을 지운다.
5. **학교 시스템 조회 도구 목록은 하나다.** `ssu_agent/privacy.py`의 `ACADEMIC_RECORD_TOOLS`다.
   - ssuMCP의 u-SAINT 개인 도구 7개와 LMS 개인 도구 14개 전부다(운영자 결정, 2026-12-03).
   - 처음에는 성적·점수가 있는 도구만 넣었다. 리뷰에서 두 가지가 드러나 전부로 넓혔다.
     - LMS 수강 과목 목록도 처리방침의 "수강 내역"이다.
     - 과목 공지에는 교수가 올린 다른 학생의 학번·점수가 있을 수 있다.
     - 규칙은 "성적·학사 내용은 저장하지 않는다" 하나로 단순하게 둔다.
   - 도서관·세션 도구는 검토 목록 `REVIEWED_PRIVATE_TOOLS`에 따로 둔다.
   - `tests/fixtures/ssumcp_tools.json`은 ssuMCP server card에서 만든 도구 목록이다. 테스트가 실패하는 경우:
     - 목록이 fixture의 "SAINT/LMS 로그인 필요" 개인 도구 집합과 정확히 같지 않을 때
     - session-bound 도구가 두 목록 어디에도 없을 때
     - 학사·LMS agent로 라우팅하는 도구가 fixture에 없을 때
6. **checkpoint에는 조회 결과로 만든 답변 대신 대체 문장을 남긴다.** 학사·LMS 하위 agent loop가 위 도구를
   불렀다면, checkpoint에 쓰는 최종 메시지 내용을
   `[학사·LMS 조회 결과는 저장하지 않습니다. 필요하면 다시 조회하세요.]`로 바꾼다.
   - 사용자는 model stream으로 원래 답을 받는다. 바뀐 메시지는 stream된 메시지와 id가 같다. 그래서 SSE
     중복 제거로 걸러지고, 대체 문장 자체도 SSE로 보내지 않는다.
   - 모델 없이 코드가 만든 답(LMS 내보내기 다운로드 링크)은 custom stream event로 사용자에게 보낸다.
     checkpoint에는 대체 문장만 남는다. 링크의 일회용 token도 저장되지 않는다.
   - 도구 결과는 원래 checkpoint하지 않으므로 tool_use와 tool_result의 짝은 바뀌지 않는다. 대체 메시지는
     thinking block 없는 text다.
   - 다음 질문이 이전 성적을 필요로 하면 모델은 대체 문장을 보고 도구를 다시 부른다.
   - **사용자의 질문 문장은 30일 대화 맥락(checkpoint)에 남는다**(운영자 결정). 이어지는 질문을 이해하는 데
     필요하기 때문이다. 정리하면 다음과 같다.
     - 학사·LMS 조회 결과는 어디에도 저장하지 않는다.
     - 그런 turn의 1년 대화 기록에는 본문이 없다.
     - 30일 대화 맥락에는 질문은 남지만 답변과 조회 결과는 남지 않는다.
7. **기존 checkpoint는 한 번 지운다.** 이 변경 전에 쓴 학사 답변은 checkpoint의 모든 버전 blob과 write에
   흩어져 있다. 이를 골라 다시 쓰는 것보다 해당 thread의 checkpoint를 지우는 편이 확실하다.
   - 배포 직후 `python -m ssu_agent.usage purge-academic-checkpoints --apply`를 한 번 실행한다.
   - 대상은 학사·LMS agent namespace(`academic_agent:*`, `lms_agent:*`)가 있는 thread의 checkpoint 세 표다.
     owner 행은 둔다.
   - 결과로 그 대화의 이전 맥락만 사라진다.
   - 실행하지 않아도 30일 retention과 7일 백업 주기가 지나면 사라진다. 다만 처리방침 시행일부터 그때까지는
     방침과 다르다.
   - 대상 thread에 승인 대기 중인 도서관 작업이 있으면 그 대기 상태도 함께 지워진다. 승인을 누르면 409가 된다.
     일회성이라 받아들였고, 사용이 적은 시간에 실행한다.
8. **운영자 명령을 둔다.**
   - `person [학번] [--days N] [--show-text]`는 접속 기록과 대화 메타데이터를 보여 준다. 메시지 본문은
     `--show-text`일 때만 나온다.
   - `forget [학번] [--apply]`는 기본이 dry run이다. 접속 기록, 대화, 사용량 행, 그 사람이 소유한 thread의
     checkpoint를 세거나 지운다. thread에는 삭제 tombstone을 남긴다.
     - 그 thread에서 로그인 전에 남은 행도 지운다. 대화는 thread id로, 접속 기록은 session ref로 찾는다.
       session ref 계산에는 `USAGE_HMAC_KEY`가 필요하다.
     - 운영은 2026-12-02부터 `AGENT_REQUIRE_PRINCIPAL=true`라서 이런 행은 그 전 것뿐이다.
   - 학번을 인자로 주지 않으면 화면에 표시하지 않고 입력받는다.
9. **system prompt에 현재 시각을 넣는다.** supervisor와 하위 agent 요청에 둘째 system block을 붙인다. 내용은
   `현재 시각: 2026-12-02 (수요일) 23:41 KST`와 날짜 계산 기준이다.
   - 이 block은 캐시 breakpoint가 붙은 고정 prompt 뒤에 온다. 그래서 tools와 prompt의 cache prefix는 그대로다.
   - 호출마다 입력이 68 token 늘어난다(count_tokens API로 측정). Haiku 5.5 기준 호출당 약 $0.00001이다.
   - checkpoint에는 저장하지 않는다.
10. **routing 도구는 `return_direct`다.** `transfer_to_*`만 호출한 supervisor loop는 marker에서 끝난다.
    이전에는 hand-off를 설명하는 문장을 쓰려고 모델을 한 번 더 불렀고, 그 문장은 어차피 화면에 내보내지
    않았다.
    - routing 호출이 공개 도구와 같은 메시지에 묶이면 loop가 계속된다. 이때 provider fallback의 상태 초기화는
      전과 같다.

11. **LMS 본문 읽기 도구를 LMS agent에 연결한다.** 대상은 ssuMCP #313·#319의 여섯 도구다:
    `read_lms_material`, `get_lms_course_assignments`, `read_lms_assignment`, `get_lms_announcements`,
    `read_lms_announcement`, `read_lms_syllabus`.
    - 여섯 도구 모두 위 5번의 조회 도구다.
    - prompt는 다음과 같이 안내한다.
      - 마감 목록에는 점수가 없는 `get_my_assignments`·`get_lms_dashboard`를 먼저 쓴다.
      - 자료는 목록에서 `content_id`를 찾은 뒤 읽는다.
      - `textAvailable=false`·`UNSUPPORTED_FORMAT`·`LMS_API_UNAVAILABLE`이면 그대로 알린다.
      - 읽지 않은 내용은 말하지 않는다.
      - `AUTH_REQUIRED`와 재시도 가능한 실패(`RATE_LIMITED`, `BUSY` 등)는 기존 loop가 고정 안내로 처리한다.
    - 본문 읽기(`read_*`)는 질문 하나에 3번까지다. 넘는 호출은 실행하지 않고 `READ_LIMIT` 결과를 돌려준다.
      모델은 읽은 범위까지만 답하고 나머지는 읽지 않았다고 말한다.
    - 한 쪽은 최대 약 12,000자다. 3쪽이면 Haiku 5.5 turn이 1센트 안팎이다. 이를 넘는 대체 모델 turn은
      `AGENT_TURN_MAX_USD`(0.15달러)에서 `TURN_BUDGET` 안내로 멈춘다. 조용히 넘어가지 않는다.
    - 본문 읽기는 한 번에 하나씩 실행한다. ssuMCP는 사용자당 본문 하나만 변환하며, 동시에 온 둘째 요청에
      재시도 가능한 `BUSY`를 돌려준다(운영에서 확인).
    - 읽기 한도와 순차 lock은 provider 시도마다 새로 센다. 대체 모델은 입력을 처음부터 다시 받기 때문이다.
      리뷰에서 기본 모델이 3쪽을 읽고 실패하면 대체 모델이 첫 읽기부터 `READ_LIMIT`을 받는 것을 재현해
      고쳤다.
    - LMS agent의 도구 loop는 7단계까지다. 과목 목록, 자료 목록, 읽기 3번, 한도를 넘겨 거절된 읽기 1번, 답
      순서다. 처음에는 5단계여서 읽기 3번 뒤에 답을 쓸 단계가 없었다(2026-12-28 수정).
    - 마지막 단계까지 도구를 부르면 답을 쓰지 못했으니 범위를 좁혀 다시 물어 달라고 안내한다. 도서관 agent도 같다.
    - startup에서 ssuMCP 도구 목록에 라우팅 대상 이름이 없으면 ERROR 로그로 이름을 남긴다. 이름 변경을
      조용히 놓치지 않기 위해서다.

12. **LMS 모델의 stall timeout은 다른 agent와 같은 10초로 둔다(측정 결과).**
    - 리뷰는 thinking 중 바이트가 오지 않아 10초에 끊긴다고 보고 LMS 모델만 25초를 권했다. 공식은
      min(p95 × 1.5, 25초)였다.
    - 소유자 LMS session으로 강의자료 요약을 10회 돌렸다.
      - 모든 turn을 Haiku가 답했다.
      - LMS agent 호출 30회에서 첫 chunk는 0.49~1.14초, chunk 사이 최대 간격은 0.84초였다.
      - 마지막 호출의 입력은 26K~38K자, 소요는 4.1~6.4초였다.
    - 첫 text p95는 약 0.94초다. 공식대로면 1.4초인데, 이는 일반 10초보다 짧아 오히려 잦은 대체를 부른다.
    - 그래서 LMS 전용 timeout을 두지 않는다.
    - 앞선 live eval의 `AnthropicTimeoutError`는 다르게 확인됐다. 2.5K자 입력의 첫 LMS 호출에서 난 일시적
      지연이었고, 긴 입력 때문이 아니었다.
    - 같은 측정의 첫 5회 중 4회는 요약이 연결 안내 문장으로 바뀌었다.
      - 원인은 내부 인증 안내 검사 정규식이었다. "버튼을 클릭하면" 같은 강의 내용 문장을 로그인 안내로
        오인했다.
      - 검사를 "로그인·연결·인증 버튼"으로 좁혔고, 고친 뒤 5회는 모두 정상 요약이었다.
13. **uvicorn 접근 로그의 thread id를 가린다.** `/agent/threads/<id>` 경로는 `/agent/threads/{thread_id}`로
    바꿔 쓴다. 접근 로그도 수집기로 VM 밖에 나가기 때문이다.

## 결과

- 처리방침의 접속 기록, 질문·답변 보관, 학사 정보 비저장, VM 밖 가명 전송, 열람·삭제 문장이 ssuAgent에서
  성립한다.
- 접속 기록 행과 대화 행은 학번을 담는 개인정보다. 서비스 DB와 그 백업(최대 7일 더 남음)에만 있다.
- routing된 turn은 모델 호출이 하나 줄어든다. 학사로 routing되는 live eval 4건에서 모델 호출이 16회에서 13회로
  줄었다(한 건은 하위 agent가 도구를 한 번 더 불렀다). 같은 도구를 쓴 `december-calendar`에서 cache read는
  15,297에서 10,924 token, 시간은 6.44초에서 6.04초로 줄었다.
- ssuMCP 접속 기록과 같은 열 이름과 크기를 쓰므로 두 서비스를 `UNION ALL`로 함께 조회할 수 있다. 이 결정은
  ssuMCP 배포 순서에 의존하지 않는다.

## 남은 제약

- 대화 저장은 도구 이름으로 판단한다. 학교 시스템 도구 없이 끝난 turn에서 사용자가 질문에 직접 쓴 성적은
  일반 대화처럼 저장된다.
- 도시 값은 웹 hosting platform의 IP 위치 추정이다.
- queue가 가득 차거나 DB가 실패하면 그 기록은 남지 않는다. 대신 drop counter로 드러난다.
