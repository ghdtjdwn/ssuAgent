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
- `requires_session` 질문 3개(LMS 마감 과제, 강의자료 요약, 강의계획서 평가 비율)는 로그인한 사용자의
  ssuMCP session id를 담은 파일을 `--mcp-session-file`로 줄 때만 돌고, 없으면 건너뛴다. session은 그
  질문에만 쓰고 출력하지 않는다. 읽기 도구만 쓰며 내보내기·승인 도구가 실행되면 실패로 채점한다.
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

### Evidence record — 2026-12-03 (LMS 읽기, 운영 MCP, 소유자 LMS session)

`claude-haiku-5-5` effort low, `requires_session` 질문 3개.

- 결과는 3/3 통과다. 질문당 지연은 7.06s, 30.05s, 5.49s이고 합계 비용은 $0.0861이다.
- 강의자료 요약에서는 Haiku 호출이 응답 대기 10초 제한에 걸려 `claude-sonnet-5-5`가 이어받았다.
  - 본문 3쪽을 읽었고, 그 turn의 비용이 $0.084였다.
  - turn 비용 상한(0.15달러) 아래다.
- 같은 날 앞선 시도에서 두 자료를 동시에 읽자 ssuMCP가 한쪽에 `BUSY`를 돌려줬다. 이 때문에 본문 읽기를
  한 번에 하나씩 실행하도록 바꿨다.
- Haiku 대체가 일어난 원인을 따로 쟀다. 같은 요약 질문을 Haiku로 10회 돌렸다.
  - LMS agent 호출 30회의 첫 chunk는 0.49~1.14초, chunk 사이 최대 간격은 0.84초였다. 대체는 0회였다.
  - 그래서 위 대체는 긴 입력 때문이 아니라 첫 LMS 호출의 일시적 지연이었다. LMS 전용 timeout은 두지 않았다
    (ADR 0030 결정 12).
  - 같은 측정의 첫 5회 중 4회는 요약이 연결 안내 문장으로 바뀌었다. 강의 내용의 "버튼을 클릭"을 로그인 안내로
    오인한 검사 때문이었고, 고친 뒤 5회는 모두 정상이었다.
- 강의계획서 질문에서는 그 과목의 강의계획서 본문이 외부 콘텐츠 링크뿐이었다. 모델은 평가 비율을 확인할 수
  없다고 답했다.
