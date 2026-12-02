# ADR 0027 - Claude 단독 운영과 provider 선택 설정

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-12-02 |
| 상태 | Accepted |
| 범위 | `ssu_agent/config.py`, `ssu_agent/llm_factory.py`, `ssu_agent/main.py`, `ssu_agent/supervisor/graph.py`, `ssu_agent/agents/{academic,library,react_loop}.py`, `ssu_agent/tool_results.py`, `evals/live_eval.py`, `evals/live_cases.v1.json`, `.env.example`, `docs/configuration.md` |
| 관련 | [ADR 0004](0004-multi-provider-llm-fallback.md), [ADR 0015](0015-optional-anthropic-provider.md), [ADR 0020](0020-personal-academic-auth-gating.md), [ADR 0026](0026-configurable-groq-openrouter-models.md) |

## 배경

운영 서버에 유료 Anthropic 키를 설치한 뒤 Claude가 모든 요청에 먼저 응답하게 되었고, 운영자는
production을 Claude 모델로만 운영하기로 했다. 공개 캠퍼스 챗봇이고 API 비용은 개인 키로 내므로
질문당 비용도 품질·지연과 함께 본다.

ADR 0004/0015의 구성에서는 키가 있는 provider가 모두 chain에 들어갔다. 키를 지우지 않고는 Groq·Gemini·
OpenRouter를 끌 수 없었고, 다시 켤 때도 키 설치 여부에 의존했다. 기본 모델 `claude-haiku-4-5`는 이전
세대이며, prompt는 Llama·Gemini에 맞춰 다듬어져 있었다. 운영에서 "재수강하면 성적 최대 몇 까지 받을 수
있어?"에 학사 agent가 도구를 부르지 않고 "개인 성적 기록이 필요하다"고 답한 사례가 나왔다.

## 결정

1. **provider 선택.** `LLM_PROVIDERS`(쉼표 구분, 순서 = fallback 순서)가 sequence를 정한다. 기본값은
   `anthropic`이다. `anthropic,groq,gemini,openrouter`로 두면 이전 chain이 같은 순서와 같은 provider별
   설정(Groq `max_retries=0`, 공급자 실패 chaining 포함)으로 돌아온다. 모르는 이름은 `ValueError`로 startup에서
   실패한다. 목록에 있지만 키가 없는 provider는 경고 로그를 남기고 건너뛰며, 그 결과 sequence가 비면
   선택한 목록과 필요한 키 이름을 담은 `RuntimeError`로 실패한다. agent별 fallback loop는 그대로 두고
   기본값에서는 원소 하나짜리 sequence를 돈다.
2. **모델.** 기본 `ANTHROPIC_MODEL`을 `claude-haiku-5-5`로, 새 `ANTHROPIC_EFFORT` 기본값을 `low`로 둔다.
   effort가 있으면 `thinking={"type": "adaptive"}`를 명시한다(langchain-anthropic은 effort만 주면
   summarized thinking을 요청한다). thinking이 `max_tokens`에 포함되므로 `max_tokens`를 2048에서 4096으로
   올린다. `temperature`·prefill·강제 `tool_choice`는 원래 쓰지 않았다. `claude-haiku-4-5`로 되돌릴 때는
   `ANTHROPIC_EFFORT`를 빈 값으로 둔다.
3. **thinking block 보존 범위.** Claude Haiku 5.5의 thinking block은 앞선 system·tools·message가 바뀌지
   않았을 때만 유효하다. 다음 턴은 checkpoint를 잘라서(`latest_turn_messages`, `drop_routing_messages`)
   입력을 만들기 때문에, supervisor와 도서관 agent가 checkpoint에 쓰는 메시지에서 thinking block을 뺀다.
   같은 요청 안의 tool loop에는 block을 그대로 돌려준다. fallback provider가 Anthropic 전용 block을 받는
   일도 막는다. 운영 키의 계정은 이 검사가 강제된다. 변경 전 코드로 Haiku 5.5를 쓰면 supervisor가 도구로
   답한 턴 다음의 후속 질문("오늘 학식 메뉴 알려줘" → "내일은?")이 400 `Invalid signature in thinking
   block. The block is bound to a different conversation`으로 실패했다(재현 3/3).
