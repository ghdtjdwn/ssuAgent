import asyncio

import pytest

from ssu_agent.supervisor.state import bind_request_mcp_session_id, request_mcp_session_id


async def _bound_stream():
    with bind_request_mcp_session_id("sid-a"):
        yield request_mcp_session_id({})
        yield "never"


@pytest.mark.asyncio
async def test_generator_closed_from_another_task_does_not_raise_or_leak():
    gen = _bound_stream()

    async def start():
        assert await anext(gen) == "sid-a"

    await asyncio.create_task(start())  # binding is set inside this task's context
    await asyncio.create_task(gen.aclose())  # cleanup runs in a different context

    assert request_mcp_session_id({"mcp_session_id": "state"}) == "state"


@pytest.mark.asyncio
async def test_same_context_exit_restores_previous_binding():
    with bind_request_mcp_session_id("outer"):
        with bind_request_mcp_session_id("inner"):
            assert request_mcp_session_id({}) == "inner"
        assert request_mcp_session_id({}) == "outer"
