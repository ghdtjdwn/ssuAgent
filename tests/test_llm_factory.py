"""
Tests for the LLM factory provider guarding.

Each provider must be gated by its own API key so an unset key never adds a
client that crashes at call time (the Gemini bug this fixes). config attributes
are monkeypatched so no real key/network is needed; client construction with a
dummy key is offline (langchain defers the network call to invoke time).
"""

from __future__ import annotations

import pytest

from ssu_agent import config, llm_factory

_FULL_CHAIN = ("anthropic", "groq", "gemini", "openrouter")


def _clear_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    # These tests cover the multi-provider chain, which LLM_PROVIDERS now opts into,
    # with one model per provider (the Claude fallback model has its own tests).
    monkeypatch.setattr(config, "LLM_PROVIDERS", _FULL_CHAIN)
    monkeypatch.setattr(config, "ANTHROPIC_FALLBACK_MODEL", "")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "")


def test_no_keys_returns_empty_sequence(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    assert llm_factory.get_llm_sequence() == []


def test_create_llm_raises_runtime_error_when_no_keys(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    with pytest.raises(RuntimeError, match="No LLM provider API key configured"):
        llm_factory.create_llm()


def test_only_gemini_key_yields_gemini_model(monkeypatch: pytest.MonkeyPatch):
    from langchain_google_genai import ChatGoogleGenerativeAI

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "test-google-key")

    sequence = llm_factory.get_llm_sequence()
    assert len(sequence) == 1
    assert isinstance(sequence[0], ChatGoogleGenerativeAI)
    # create_llm now succeeds because the sequence is non-empty.
    assert isinstance(llm_factory.create_llm(), ChatGoogleGenerativeAI)


def test_gemini_not_added_without_key(monkeypatch: pytest.MonkeyPatch):
    """Only Groq configured → sequence has exactly the Groq client."""
    from langchain_groq import ChatGroq

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")

    sequence = llm_factory.get_llm_sequence()
    assert len(sequence) == 1
    assert isinstance(sequence[0], ChatGroq)


def test_anthropic_key_prepends_claude_before_groq(monkeypatch: pytest.MonkeyPatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_groq import ChatGroq

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-4-5")
    monkeypatch.setattr(config, "ANTHROPIC_EFFORT", "")  # haiku-4-5 rejects effort
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")

    sequence = llm_factory.get_llm_sequence()
    assert [type(llm) for llm in sequence] == [ChatAnthropic, ChatGroq]
    assert hasattr(sequence[0], "bind_tools")


def test_all_keys_yield_groq_gemini_openrouter_in_order(monkeypatch: pytest.MonkeyPatch):
    """All three keys set → fallback priority is exactly Groq → Gemini → OpenRouter.

    Guards the explicit operational provider order without assuming a stable
    external quota; the OpenRouter client points at the OpenRouter base_url.
    """
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_groq import ChatGroq
    from langchain_openai import ChatOpenAI

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "test-openrouter-key")

    sequence = llm_factory.get_llm_sequence()
    assert [type(llm) for llm in sequence] == [ChatGroq, ChatGoogleGenerativeAI, ChatOpenAI]


def test_groq_and_openrouter_models_come_from_config(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(config, "GROQ_MODEL", "test/groq-model")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setattr(config, "OPENROUTER_MODEL", "test/openrouter-model")

    groq, openrouter = llm_factory.get_llm_sequence()
    assert groq.model_name == "test/groq-model"
    assert openrouter.model_name == "test/openrouter-model"


def test_default_groq_and_openrouter_models():
    assert config.GROQ_MODEL == "openai/gpt-oss-120b"
    assert config.OPENROUTER_MODEL == "openrouter/free"


def test_groq_does_not_retry_so_a_rate_limit_falls_through(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")

    (groq,) = llm_factory.get_llm_sequence()
    assert groq.max_retries == 0


def _all_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "ANTHROPIC_FALLBACK_MODEL", "")
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(config, "GOOGLE_API_KEY", "test-google-key")
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "test-openrouter-key")


def test_default_provider_selection_is_claude_only():
    assert config.LLM_PROVIDERS == ("anthropic",)


def test_claude_only_ignores_other_configured_keys(monkeypatch: pytest.MonkeyPatch):
    from langchain_anthropic import ChatAnthropic

    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic",))

    sequence = llm_factory.get_llm_sequence()
    assert [type(llm) for llm in sequence] == [ChatAnthropic]


def test_full_provider_list_restores_the_fallback_chain(monkeypatch: pytest.MonkeyPatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_google_genai import ChatGoogleGenerativeAI
    from langchain_groq import ChatGroq
    from langchain_openai import ChatOpenAI

    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", _FULL_CHAIN)

    sequence = llm_factory.get_llm_sequence()
    assert [type(llm) for llm in sequence] == [
        ChatAnthropic,
        ChatGroq,
        ChatGoogleGenerativeAI,
        ChatOpenAI,
    ]
    assert sequence[1].max_retries == 0


def test_provider_order_follows_the_setting(monkeypatch: pytest.MonkeyPatch):
    from langchain_anthropic import ChatAnthropic
    from langchain_google_genai import ChatGoogleGenerativeAI

    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("gemini", "anthropic"))

    sequence = llm_factory.get_llm_sequence()
    assert [type(llm) for llm in sequence] == [ChatGoogleGenerativeAI, ChatAnthropic]


def test_unknown_provider_name_fails_fast(monkeypatch: pytest.MonkeyPatch):
    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic", "claude"))

    with pytest.raises(ValueError, match="Unknown LLM_PROVIDERS entries \\['claude'\\]"):
        llm_factory.get_llm_sequence()


def test_selected_provider_without_key_is_reported(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic",))

    with pytest.raises(RuntimeError, match="LLM_PROVIDERS='anthropic' needs ANTHROPIC_API_KEY"):
        llm_factory.create_llm()


def test_anthropic_effort_sets_adaptive_thinking(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "ANTHROPIC_EFFORT", "low")

    (claude,) = llm_factory.get_llm_sequence()
    assert claude.reasoning_effort == "low"
    assert claude.thinking == {"type": "adaptive"}


def test_empty_anthropic_effort_sends_neither_effort_nor_thinking(
    monkeypatch: pytest.MonkeyPatch,
):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-4-5")
    monkeypatch.setattr(config, "ANTHROPIC_EFFORT", "")

    (claude,) = llm_factory.get_llm_sequence()
    assert claude.reasoning_effort is None
    assert claude.thinking is None


def test_claude_requests_use_prompt_caching(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")

    (claude,) = llm_factory.get_llm_sequence()
    assert claude.model_kwargs["cache_control"] == {"type": "ephemeral"}

    system = llm_factory.system_message(claude, "prompt")
    assert system.content == [
        {"type": "text", "text": "prompt", "cache_control": {"type": "ephemeral"}}
    ]


def test_current_time_follows_the_cached_prompt_in_the_claude_request(
    monkeypatch: pytest.MonkeyPatch,
):
    import re
    from datetime import datetime

    from langchain_core.messages import HumanMessage

    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    fixed = datetime(2026, 12, 2, 23, 41, tzinfo=llm_factory.usage.KST)
    monkeypatch.setattr(llm_factory, "datetime", type("Clock", (), {"now": lambda tz: fixed}))
    (claude,) = llm_factory.get_llm_sequence()

    payload = claude._get_request_payload(
        [
            llm_factory.system_message(claude, "prompt"),
            llm_factory.now_message(),
            HumanMessage(content="이번 주 마감 알려줘"),
        ]
    )

    first, second = payload["system"]
    # The cached prefix (tools + prompt) ends at the first block; the time is after it.
    assert first == {"type": "text", "text": "prompt", "cache_control": {"type": "ephemeral"}}
    assert "cache_control" not in second
    assert re.match(r"현재 시각: 2026-12-02 \(수요일\) 23:41 KST\.", second["text"])


def test_other_providers_get_a_plain_system_prompt(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "GROQ_API_KEY", "test-groq-key")

    (groq,) = llm_factory.get_llm_sequence()
    assert llm_factory.system_message(groq, "prompt").content == "prompt"


def test_claude_only_builds_primary_then_fallback_model(monkeypatch: pytest.MonkeyPatch):
    from langchain_anthropic import ChatAnthropic

    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic",))
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "ANTHROPIC_FALLBACK_MODEL", "claude-sonnet-5-5")

    sequence = llm_factory.get_llm_sequence()
    assert all(isinstance(llm, ChatAnthropic) for llm in sequence)
    assert [llm.model for llm in sequence] == ["claude-haiku-5-5", "claude-sonnet-5-5"]
    # Neither model sleeps on Retry-After, so the pair fits the 60s proxy limit.
    assert [llm.max_retries for llm in sequence] == [0, 0]
    assert [llm.default_request_timeout for llm in sequence] == [10, 10]


@pytest.mark.parametrize("fallback", ["", "claude-haiku-5-5"])
def test_empty_or_duplicate_fallback_builds_primary_only(
    monkeypatch: pytest.MonkeyPatch, fallback: str
):
    _all_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic",))
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-5-5")
    monkeypatch.setattr(config, "ANTHROPIC_FALLBACK_MODEL", fallback)

    assert [llm.model for llm in llm_factory.get_llm_sequence()] == ["claude-haiku-5-5"]


def test_default_fallback_model():
    assert config.ANTHROPIC_FALLBACK_MODEL == "claude-sonnet-5-5"


def test_rejected_request_logs_its_reason(caplog: pytest.LogCaptureFixture):
    import anthropic
    import httpx2

    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    claude_400 = anthropic.BadRequestError(
        "Error code: 400",
        response=httpx2.Response(400, request=request),
        body={"type": "error", "error": {"type": "invalid_request_error", "message": "bad param"}},
    )

    class GroqToolUseFailed(Exception):
        status_code = 400

    class Overloaded(Exception):
        status_code = 529

    with caplog.at_level("WARNING", logger="ssu_agent.llm_factory"):
        llm_factory.log_provider_failure("supervisor", "claude-haiku-5-5", claude_400)
        # Other providers can echo generated text (and student data) in the message.
        llm_factory.log_provider_failure(
            "supervisor", "groq", GroqToolUseFailed("failed_generation: 성적 A+ ...")
        )
        llm_factory.log_provider_failure("supervisor", "claude-haiku-5-5", Overloaded("busy"))

    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "ERROR",
            "[supervisor] provider=claude-haiku-5-5 rejected the request: "
            "type=BadRequestError status=400 message=bad param",
        ),
        (
            "ERROR",
            "[supervisor] provider=groq rejected the request: "
            "type=GroqToolUseFailed status=400 message=",
        ),
        ("WARNING", "[supervisor] provider=claude-haiku-5-5 failed: type=Overloaded"),
    ]


def test_effort_on_a_model_without_effort_fails_fast(monkeypatch: pytest.MonkeyPatch):
    _clear_keys(monkeypatch)
    monkeypatch.setattr(config, "LLM_PROVIDERS", ("anthropic",))
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(config, "ANTHROPIC_MODEL", "claude-haiku-4-5")
    monkeypatch.setattr(config, "ANTHROPIC_EFFORT", "low")

    with pytest.raises(ValueError, match="claude-haiku-4-5 does not accept ANTHROPIC_EFFORT"):
        llm_factory.get_llm_sequence()


def test_duplicate_provider_names_are_collapsed(monkeypatch: pytest.MonkeyPatch):
    import importlib

    monkeypatch.setenv("LLM_PROVIDERS", " Anthropic , anthropic ,groq")
    try:
        assert importlib.reload(config).LLM_PROVIDERS == ("anthropic", "groq")
    finally:
        monkeypatch.delenv("LLM_PROVIDERS")
        importlib.reload(config)