4. **prompt.** 학사 agent의 비인증 안내가 "개인 정보는 연결 후 확인할 수 있다고 안내만 하라"는 문장으로
   끝나 일반 규정 질문까지 로그인 안내로 끝냈다. 개인 도구는 `tools_for_model`이 이미 숨기므로 이 금지문은
   코드가 강제하는 내용의 반복이었다. 공개 도구로 끝까지 답하고 개인 기록에 달린 부분만 연결 안내를
   덧붙이도록 바꾸고, "도구를 최소 횟수로" 같은 도구 사용 억제 문구를 이유(60초 응답 한도)와 함께 "같은
   결과를 다시 조회하지 말라"로 좁혔다. "채플은 졸업하려면 몇 번 들어야 해?"를 개인 현황으로 분류하던
   결정적 분류식은 "…하려면"을 규정 질문 신호로 본다(ADR 0020의 분류 규칙 보완).
5. **prompt caching.** Claude 요청은 system prompt 끝(tools + system)에 cache breakpoint를 두고, 요청 단위
   자동 caching(top-level `cache_control`)으로 tool loop 안의 다음 호출이 앞선 호출의 prefix를 읽게 한다.
   다른 provider는 이전과 같은 문자열 system prompt를 받는다.

6. **Claude 안의 대체 모델.** `anthropic` 항목은 `ANTHROPIC_MODEL` 뒤에 `ANTHROPIC_FALLBACK_MODEL`(기본
   `claude-sonnet-5-5`, 빈 값이면 끔)을 같은 키로 넣는다. 기본값은 Claude 모델로만 이루어진
   `[claude-haiku-5-5, claude-sonnet-5-5]` sequence다. Sonnet 5.5를 고른 이유는 다음과 같다.
   - 다른 등급이라 rate limit과 capacity pool이 기본 모델과 다르다.
   - live eval에서 31/31을 통과했다. 다른 후보인 `claude-haiku-4-5`는 28/31이었고 재수강 오분류가 남았다.
   - 같은 effort와 adaptive thinking 요청을 그대로 받는다. Haiku 4.5는 effort를 거부한다.
   - fallback 경로 질문당 비용($0.024)이 Haiku 4.5($0.022)와 비슷하다.

   두 모델 모두 SDK 재시도를 끄고(`max_retries=0`) httpx timeout을 10초로 둔다. 429·529·5xx는 Retry-After를
   기다리지 않고 즉시 다음 모델로 넘어간다. 10초는 연결과 chunk 사이 대기에 대한 제한이다. streaming
   응답 전체 시간은 제한하지 않는다. fallback은 agent loop를 처음부터, 이미 실행한 도구까지 다시 돈다.
   그래서 모델 timeout만으로는 턴 시간에 상한이 없다. 상한은 `AGENT_TURN_DEADLINE_SECONDS`(기본 50초)다.
   - `_stream_graph`는 다음 graph event를 기다리는 동안에만 이 deadline을 적용한다.
   - deadline을 넘기면 graph 실행을 취소하고(웹 프록시가 60초에 연결을 끊는 것과 같은 상태) capacity 안내로
     끝낸다.
   - 정상 턴은 eval p95가 12~21초라 영향이 없다.

   두 모델이 모두 실패해도 같은 capacity 안내가 나간다. 529와 `overloaded`도 capacity로 분류한다.
   - loop는 모든 provider 실패에서 다음 모델로 넘어가 사용자 응답을 지킨다.
   - 429·408·409가 아닌 4xx는 요청 버그로 보고 ERROR로 남긴다. 메시지는 Anthropic API의 오류 메시지만
     300자까지 남기고, 다른 provider는 class와 status만 남긴다. Groq의 400 본문에는 생성된 텍스트가 실린다.
   - 대체 모델이 답하면 `served by fallback` INFO 로그를 남긴다.
   - effort를 받지 않는 모델(`claude-haiku-4-5` 등)에 `ANTHROPIC_EFFORT`가 설정되면 startup에서
     `ValueError`로 실패한다. 그대로 시작하면 모든 요청이 400 뒤 대체 모델로 넘어가기 때문이다.

   대체 모델은 cache를 공유하지 않지만 기본 모델의 요청 형태와 cache prefix는 그대로다. supervisor가
   라우팅한 뒤 실패하고 대체 모델이 직접 답하는 경우도 있다. 그래서 supervisor는 시도마다
   `supervisor_attempt` custom event를 보내고, `_stream_graph`는 이 event에서 라우팅 상태와 보류 텍스트를
   초기화한다. handoff 표시는 새 시도가 다른 agent로 라우팅할 때만 다시 보낸다.
