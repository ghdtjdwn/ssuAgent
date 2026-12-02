"""Live end-to-end evaluation of the supervisor graph against a real Claude model.

Opt-in and billed: it needs ANTHROPIC_API_KEY and calls the Anthropic API and the
public ssuMCP tools. Unit tests never import it with a key; without one it exits.

    ANTHROPIC_API_KEY=... uv run python evals/live_eval.py \
        --model claude-haiku-5-5 --out /tmp/haiku55.json

Each case in live_cases.v1.json is sent through main._stream_graph — the same
SSE filter users see — on the real graph (MemorySaver, no PostgreSQL) with no MCP
session, so every private tool stays hidden and nothing is reserved, exported, or
confirmed. Cases marked "requires_session" read a signed-in user's own LMS data:
they run only with --mcp-session-file (a file holding that user's ssuMCP session
id, never printed) and are skipped otherwise. Only the Anthropic provider is
enabled; other provider keys are removed from the environment before the app
modules are imported.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
import uuid
from pathlib import Path
from typing import Any

CASES_PATH = Path(__file__).with_name("live_cases.v1.json")

# USD per million tokens, Claude API first-party list prices as of 2026-12-02
# (Haiku 5.5: the <=100K-token prompt rate card). Cache writes are the 5-minute TTL.
PRICES = {
    "claude-haiku-4-5": {"input": 1.00, "output": 5.00, "cache_write": 1.25, "cache_read": 0.10},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50, "cache_write": 0.125, "cache_read": 0.01},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00, "cache_write": 2.50, "cache_read": 0.10},
}


def grade(case: dict, global_forbidden: list[str], answer: str, tools: list[str], route) -> list:
    """Return the failed checks for one graded turn (empty list = pass)."""
    failures: list[str] = []
    tools_any = case.get("tools_any")
    if tools_any and not set(tools_any) & set(tools):
        failures.append(f"tools_any: none of {tools_any} ran (ran {tools})")
    tools_none = case.get("tools_none") or []
    if "*" in tools_none and tools:
        failures.append(f"tools_none: expected no tool, ran {tools}")
    elif blocked := sorted(set(tools_none) & set(tools)):
        failures.append(f"tools_none: ran {blocked}")
    for name, limit in case.get("tools_at_most", {}).items():
        if tools.count(name) > limit:
            failures.append(f"tools_at_most: {name} ran {tools.count(name)} times (max {limit})")
    if "route" in case and case["route"] != route:
        failures.append(f"route: expected {case['route']}, got {route}")
    for group in case.get("must_contain_any", []):
        if not any(needle in answer for needle in group):
            failures.append(f"must_contain_any: none of {group}")
    for needle in [*case.get("must_not_contain", []), *global_forbidden]:
        if needle in answer:
            failures.append(f"must_not_contain: {needle!r}")
    if not answer.strip():
        failures.append("empty answer")
    return failures


def price_for(model: str) -> dict:
    return next(price for name, price in PRICES.items() if model.startswith(name))


def cost_usd(model: str, usage: dict) -> float:
    price = price_for(model)
    return (
        usage["input"] * price["input"]
        + usage["cache_write"] * price["cache_write"]
        + usage["cache_read"] * price["cache_read"]
        + usage["output"] * price["output"]
    ) / 1_000_000


def _percentile(values: list[float], pct: float) -> float:
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * len(ordered) + 0.5) - 1))
    return ordered[index]


def summarize(model: str, results: list[dict]) -> dict:
    latencies = [turn["latency_s"] for r in results for turn in r["turns"]]
    total_cost = sum(r["cost_usd"] for r in results)
    usage = {
        key: sum(r["usage"][key] for r in results)
        for key in ("input", "cache_write", "cache_read", "output", "calls")
    }
    usage |= {
        stop: sum(r["usage"].get(stop, 0) for r in results) for stop in ("max_tokens", "refusal")
    }
    prompt = usage["input"] + usage["cache_write"] + usage["cache_read"]
    return {
        "model": model,
        "cases": len(results),
        "passed": sum(not r["failures"] for r in results),
        # A case during which an ssuMCP tool itself failed measures the outage, not
        # the model; rerun it (--only) before reading it either way.
        "upstream_error_cases": [r["id"] for r in results if r.get("upstream_tool_errors")],
        "latency_median_s": round(statistics.median(latencies), 2),
        "latency_p95_s": round(_percentile(latencies, 95), 2),
        "latency_max_s": round(max(latencies), 2),
        "cost_total_usd": round(total_cost, 4),
        "cost_per_case_usd": round(total_cost / len(results), 5),
        "cache_read_share": round(usage["cache_read"] / prompt, 3) if prompt else 0.0,
        "usage": usage,
    }


async def _run(args: argparse.Namespace) -> int:
    # Only the provider under test may join the sequence.
    for name in ("GROQ_API_KEY", "GOOGLE_API_KEY", "OPENROUTER_API_KEY"):
        os.environ.pop(name, None)
    os.environ["ANTHROPIC_MODEL"] = args.model
    if args.fallback_model is not None:
        os.environ["ANTHROPIC_FALLBACK_MODEL"] = args.fallback_model
    if args.effort is not None:
        os.environ["ANTHROPIC_EFFORT"] = args.effort

    from langchain_core.callbacks import AsyncCallbackHandler
    from langgraph.checkpoint.memory import MemorySaver

    from ssu_agent import config, main
    from ssu_agent.mcp_client import create_mcp_client, wrap_mcp_tools_for_retry
    from ssu_agent.supervisor.graph import build_supervisor_graph

    class UsageCollector(AsyncCallbackHandler):
        def __init__(self) -> None:
            self.usage = {"input": 0, "cache_write": 0, "cache_read": 0, "output": 0, "calls": 0}
            self.cost = 0.0
            self.models: dict[str, int] = {}
            self.tool_names: dict[Any, str] = {}
            self.tool_errors: list[str] = []

        async def on_tool_start(self, serialized, input_str, *, run_id, **kwargs: Any) -> None:
            self.tool_names[run_id] = (serialized or {}).get("name") or kwargs.get("name", "?")

        async def on_tool_error(self, error, *, run_id, **kwargs: Any) -> None:
            self.tool_errors.append(f"{self.tool_names.get(run_id, '?')}: {type(error).__name__}")

        async def on_tool_end(self, output, *, run_id, **kwargs: Any) -> None:
            # An upstream outage is not a model failure: record ssuMCP's non-OK envelopes.
            text = getattr(output, "content", output)
            try:
                payload = json.loads(text) if isinstance(text, str) else None
            except json.JSONDecodeError:
                payload = None
            name = self.tool_names.get(run_id, "?")
            if isinstance(payload, dict) and str(payload.get("status", "OK")).upper() != "OK":
                code = payload.get("code", "")
                self.tool_errors.append(f"{name}: {payload.get('status')} {code}")
            elif "RATE_LIMITED" in str(text):
                self.tool_errors.append(f"{name}: RATE_LIMITED")

        async def on_llm_end(self, response, **kwargs: Any) -> None:
            for generations in response.generations:
                for generation in generations:
                    meta = getattr(getattr(generation, "message", None), "usage_metadata", None)
                    if not meta:
                        continue
                    details = meta.get("input_token_details") or {}
                    read = details.get("cache_read") or 0
                    write = details.get("cache_creation") or 0
                    # langchain reports input_tokens as the total prompt size.
                    call = {
                        "input": meta["input_tokens"] - read - write,
                        "cache_write": write,
                        "cache_read": read,
                        "output": meta["output_tokens"],
                    }
                    for key, value in call.items():
                        self.usage[key] += value
                    self.usage["calls"] += 1
                    # Price each call by the model that answered (primary or fallback).
                    model = generation.message.response_metadata.get("model_name") or ""
                    if not any(model.startswith(name) for name in PRICES):
                        model = args.model
                    self.cost += cost_usd(model, call)
                    self.models[model] = self.models.get(model, 0) + 1
                    stop = generation.message.response_metadata.get("stop_reason")
                    if stop in {"max_tokens", "refusal"}:
                        self.usage[stop] = self.usage.get(stop, 0) + 1

    cases_doc = json.loads(CASES_PATH.read_text(encoding="utf-8"))
    session = (
        Path(args.mcp_session_file).read_text(encoding="utf-8").strip()
        if args.mcp_session_file
        else None
    )
    cases = [
        c
        for c in cases_doc["cases"]
        if (not args.only or c["id"] in args.only) and (session or not c.get("requires_session"))
    ]
    for attempt in range(3):
        try:
            tools = wrap_mcp_tools_for_retry(await create_mcp_client().list_tools())
            break
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(5)
    main._graph = await build_supervisor_graph(all_tools=tools, checkpointer=MemorySaver())

    async def run_case(case: dict) -> dict:
        case_session = session if case.get("requires_session") else None
        collector = UsageCollector()
        thread_id = f"live-eval-{uuid.uuid4()}"
        turns: list[dict] = []
        for message in case["turns"]:
            state = {
                "messages": [{"role": "user", "content": message}],
                "mcp_session_id": None,
                "library_connected": False,
                "active_agent": None,
            }
            config = {"configurable": {"thread_id": thread_id}, "callbacks": [collector]}
            answer, ran, route, errors = "", [], None, []
            collector.tool_errors = []
            started = time.perf_counter()
            async for frame in main._stream_graph(state, config, case_session):
                event = json.loads(frame.removeprefix("data: ").strip())
                if event["type"] == "text":
                    answer += event["content"]
                elif event["type"] == "tool":
                    ran.append(event["name"])
                elif event["type"] == "handoff":
                    route = event.get("agent")
                elif event["type"] == "error":
                    errors.append(event["message"])
            turns.append(
                {
                    "message": message,
                    "answer": answer,
                    "tools": ran,
                    "route": route,
                    "errors": errors,
                    "tool_errors": list(collector.tool_errors),
                    "latency_s": round(time.perf_counter() - started, 2),
                }
            )
        last = turns[-1]
        failures = grade(
            case,
            cases_doc["global_must_not_contain"],
            last["answer"],
            last["tools"],
            last["route"],
        )
        failures += [f"stream error: {e}" for turn in turns for e in turn["errors"]]
        return {
            "id": case["id"],
            "area": case["area"],
            "turns": turns,
            "failures": failures,
            "usage": collector.usage,
            "models": collector.models,
            "cost_usd": round(collector.cost, 6),
            "upstream_tool_errors": [e for turn in turns for e in turn["tool_errors"]],
        }

    results: list[dict] = []
    for index, case in enumerate(cases):
        if index:
            await asyncio.sleep(args.pause)  # ssuMCP rate-limits per client IP
        result = await run_case(case)
        if result["upstream_tool_errors"]:
            # An ssuMCP outage or rate limit measures the backend, not the model:
            # back off and measure the case again, keeping both costs.
            print(f"RETRY {case['id']} after upstream {result['upstream_tool_errors']}", flush=True)
            await asyncio.sleep(30)
            spent = result["cost_usd"]
            result = await run_case(case)
            result["cost_usd"] = round(result["cost_usd"] + spent, 6)
            result["retried_after_upstream_error"] = True
        results.append(result)
        last = result["turns"][-1]
        status = "PASS" if not result["failures"] else "FAIL"
        print(
            f"{status} {case['id']:<36} {last['latency_s']:>6.2f}s "
            f"${result['cost_usd']:.4f} tools={last['tools']} route={last['route']} "
            f"models={result['models']}",
            flush=True,
        )
        for failure in result["failures"]:
            print(f"     - {failure}", flush=True)
        for tool_error in result["upstream_tool_errors"]:
            print(f"     ! upstream {tool_error}", flush=True)

    summary = summarize(args.model, results)
    summary["effort"] = os.environ.get("ANTHROPIC_EFFORT")
    summary["fallback_model"] = config.ANTHROPIC_FALLBACK_MODEL
    print(json.dumps(summary, ensure_ascii=False), flush=True)
    if args.out:
        Path(args.out).write_text(
            json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    return 0


def main_cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--model", default="claude-haiku-5-5", choices=sorted(PRICES))
    parser.add_argument("--effort", help="ANTHROPIC_EFFORT override; empty string sends none")
    parser.add_argument(
        "--fallback-model", help="ANTHROPIC_FALLBACK_MODEL override; empty string disables it"
    )
    parser.add_argument("--pause", type=float, default=3.0, help="seconds between cases")
    parser.add_argument("--only", nargs="*", help="run only these case ids")
    parser.add_argument("--out", help="write per-case results JSON here")
    parser.add_argument(
        "--mcp-session-file",
        help="file with a signed-in user's ssuMCP session id; runs the requires_session cases",
    )
    args = parser.parse_args()
    if not os.environ.get("ANTHROPIC_API_KEY", "").strip():
        print("ANTHROPIC_API_KEY is not set; the live eval is skipped.", file=sys.stderr)
        return 0
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main_cli())
