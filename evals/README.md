# Evaluation corpora

## Supervisor routing contract

`routing_contract.v1.json` is the versioned, reviewable input set for
`tests/test_eval_routing.py`. It covers the real routing tools, their markers,
the marker parser, and the graph destination after a model has selected a tool.

Run it with:

```bash
uv run pytest tests/test_eval_routing.py
```

The test uses a fake chat model deliberately. It does not call a provider and
must not be reported as live-model routing accuracy. Live-model accuracy is
measured separately by the opt-in live eval below.

### Evidence record — 2026-07-18

- Corpus schema: `1.0`
- Cases: 9 total — 6 domain handoffs and 3 direct answers
- Failure taxonomy: wrong-domain handoff, missing marker, unregistered transfer
  tool, and unnecessary handoff
- Validation: all 12 routing-contract tests and the complete 306-test suite
  passed on this revision
- Delivery boundary: no external provider call, credential use, deployment,
  or live-model accuracy claim

## Live model eval

`live_cases.v1.json`과 `live_eval.py`는 위 계약 테스트와 달리 실제 모델을 측정한다. 질문을
`main._stream_graph`(사용자가 보는 SSE 필터)로 실제 supervisor graph에 보내고, 실제 Claude 모델과 운영
ssuMCP의 공개 읽기 도구를 호출한다. checkpointer는 `MemorySaver`이고 MCP session 없이 실행하므로 개인
도구는 모델에 보이지 않으며 로그인·예약·내보내기·승인은 일어나지 않는다. 다른 provider 키는 프로세스
환경에서 지운 뒤 실행한다.

```bash
ANTHROPIC_API_KEY=... uv run python evals/live_eval.py \
  --model claude-haiku-5-5 --effort low --out /tmp/live-haiku55.json
# 일부만: --only retake-max-grade calendar-follow-up
```

- 과금되는 호출이다. 키가 없으면 실행하지 않고 종료하며, pytest는 `tests/`만 수집하므로 단위 테스트는
  provider를 호출하지 않는다.
- 질문마다 마지막 턴을 `tools_any`/`tools_none`/`route`/`must_contain_any`/`must_not_contain`과 모든
  질문에 공통인 금지 문자열(session id, 로그인 URL, routing marker)로 채점한다. 기준은 출력을 보기 전에
  정했다.
- 요약에는 통과 수, 턴 지연 p50/p95, usage 기반 비용과 cache read 비율이 나온다. `upstream_error_cases`에
  오른 질문은 ssuMCP 도구 자체가 실패한 경우라 모델 결과로 읽지 말고 `--only`로 다시 돌린다.

### Evidence record — 2026-12-02

31개 질문(이후 32개), 운영 공개 MCP. 도구 오류가 난 질문은 MCP 회복 뒤 다시 돌린 결과로 바꿨다.

| 구성 | 통과 | p50 / p95 | 질문당 비용 | cache read |
|---|---|---|---|---|
| main, `claude-haiku-4-5` (변경 전 운영) | 28/31 | 5.17s / 17.41s | $0.0223 | 0% |
| main에서 모델만 `claude-haiku-5-5`로 교체 | 29/31 | 4.76s / 15.13s | $0.00183 | 0% |
| 이 변경, `claude-sonnet-5-5` effort low | 31/31 | 5.69s / 21.62s | $0.0241 | 71% |
| 이 변경, `claude-haiku-5-5` effort low (기본값) | 31/31 | 5.57s / 11.98s | $0.00079 | 81% |

최종 코드로 32문항(장학팀 공지 추가)을 다시 돌린 결과는 31/32, p50 5.12s / p95 20.07s, 질문당 $0.00091,
대체 모델 호출 0회다. 실패 1건은 의도한 연결 안내 문장이 금지 문자열에 걸린 경우다.

결정과 해석은 [ADR 0027](../docs/adr/0027-claude-only-provider-selection.md)에 있다.
