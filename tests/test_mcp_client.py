from __future__ import annotations

import httpx
import httpx2
import pytest
from langchain_core.tools import StructuredTool, tool
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED

from ssu_agent.mcp_client import mcp_failure_log_fields, wrap_mcp_tool_for_retry
from ssu_agent.supervisor.graph import categorise_tools


@pytest.mark.asyncio
async def test_retry_wrapper_retries_transport_exception_once():
    calls = 0

    async def flaky_tool_impl() -> tuple[str, dict[str, str]]:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connection dropped")
        return "ok", {"raw": "ok"}

    flaky_tool = StructuredTool.from_function(
        coroutine=flaky_tool_impl,
        name="flaky_tool",
        description="Flaky MCP tool.",
        response_format="content_and_artifact",
    )

    wrapped = wrap_mcp_tool_for_retry(flaky_tool, retry_backoff_seconds=0)

    result = await wrapped.ainvoke({})

    assert result == "ok"
    assert calls == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        httpx2.ConnectError("connection dropped"),
        MCPError(CONNECTION_CLOSED, "Connection closed"),
    ],
)
async def test_retry_wrapper_retries_mcp_sdk_transport_failures(failure: Exception):
    calls = 0

    async def flaky_tool_impl() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise failure
        return "ok"

    flaky_tool = StructuredTool.from_function(
        coroutine=flaky_tool_impl,
        name="sdk_flaky_tool",
        description="MCP SDK 2.x transport failure fixture.",
    )

    assert await wrap_mcp_tool_for_retry(flaky_tool, retry_backoff_seconds=0).ainvoke({}) == "ok"
    assert calls == 2


@pytest.mark.asyncio
async def test_retry_wrapper_log_excludes_exception_secrets(monkeypatch: pytest.MonkeyPatch):
    fake_session_reference = "6aeb547f-b936-49de-a4dc-a8624c1318db"
    auth_url = "https://ssumcp.duckdns.org/api/mcp/auth/saint/start?state=private"
    calls = 0

    async def flaky_tool_impl() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ReadError(f"session={fake_session_reference} url={auth_url}")
        return "ok"

    flaky_tool = StructuredTool.from_function(
        coroutine=flaky_tool_impl,
        name="secret_bearing_tool",
        description="Retry logging fixture.",
    )
    wrapped = wrap_mcp_tool_for_retry(flaky_tool, retry_backoff_seconds=0)
    emitted: list[str] = []

    def capture_warning(message: str, *args, **kwargs) -> None:
        assert not kwargs.get("exc_info")
        emitted.append(message % args)

    monkeypatch.setattr("ssu_agent.mcp_client.logger.warning", capture_warning)

    assert await wrapped.ainvoke({}) == "ok"
    log_text = "\n".join(emitted)
    assert "secret_bearing_tool" in log_text
    assert "ReadError" in log_text
    assert fake_session_reference not in log_text
    assert auth_url not in log_text


@pytest.mark.asyncio
async def test_retry_wrapper_does_not_retry_non_transport_exception():
    calls = 0

    @tool
    async def bug_tool() -> str:
        """Tool with a non-transport bug."""
        nonlocal calls
        calls += 1
        raise ValueError("bad input")

    wrapped = wrap_mcp_tool_for_retry(bug_tool, retry_backoff_seconds=0)

    with pytest.raises(ValueError, match="bad input"):
        await wrapped.ainvoke({})

    assert calls == 1


def test_retry_wrapper_preserves_tool_identity_for_categorisation():
    @tool
    async def get_library_available_seats() -> str:
        """Library seat availability."""
        return "available"

    wrapped = wrap_mcp_tool_for_retry(get_library_available_seats)

    assert wrapped.name == get_library_available_seats.name
    assert wrapped.description == get_library_available_seats.description
    assert wrapped.args_schema is get_library_available_seats.args_schema

    cats = categorise_tools([wrapped])
    assert cats["library"] == [wrapped]


def test_failure_log_fields_flatten_groups_without_messages():
    secret = "private-session-reference"
    request = httpx.Request("POST", f"https://ssumcp.example/mcp?session={secret}")
    response = httpx.Response(429, request=request, text=secret)
    http_error = httpx.HTTPStatusError(
        f"rate limited for {secret}",
        request=request,
        response=response,
    )
    failure = ExceptionGroup(f"outer {secret}", [http_error, TimeoutError(secret)])

    exception_types, http_statuses = mcp_failure_log_fields(failure)

    assert exception_types == "HTTPStatusError,TimeoutError"
    assert http_statuses == "429"
    assert secret not in exception_types
    assert secret not in http_statuses


def test_mcp_client_identifies_itself_to_the_server():
    from ssu_agent.mcp_client import create_mcp_client

    adapter = create_mcp_client(timeout_seconds=1)

    # fastmcp keeps the handshake arguments here; client_info is what the server reads.
    assert adapter._client._session_kwargs["client_info"].name == "ssuAgent"


@pytest.mark.parametrize(
    "name",
    [
        "confirm_action",
        "prepare_reserve_library_seat",
        "wait_for_library_seat",
        "cancel_library_wait",
        "prepare_lms_material_export",
        "confirm_lms_material_export",
        "export_all_lms_materials",
    ],
)
async def test_write_is_not_replayed_when_response_is_lost(name):
    calls = 0

    async def uncertain_write() -> str:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("response lost")

    wrapped = wrap_mcp_tool_for_retry(
        StructuredTool.from_function(coroutine=uncertain_write, name=name, description="write"),
        retry_backoff_seconds=0,
    )
    with pytest.raises(httpx.ReadTimeout):
        await wrapped.ainvoke({})
    assert calls == 1


async def test_startup_discovery_is_bounded(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from ssu_agent import config, mcp_client
    from ssu_agent.supervisor.graph import build_supervisor_graph

    async def stuck():
        await asyncio.sleep(1)
        raise AssertionError("discovery did not stop")

    monkeypatch.setattr(config, "AGENT_TURN_DEADLINE_SECONDS", 0.02)
    monkeypatch.setattr(mcp_client, "create_mcp_client", lambda: SimpleNamespace(list_tools=stuck))
    with pytest.raises(TimeoutError):
        await build_supervisor_graph()
