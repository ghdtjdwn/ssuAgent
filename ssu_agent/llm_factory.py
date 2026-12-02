"""
LLM factory with a configurable provider sequence.

LLM_PROVIDERS lists the providers, in order, that the per-agent fallback loops
try for each request (ADR 0027). The default is Claude only:
  anthropic   Anthropic Claude: ANTHROPIC_MODEL (default claude-haiku-5-5), then
              ANTHROPIC_FALLBACK_MODEL (default claude-sonnet-5-5, empty disables),
              both at ANTHROPIC_EFFORT (default low)
Setting LLM_PROVIDERS=anthropic,groq,gemini,openrouter restores the earlier
multi-provider chain (ADR 0004/0015) with the same per-provider settings:
  groq        Groq (GROQ_MODEL, default openai/gpt-oss-120b)
  gemini      Google Gemini (GEMINI_MODEL)
  openrouter  OpenRouter (OPENROUTER_MODEL, default openrouter/free — a router
              slug that picks a currently free model; specific :free slugs get
              withdrawn)
A selected provider without its API key is skipped with a warning; if that leaves
the sequence empty, create_llm raises with the selected names and missing keys.
Unknown names raise ValueError. The order is configuration-driven and does not
claim a cost or accuracy advantage.

Provider pricing, model availability, and organization-level quotas change
outside this repository. They are runtime constraints, not part of the tested
fallback-order contract.

NOTE: Use ChatGroq (not ChatOpenAI with Groq base_url) for Groq — the
generic ChatOpenAI wrapper serializes assistant content as a list of
content blocks, which Groq's API rejects with a 400 on the second tool
call turn. ChatGroq handles the string-content conversion internally.

NOTE: langchain_core's RunnableWithFallbacks has no bind_tools (re-checked
on 1.7.x), so with_fallbacks() breaks when create_react_agent calls
model.bind_tools() internally. Use get_llm_sequence() + per-agent retry loops
instead.
"""

from __future__ import annotations

import logging
from datetime import datetime

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import SystemMessage

from ssu_agent import config, observability, usage

logger = logging.getLogger(__name__)


# Statuses a provider returns when it is busy or briefly unavailable.
_CAPACITY_STATUS_CODES = {408, 409, 429}


def log_provider_failure(scope: str, provider: str, exc: Exception) -> None:
    """Log why a provider in the sequence failed before the loop tries the next one.

    The loops still fall through on every failure so the user gets an answer, but a
    rejected request (4xx other than timeout/conflict/rate limit) is a bug rather than
    a capacity problem, so it is logged as an error. Only Anthropic's own error
    message is kept: it names request fields, while other providers can echo
    generated text (Groq's failed_generation) that may hold a student's records.
    """
    status = getattr(exc, "status_code", None)
    rejected = (
        isinstance(status, int) and 400 <= status < 500 and status not in _CAPACITY_STATUS_CODES
    )
    capacity = not rejected and (
        isinstance(status, int)
        or any(word in type(exc).__name__ for word in ("Timeout", "Connection", "Overloaded"))
    )
    observability.record_llm_failure(provider.split()[-1], capacity=capacity)
    if rejected:
        import anthropic

        body = getattr(exc, "body", None)
        reason = ""
        if isinstance(exc, anthropic.APIStatusError) and isinstance(body, dict):
            error = body.get("error")
            reason = str(error.get("message", "")) if isinstance(error, dict) else ""
        logger.error(
            "[%s] provider=%s rejected the request: type=%s status=%d message=%.300s",
            scope,
            provider,
            type(exc).__name__,
            status,
            reason,
        )
        return
    logger.warning("[%s] provider=%s failed: type=%s", scope, provider, type(exc).__name__)


def log_fallback_served(scope: str, provider: str, position: int) -> None:
    """Record that a provider after the first one answered, so a lasting switch shows."""
    if position:
        logger.info("[%s] served by fallback provider=%s position=%d", scope, provider, position)
        observability.record_fallback_serve(scope, provider.split()[-1])


def chain_provider_failure(exc: Exception, previous: Exception | None) -> Exception:
    """Link a provider failure to the one before it.

    The fallback loops re-raise only the last provider's error, so a rate limit on
    an earlier provider followed by e.g. a 404 on the last one reached the client
    as a generic failure. Chaining keeps the whole history visible to
    main._is_capacity_error, which walks __cause__.
    """
    if previous is not None and exc.__cause__ is None:
        exc.__cause__ = previous
    return exc


# Claude models that reject output_config.effort with a 400 on every request.
_NO_EFFORT_MODEL_PREFIXES = (
    "claude-3",
    "claude-haiku-4",
    "claude-sonnet-4-5",
    "claude-sonnet-4-0",
    "claude-sonnet-4-2",
    "claude-opus-4-0",
    "claude-opus-4-1",
    "claude-opus-4-2",
)


