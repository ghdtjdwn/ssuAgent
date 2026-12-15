from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable
from importlib.metadata import version
from typing import Any

import httpx
import httpx2
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport
from langchain.mcp import MCPAdapter
from langchain_core.callbacks.manager import AsyncCallbackManagerForToolRun
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from mcp.shared.exceptions import MCPError
from mcp.types import CONNECTION_CLOSED, Implementation
from pydantic import PrivateAttr

from ssu_agent import config

logger = logging.getLogger(__name__)


_DEFAULT_RETRY_BACKOFF_SECONDS = 0.1
_RETRYABLE_HTTP_STATUS_CODES = {502, 503, 504}
_RETRYABLE_MCP_ERROR_MESSAGES = (
    "connection closed",
    "session terminated",
    "session not found",
    "session expired",
    "invalid or expired session",
    "timed out while waiting for response",
)
# The MCP 2.x SDK transport is built on httpx2; httpx stays for other HTTP paths.
_HTTPX_TRANSPORT_EXCEPTIONS = tuple(
    getattr(module, name)
    for module in (httpx, httpx2)
    for name in (
        "ConnectError",
        "ReadError",
        "RemoteProtocolError",
        "ConnectTimeout",
        "ReadTimeout",
        "WriteError",
        "WriteTimeout",
        "PoolTimeout",
    )
)
_HTTP_STATUS_ERRORS = (httpx.HTTPStatusError, httpx2.HTTPStatusError)


def create_mcp_client(*, timeout_seconds: float | None = None) -> MCPAdapter:
    return MCPAdapter(
        Client(
            StreamableHttpTransport(config.SSUMCP_URL),
            name="ssuMCP",
            # Without this the server sees fastmcp's default name and cannot tell this
            # service's calls apart from any other fastmcp client in its usage metrics.
            client_info=Implementation(name="ssuAgent", version=version("ssu-agent")),
            timeout=timeout_seconds,
            init_timeout=timeout_seconds,
        )
    )


def wrap_mcp_tools_for_retry(tools: Iterable[BaseTool]) -> list[BaseTool]:
    return [wrap_mcp_tool_for_retry(tool) for tool in tools]


def wrap_mcp_tool_for_retry(
    tool: BaseTool,
    *,
    retry_backoff_seconds: float = _DEFAULT_RETRY_BACKOFF_SECONDS,
) -> BaseTool:
    # A lost response does not mean that the server did not commit the change.
    # Replaying even a prepare can supersede the action shown on the approval card.
    if tool.name.startswith(("prepare_", "confirm_", "logout_")) or tool.name in {
        "wait_for_library_seat",
        "cancel_library_wait",
        "export_all_lms_materials",
        "start_auth",
    }:
        return tool
    if isinstance(tool, _RetryingMCPTool):
        return tool
    return _RetryingMCPTool(tool, retry_backoff_seconds=retry_backoff_seconds)


def _is_retryable_mcp_transport_error(exc: BaseException) -> bool:
    for current in _walk_exception_tree(exc):
        if isinstance(current, _HTTPX_TRANSPORT_EXCEPTIONS):
            return True

        if isinstance(current, _HTTP_STATUS_ERRORS):
            response = current.response
            if response is not None and response.status_code in _RETRYABLE_HTTP_STATUS_CODES:
                return True

        if isinstance(current, MCPError):
            message = str(current).lower()
            code = current.error.code
            if code in {CONNECTION_CLOSED, httpx.codes.REQUEST_TIMEOUT}:
                return True
            if any(fragment in message for fragment in _RETRYABLE_MCP_ERROR_MESSAGES):
                return True

    return False


def _walk_exception_tree(exc: BaseException) -> Iterable[BaseException]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current

        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


def mcp_failure_log_fields(exc: BaseException) -> tuple[str, str]:
    """Return bounded message-free diagnostics for MCP transport logs."""
    exception_types: set[str] = set()
    http_statuses: set[int] = set()

    for current in _walk_exception_tree(exc):
        if not isinstance(current, BaseExceptionGroup):
            exception_types.add(type(current).__name__)
        if isinstance(current, _HTTP_STATUS_ERRORS):
            status = current.response.status_code
            if 100 <= status <= 599:
                http_statuses.add(status)

    type_field = ",".join(sorted(exception_types)[:4]) or type(exc).__name__
    status_field = ",".join(str(status) for status in sorted(http_statuses)[:4]) or "none"
    return type_field, status_field


class _RetryingMCPTool(BaseTool):
    _wrapped: BaseTool = PrivateAttr()
    _retry_backoff_seconds: float = PrivateAttr()

    def __init__(self, wrapped: BaseTool, *, retry_backoff_seconds: float) -> None:
        super().__init__(
            name=wrapped.name,
            description=wrapped.description,
            args_schema=wrapped.args_schema,
            return_direct=wrapped.return_direct,
            verbose=wrapped.verbose,
            callbacks=wrapped.callbacks,
            tags=wrapped.tags,
            metadata=wrapped.metadata,
            handle_tool_error=wrapped.handle_tool_error,
            handle_validation_error=wrapped.handle_validation_error,
            response_format=wrapped.response_format,
        )
        self._wrapped = wrapped
        self._retry_backoff_seconds = retry_backoff_seconds

    def _run(self, *args: Any, **kwargs: Any) -> Any:
        msg = "MCP retry wrapper supports async tool invocation only"
        raise NotImplementedError(msg)

    async def _arun(
        self,
        *args: Any,
        config: RunnableConfig | None = None,
        run_manager: AsyncCallbackManagerForToolRun | None = None,
        **kwargs: Any,
    ) -> Any:
        try:
            return await self._invoke_wrapped(args, kwargs, config, run_manager)
        except Exception as exc:
            if not _is_retryable_mcp_transport_error(exc):
                raise
            logger.warning(
                "Retrying MCP tool %s once after retryable transport failure: type=%s",
                self.name,
                type(exc).__name__,
            )

        await asyncio.sleep(self._retry_backoff_seconds)
        return await self._invoke_wrapped(args, kwargs, config, run_manager)

    async def _invoke_wrapped(
        self,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        config: RunnableConfig | None,
        run_manager: AsyncCallbackManagerForToolRun | None,
    ) -> Any:
        return await self._wrapped._arun(  # noqa: SLF001
            *args,
            config=config,
            run_manager=run_manager,
            **kwargs,
        )
