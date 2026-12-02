# ADR 0029 - 내부 metrics listener와 JSON 로그

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-12-02 |
| 상태 | Accepted |
| 범위 | `ssu_agent/observability.py`, `ssu_agent/main.py`, `ssu_agent/llm_factory.py`, `ssu_agent/usage.py`, `ssu_agent/config.py`, `pyproject.toml`, `tests/test_observability.py` |
| 관련 | [ADR 0027](0027-claude-only-provider-selection.md), [ADR 0028](0028-usage-ledger-limits-and-login-gate.md) |

## 배경

운영자는 채팅을 몇 명이 쓰는지, 어떤 경로와 도구가 쓰이는지, 비용·오류·지연이 어떤지를 dashboard와
알림으로 보려 한다. 수집기는 같은 Docker network의 Grafana Alloy다.

- Prometheus 형식 metrics를 30초마다 scrape한다.
- container stdout 로그를 Loki로 보낸다. 이때 JSON의 `level` 필드를 label로 쓴다.

이전 ssuAgent는 text 로그만 남기고 metrics가 없었다.

## 결정

1. **metrics는 별도 listener로 노출한다.** `prometheus_client.start_http_server`가 `METRICS_PORT`(기본 9464),
   `METRICS_BIND_ADDRESS`(기본 `0.0.0.0`)에서 metrics를 제공한다.
   - 공개 FastAPI app은 `/metrics`를 제공하지 않는다(테스트로 고정). 그래서 reverse proxy를 거치는 공개
     경로로는 metrics에 닿을 수 없다.
   - 9464는 compose에서 publish하지 않고, 같은 network의 수집기만 `http://ssu-agent:9464/metrics`로 읽는다.
     `METRICS_PORT=0`이면 listener를 열지 않는다.
   - listener를 열지 못해도(포트 사용 중 등) ERROR 로그만 남기고 서비스는 계속 시작한다.
2. **단일 process registry를 쓴다.** 이미지는 `uvicorn ssu_agent.main:app`을 worker 옵션 없이 한 process로
   실행한다. 그래서 기본 registry가 정확하고 multiprocess mode는 필요 없다. listener는 같은 process의
   daemon thread다.
3. **label 값은 닫힌 집합이다.** user ref, thread id, 학번, 메시지, 도구 인자는 label에 쓰지 않는다.
   - model은 요금표의 모델 이름 또는 `other`다.
   - tool은 처음 본 형식이 맞는 이름 64개까지만 쓰고, 나머지와 형식이 틀린 이름은 `other`다. MCP 목록은
     약 50개다.
   - 나머지 label은 모두 코드에 고정된 어휘다. 테스트는 registry의 모든 `ssuagent_*` 값을 이 어휘와
     대조한다.
4. **metrics 목록**: 단위와 label은 PR 본문의 표가 기준이다.
   - 턴: 수와 지연(route × outcome, 입장 거절 포함), 실행 중인 턴 수
   - 모델: 호출(model × ok/capacity/error), token(model × kind), 추정 비용(model), 대체 모델 처리
   - 도구: 호출(tool × ok/tool_error/exception), MCP 예외(kind)
   - HITL: interrupt·승인·취소
   - 요청 거절: login_required, no_pending_action
   - 알림 전송, 사용량 저장소 실패
   - 원장 gauge: 오늘 서비스 비용·턴·활성 사용자·한도 도달 사용자. 60초마다 `agent_usage_daily`에서 읽으므로
     재시작 뒤에도 하루 값이 유지된다.
   - 턴 지연 bucket은 live eval 측정값에서 골랐다(결정적 응답 약 0초, p50 2~6초, p95 12~21초, 최대
     27.7초, deadline 50초): 0.25, 0.5, 1, 2, 3, 5, 8, 12, 20, 30, 45, 60초.
5. **로그는 한 줄에 JSON 하나다.** `LOG_FORMAT`(기본 `json`, `text` 가능).
   - 필드: `ts`(UTC ISO8601), `level`(소문자), `logger`, `msg`, 그리고 턴 안의 기록이면 `turn_id`.
   - `turn_id`는 턴마다 새로 만든 난수이며 사용자 식별자에서 만들지 않는다.
   - 예외는 `exc_type`만 남기고 traceback은 남기지 않는다. 예외 문자열에 도구 인자가 실릴 수 있어서이며,
     기존 로그 정책과 같다.
   - uvicorn의 자체 handler에도 같은 formatter를 적용해 stdout의 모든 log line이 같은 형식이다. 예외는
     import 시점의 Python warning 한 줄이다.
6. **의존성**: `prometheus-client`를 추가한다. exposition 형식, histogram, HTTP listener를 직접 구현하지 않기
   위해서이며, 의존성 없는 순수 Python 패키지다.

## 도출하지 못한 것

- 응답 도중 실패한 모델 호출의 token은 usage가 오지 않아 세지 못한다(ADR 0028과 같음).
- 하위 agent loop는 도구를 bare args로 호출한다. 그래서 ssuMCP의 `isError` 결과는 JSON 봉투의 `status`가
  `OK`가 아닐 때만 `tool_error`로 구분되고, 그 밖의 오류 문장 결과는 `ok`로 센다. supervisor의 도구 호출은
  `ToolMessage.status`로 정확히 구분한다.
- 턴 밖의 MCP 오류(`/healthz/deep`)는 세지 않는다.

## 결과

- 수집기는 network 안에서 9464만 읽으면 되고, 공개 port와 reverse proxy 설정은 바뀌지 않는다.
- dashboard와 알림 규칙은 PR 본문 표의 이름과 label을 계약으로 삼는다. 이름을 바꾸려면 이 ADR을 갱신한다.