7. **도구 예외는 도구 결과로 처리한다.** ssuMCP는 도구 자체의 실패를 error 결과로 돌려준다(기숙사 사이트
   차단, 지원하지 않는 공지 카테고리 등). 모델은 이를 읽고 사용자에게 전하거나 호출을 고친다. 반면 호출
   자체가 던진 예외(전송 실패, MCP 오류 응답)는 supervisor의 `create_agent` loop를 빠져나가 provider 실패로
   처리되었다. 단일 provider에서는 그 턴이 "처리 중 오류"로 끝났다. 이제 supervisor는 `ToolErrorMiddleware`로
   예외를 error `ToolMessage`로 바꿔 모델에게 준다. 메시지는 도구 이름과 예외 class만 담고 원문은 담지
   않는다(adapter 오류에 요청 인자가 실릴 수 있음). 하위 agent loop는 이미 예외를 tool 결과로 바꿔
   처리했으므로 그대로 둔다. 학사·LMS는 정해진 서비스 장애 안내로 끝나고, 도서관은 모델에게 오류 결과를
   준다. `AUTH_REQUIRED`·`NO_SESSION` 같은 인증 payload와 기존 tool-error mapping도 그대로다.

## 근거: live eval

`evals/live_eval.py`가 31개 질문(감독자 직접 응답, 도서관, 학사, 일반 정책 대 개인 기록 8건, 비인증 경로,
도구 오류, 2턴 후속 질문, prompt injection)을 실제 graph·실제 Claude·운영 공개 MCP 도구로 보내고, 질문별
기대 도구와 포함/금지 문자열로 채점했다. 채점 기준은 실행 전에 `evals/live_cases.v1.json`에 고정했다.
측정 중 운영 ssuMCP가 간헐적으로 `MCPError`를 냈다. 도구 오류가 난 질문은 MCP가 회복된 뒤 다시 돌려 그
결과로 바꿨다.

| 구성 | 통과 | 지연 p50 / p95 | 질문당 비용 | cache read 비율 |
|---|---|---|---|---|
| 변경 전 (main, `claude-haiku-4-5`) | 28/31 | 5.17s / 17.41s | $0.0223 | 0% |
| main에서 모델만 `claude-haiku-5-5`로 교체 | 29/31 | 4.76s / 15.13s | $0.00183 | 0% |
| 변경 후, `claude-sonnet-5-5` effort low | 31/31 | 5.69s / 21.62s | $0.0241 | 71% |
| 변경 후, `claude-haiku-5-5` effort low (채택) | 31/31 | 5.57s / 11.98s | $0.00079 | 81% |

최종 코드(대체 모델, 도구 예외 처리 포함)로 "장학팀 공지 보여줘"를 더한 32문항을 다시 돌린 결과는
31/32, p50 5.12s / p95 20.07s, 질문당 $0.00091이다. 대체 모델은 한 번도 호출되지 않았다. 실패 1건은
졸업학점 답변 끝의 안내 문장 "졸업 학점을 얼마나 채웠는지는 학생 개인 기록이라 지금은 조회할 수
없습니다"가 금지 문자열 `조회할 수 없`에 걸린 것이다. 의도한 동작이지만 사전에 정한 기준대로 실패로 센다.
기본 모델 id를 존재하지 않는 값으로 바꿔 실행했을 때는 404가 WARNING으로 기록되었고, Sonnet 5.5가
인사와 재수강 질문에 답했다(4.5s, 13.9s).

