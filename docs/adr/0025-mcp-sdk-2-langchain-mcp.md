# ADR 0025 - MCP SDK 2.x와 `langchain.mcp`로 전환

| 항목 | 내용 |
|---|---|
| 날짜 | 2026-11-29 |
| 상태 | Accepted |
| 범위 | `pyproject.toml`, `ssu_agent/mcp_client.py`, `ssu_agent/main.py`, `ssu_agent/supervisor/graph.py` |
| 관련 | [ADR 0014](0014-mcp-connection-resilience.md), [ADR 0016](0016-mcp-content-block-hitl-unwrap.md) |

## 배경

`langchain-mcp-adapters` 0.3.2는 `mcp<2.0.0`으로 상한을 두었고, 0.3.1 이하는 상한이 없어도
MCP SDK 2.x에서 `mcp.shared.context.RequestContext` import가 실패한다(Dependabot #102 CI). upstream은
이 패키지를 더 이상 유지보수하지 않으며 `langchain[mcp]`의 `langchain.mcp`(FastMCP 기반)로 이전을 안내한다.

## 결정

1. `langchain-mcp-adapters`를 제거하고 `langchain[mcp]>=1.5,<1.6`, `mcp>=2.3.0,<3`을 사용한다.
2. `create_mcp_client()`는 `StreamableHttpTransport(SSUMCP_URL)`를 명시한 FastMCP `Client`를
   `MCPAdapter`로 감싸 반환하고, 호출부는 `get_tools()` 대신 `list_tools()`를 쓴다. 문자열 target의
   transport 추론에 기대지 않는다.
3. MCP SDK 2.x transport는 `httpx2`를 쓰므로 재시도·로그 분류는 `httpx`와 `httpx2` 예외를 모두 본다.
   `McpError`는 SDK 2.x 이름인 `MCPError`로 바꾼다. 재시도 조건(ADR 0014)은 그대로다.

## 결과

- tool 결과는 `langchain-mcp-adapters`와 같은 content block 목록이고 `isError=True` 결과도 같은 방식으로
  error content가 된다. ADR 0016의 unwrap 경로는 바뀌지 않는다.
- `MCPAdapter`는 elicitation capability를 광고하지만 ssuMCP는 elicitation을 요청하지 않는다.
- `langchain.mcp`는 beta여서 import 시 `LangChainBetaWarning`을 한 번 남기고 API가 바뀔 수 있다.
  `langchain` minor 상향 때 이 모듈의 변경을 확인한다.
