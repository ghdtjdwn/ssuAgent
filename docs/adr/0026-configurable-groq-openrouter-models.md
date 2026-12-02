# ADR 0026 - Groq·OpenRouter 모델을 설정값으로 분리

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-12-02 |
| 상태 | Accepted |
| 범위 | `ssu_agent/config.py`, `ssu_agent/llm_factory.py`, `tests/test_llm_factory.py`, `.env.example`, `docs/configuration.md` |
| 관련 | [ADR 0004](0004-multi-provider-llm-fallback.md), [ADR 0015](0015-optional-anthropic-provider.md) |

## 배경

production에서 provider 4개 중 3개가 호출 불가였고, 사실상 Gemini 무료 한도만으로 응답하다
한도에 걸리면 모든 요청이 실패했다. provider를 직접 호출해 확인한 오류는 다음과 같다.

- Anthropic `claude-haiku-4-5`: 400, 크레딧 부족. 계정 결제 문제이며 코드 변경 대상이 아니다.
- Groq `llama-3.3-70b-versatile`: 404, 모델이 Groq에서 제거됨.
- OpenRouter `meta-llama/llama-3.3-70b-instruct:free`: 404, 무료로 제공되지 않음.
- Gemini `gemini-2.5-flash`: 정상.

Groq와 OpenRouter 모델 id가 코드에 고정되어 있어 모델이 사라지면 릴리스가 필요했다.

## 결정

1. `GROQ_MODEL`(기본 `openai/gpt-oss-120b`)과 `OPENROUTER_MODEL`(기본 `openrouter/free`)을
   `GEMINI_MODEL`, `ANTHROPIC_MODEL`처럼 환경 변수로 받는다. 둘 다 선택 사항이며 기본값만으로
   동작하므로 기존 배포 env 파일을 바꾸지 않아도 새 이미지가 새 모델을 쓴다.
2. 기본값은 production 컨테이너에서 한국어 prompt, tool call, ToolMessage, 한국어 최종 답변
   왕복으로 확인했다. `openrouter/free`는 그 시점에 무료이면서 요청 기능을 지원하는 모델을 고르는
   router slug라 특정 `:free` slug보다 제거에 강하다.
3. Anthropic provider, 모델 기본값, provider 순서는 바꾸지 않는다.

## 결과

- 다음 모델 제거는 env 값 변경으로 대응한다.
- `openrouter/free`는 실제 응답 모델이 시점마다 달라진다. tool-call 품질 편차는 provider fallback이
  흡수하며, 모델을 고정해야 하면 `OPENROUTER_MODEL`로 지정한다.
- 이전 모델 id를 적은 ADR 0004 본문은 당시 결정 기록으로 그대로 둔다.
- Groq는 `max_retries=0`으로 둔다. 무료 등급의 분당 토큰 한도에 걸리면 SDK가 `Retry-After`만큼
  기다린 뒤 재시도하는데, production에서 429 한 번에 최대 46초가 걸려 웹 프록시의 60초 제한을
  넘겼다. 재시도 없이 다음 provider로 넘긴다.