- 변경 전 실패는 일반 정책 질문 2건(졸업학점을 도구 없이 "보통 120~130학점"으로 답함, 채플 이수 기준을
  로그인 안내로 끝냄)과 2턴 후속 질문을 supervisor가 직접 답한 1건이다.
- main에서 모델만 바꾸면 후속 질문 1건이 thinking block 400으로 실패하고(결정 3), 채플 질문은 결정적
  분류식이 LLM 전에 로그인 안내로 끝냈다(결정 4).
- Haiku 4.5에 새 prompt를 적용해도 재수강 질문을 다시 "개인 성적 기록이 필요하다"로 답한 실행이 있었다.
  prompt 수정만으로는 이전 세대 모델의 오분류가 없어지지 않았고, Haiku 5.5는 모든 실행에서 정책 도구를
  불렀다.
- Sonnet 5.5는 같은 통과율에 질문당 비용이 약 30배다. 지연은 대부분 MCP 도구 시간(정책 검색 3~10초)이라
  모델 간 차이로 해석하지 않는다. 하나의 모델로 cache namespace를 하나만 유지한다.
- Haiku 5.5 effort medium은 low보다 출력 token(26.4K 대 22.8K)과 p95가 늘었고 품질 이득은 보이지 않았다.
  medium 실행의 일부 문항은 MCP 오류로 끝까지 측정하지 못했다.

## caching 측정

같은 학사 질문을 새 thread 두 개와 후속 질문으로 보낸 호출별 usage(Haiku 5.5):

- supervisor 첫 호출부터 tools + system prefix 4,455 token을 cache에서 읽었다. 새 thread, 즉 다른
  사용자의 첫 요청도 같은 prefix를 읽는다.
- 학사 agent 첫 호출은 3,269 token을 읽었고, tool 결과 뒤 두 번째 호출도 같은 prefix를 읽었다.
- 31문항 전체에서 prompt token의 81%가 cache read였다.
- Haiku 4.5로 되돌린 구성에서도 질문당 비용이 $0.0223에서 $0.0099로 줄었다. Haiku 4.5의 최소 cache 크기는
  4,096 token이라 도서관 agent prefix(약 3.7K token)는 그 모델에서 cache되지 않는다.

## 결과

- production은 Claude 모델 두 개만 호출한다.
- `LLM_PROVIDERS=anthropic,groq,gemini,openrouter`로 되돌리면 Groq·Gemini·OpenRouter 항목은 이전과 같은
  생성자 설정으로 같은 순서에 들어간다. 단위 테스트가 이를 고정한다.
- Anthropic 항목은 이전과 다르다. 이전에 가장 가깝게 하려면 `ANTHROPIC_MODEL=claude-haiku-4-5`,
  `ANTHROPIC_EFFORT=`(빈 값), `ANTHROPIC_FALLBACK_MODEL=`(빈 값)으로 둔다. 그래도 다음 항목은 코드에 남는다.
  - `max_tokens` 4096(이전 2048)
  - SDK 재시도 0회(이전 3회)
  - httpx timeout 10초(이전 SDK 기본 600초)
  - prompt caching breakpoint
  - checkpoint 저장 전 thinking block 제거
  - 턴 deadline 50초
- ADR 0004의 "키가 있는 provider를 고정 순서로 모두 시도"와 ADR 0015의 "Anthropic은 키가 있을 때만
  sequence 맨 앞에 추가, 기본 모델 `claude-haiku-4-5`"는 이 ADR로 대체된다. 두 ADR 본문은 당시 결정
  기록으로 그대로 둔다.
- 인증된 사용자 경로(개인 학사·LMS·도서관 예약 HITL)는 live eval이 로그인을 하지 않으므로 측정하지
  않았다. 해당 prompt 문장은 그대로 두었다.
