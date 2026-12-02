"""
LLM factory with multi-provider fallback.

Provider priority:
  0. Anthropic Claude (ANTHROPIC_MODEL, default claude-haiku-4-5) — optional;
     joins the sequence first only when ANTHROPIC_API_KEY is set (ADR 0015).
     Without the key the sequence starts at 1.
  1. Groq (GROQ_MODEL, default openai/gpt-oss-120b)
  2. Google Gemini (GEMINI_MODEL)
  3. OpenRouter (OPENROUTER_MODEL, default openrouter/free — a router slug that
     picks a currently free model; specific :free slugs get withdrawn)
Only configured providers are instantiated; the order is configuration-driven
and does not claim a cost or accuracy advantage.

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

from langchain_core.language_models import BaseChatModel

from ssu_agent import config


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


def get_llm_sequence() -> list[BaseChatModel]:
    """Return LLMs in priority order for per-request fallback loops."""
    llms: list[BaseChatModel] = []

    if config.ANTHROPIC_API_KEY:
        from langchain_anthropic import ChatAnthropic

        llms.append(
            ChatAnthropic(
                model=config.ANTHROPIC_MODEL,
                api_key=config.ANTHROPIC_API_KEY,
                max_tokens=2048,
                # The low-tier paid key 429s under normal prod load; the SDK
                # honors Retry-After between retries, so a few retries here
                # ride out a transient rate limit instead of immediately
                # falling through to the free provider chain.
                max_retries=3,
            )
        )

    if config.GROQ_API_KEY:
        from langchain_groq import ChatGroq

        llms.append(
            ChatGroq(
                model=config.GROQ_MODEL,
                api_key=config.GROQ_API_KEY,
                # The SDK sleeps for Retry-After before a retry; on the free tier's
                # per-minute token limit that was up to 46s per 429 in prod, which
                # held the turn past the web proxy's 60s limit. Fall through instead.
                max_retries=0,
            )
        )

    if config.GOOGLE_API_KEY:
        from langchain_google_genai import ChatGoogleGenerativeAI

        llms.append(
            ChatGoogleGenerativeAI(
                model=config.GEMINI_MODEL,
                google_api_key=config.GOOGLE_API_KEY,
                max_retries=1,
            )
        )

    if config.OPENROUTER_API_KEY:
        from langchain_openai import ChatOpenAI

        llms.append(
            ChatOpenAI(
                model=config.OPENROUTER_MODEL,
                base_url="https://openrouter.ai/api/v1",
                api_key=config.OPENROUTER_API_KEY,
                max_retries=1,
            )
        )

    return llms


def create_llm() -> BaseChatModel:
    """Return the highest-priority available LLM (for static agent builds)."""
    sequence = get_llm_sequence()
    if not sequence:
        raise RuntimeError(
            "No LLM provider API key configured "
            "(set ANTHROPIC_API_KEY / GROQ_API_KEY / GOOGLE_API_KEY / OPENROUTER_API_KEY)"
        )
    return sequence[0]