def _anthropic(model: str) -> BaseChatModel:
    from langchain_anthropic import ChatAnthropic

    extra: dict = {}
    if config.ANTHROPIC_EFFORT and model.startswith(_NO_EFFORT_MODEL_PREFIXES):
        # Started anyway, every request would 400 and silently move to the fallback.
        raise ValueError(
            f"{model} does not accept ANTHROPIC_EFFORT={config.ANTHROPIC_EFFORT!r}; "
            "set ANTHROPIC_EFFORT to an empty value for this model"
        )
    if config.ANTHROPIC_EFFORT:
        # Explicit adaptive thinking keeps the default omitted display; leaving it
        # unset with an effort makes langchain-anthropic request summarized text.
        extra = {"effort": config.ANTHROPIC_EFFORT, "thinking": {"type": "adaptive"}}
    return ChatAnthropic(
        model=model,
        api_key=config.ANTHROPIC_API_KEY,
        # Thinking counts toward max_tokens, so this covers both; no call in the
        # live eval (evals/live_eval.py) stopped on it.
        max_tokens=4096,
        # The SDK sleeps for Retry-After (up to 60s) before a retry, which held turns
        # past the web proxy's 60s limit (ADR 0026). Fail fast to the next model
        # instead. Responses stream, so the timeout bounds a 10s stall between chunks
        # and leaves the fallback model time to answer (worst case in ADR 0027).
        max_retries=0,
        default_request_timeout=10,
        # Automatic caching moves a breakpoint to the end of each request, so every
        # model call in a tool loop reads the prefix the previous call wrote.
        model_kwargs={"cache_control": {"type": "ephemeral"}},
        **extra,
    )


def _groq() -> BaseChatModel:
    from langchain_groq import ChatGroq

    return ChatGroq(
        model=config.GROQ_MODEL,
        api_key=config.GROQ_API_KEY,
        # The SDK sleeps for Retry-After before a retry; on the free tier's
        # per-minute token limit that was up to 46s per 429 in prod, which
        # held the turn past the web proxy's 60s limit. Fall through instead.
        max_retries=0,
    )


def _gemini() -> BaseChatModel:
    from langchain_google_genai import ChatGoogleGenerativeAI

    return ChatGoogleGenerativeAI(
        model=config.GEMINI_MODEL,
        google_api_key=config.GOOGLE_API_KEY,
        max_retries=1,
    )


def _openrouter() -> BaseChatModel:
    from langchain_openai import ChatOpenAI

    return ChatOpenAI(
        model=config.OPENROUTER_MODEL,
        base_url="https://openrouter.ai/api/v1",
        api_key=config.OPENROUTER_API_KEY,
        max_retries=1,
    )


def system_message(llm: BaseChatModel, prompt: str) -> SystemMessage:
    """Return the system prompt, marked as a cache breakpoint for Claude.

    Tools render before the system prompt, so this breakpoint caches the static
    tools + system prefix that every request of the same agent shares. Other
    providers get the plain string they always received.
    """
    from langchain_anthropic import ChatAnthropic

    if not isinstance(llm, ChatAnthropic):
        return SystemMessage(content=prompt)
    return SystemMessage(
        content=[{"type": "text", "text": prompt, "cache_control": {"type": "ephemeral"}}]
    )


_WEEKDAYS = "월화수목금토일"


def now_message() -> SystemMessage:
    """The current date and time in KST, sent right after the cached system prompt.

    It changes every minute, so it must not sit inside the cached prefix: placed
    after the prompt's cache breakpoint it leaves the tools + prompt cache intact
    and adds only its own few uncached tokens to each call.
    """
    now = datetime.now(usage.KST)
    return SystemMessage(
        content=f"현재 시각: {now:%Y-%m-%d} ({_WEEKDAYS[now.weekday()]}요일) {now:%H:%M} KST. "
        "오늘·내일·이번 주·마감까지 남은 날은 이 시각을 기준으로 계산하세요."
    )


def _anthropic_models() -> list[BaseChatModel]:
    models = [config.ANTHROPIC_MODEL]
    if config.ANTHROPIC_FALLBACK_MODEL and config.ANTHROPIC_FALLBACK_MODEL not in models:
        models.append(config.ANTHROPIC_FALLBACK_MODEL)
    return [_anthropic(model) for model in models]


# name -> (API key setting, builder returning that provider's models in order)
_PROVIDERS = {
    "anthropic": ("ANTHROPIC_API_KEY", _anthropic_models),
    "groq": ("GROQ_API_KEY", lambda: [_groq()]),
    "gemini": ("GOOGLE_API_KEY", lambda: [_gemini()]),
    "openrouter": ("OPENROUTER_API_KEY", lambda: [_openrouter()]),
}


def _selected_providers() -> tuple[str, ...]:
    unknown = [name for name in config.LLM_PROVIDERS if name not in _PROVIDERS]
    if unknown:
        raise ValueError(
            f"Unknown LLM_PROVIDERS entries {unknown}; choose from {sorted(_PROVIDERS)}"
        )
    return config.LLM_PROVIDERS


def get_llm_sequence() -> list[BaseChatModel]:
    """Return LLMs in LLM_PROVIDERS order for per-request fallback loops."""
    llms: list[BaseChatModel] = []
    for name in _selected_providers():
        key_name, build = _PROVIDERS[name]
        if not getattr(config, key_name):
            logger.warning("LLM provider %s is selected but %s is not set; skipped", name, key_name)
            continue
        llms.extend(build())
    return llms


def create_llm() -> BaseChatModel:
    """Return the highest-priority available LLM (for static agent builds)."""
    sequence = get_llm_sequence()
    if not sequence:
        selected = _selected_providers()
        missing = " / ".join(_PROVIDERS[name][0] for name in selected)
        raise RuntimeError(
            "No LLM provider API key configured: "
            f"LLM_PROVIDERS={','.join(selected)!r} needs {missing or 'at least one provider'}"
        )
    return sequence[0]
