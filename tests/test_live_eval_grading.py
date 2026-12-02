"""Offline checks for the opt-in live eval: its grader and its case file.

The live run itself calls a paid provider and is never part of pytest.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_EVALS = Path(__file__).parents[1] / "evals"
_spec = importlib.util.spec_from_file_location("live_eval", _EVALS / "live_eval.py")
live_eval = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(live_eval)

_KNOWN_KEYS = {
    "id",
    "area",
    "turns",
    "tools_any",
    "tools_none",
    "tools_at_most",
    "route",
    "must_contain_any",
    "must_not_contain",
    "requires_session",
}


def test_case_file_is_well_formed():
    doc = json.loads(live_eval.CASES_PATH.read_text(encoding="utf-8"))
    ids = [case["id"] for case in doc["cases"]]
    assert len(ids) == len(set(ids))
    for case in doc["cases"]:
        assert set(case) <= _KNOWN_KEYS, case["id"]
        assert case["turns"] and all(isinstance(turn, str) for turn in case["turns"])
        assert all(isinstance(group, list) for group in case.get("must_contain_any", []))


def test_grade_passes_when_every_check_holds():
    case = {
        "tools_any": ["get_today_meal"],
        "route": None,
        "must_contain_any": [["메뉴", "식단"]],
        "must_not_contain": ["http"],
    }
    assert live_eval.grade(case, ["ROUTE_TO"], "오늘 메뉴는 비빔밥", ["get_today_meal"], None) == []


def test_grade_reports_each_failed_check():
    case = {
        "tools_any": ["search_academic_policy_sources"],
        "tools_none": ["*"],
        "route": "academic",
        "must_contain_any": [["A-"]],
        "must_not_contain": ["접근할 수 없"],
    }
    failures = live_eval.grade(
        case,
        ["mcp_session"],
        "접근할 수 없어요 mcp_session",
        ["get_my_grades"],
        None,
    )
    assert len(failures) == 6
    assert any(f.startswith("tools_any") for f in failures)
    assert any(f.startswith("tools_none") for f in failures)
    assert any(f.startswith("route") for f in failures)
    assert any("mcp_session" in f for f in failures)


def test_grade_flags_an_empty_answer():
    assert live_eval.grade({}, [], "  ", [], None) == ["empty answer"]


def test_cost_uses_cache_rates():
    usage = {"input": 1_000_000, "cache_write": 1_000_000, "cache_read": 1_000_000, "output": 0}
    assert round(live_eval.cost_usd("claude-haiku-5-5", usage), 4) == 0.235


def test_grade_limits_repeated_tool_calls():
    case = {"tools_at_most": {"get_dorm_weekly_meal": 1}}
    tools = ["get_dorm_weekly_meal", "get_dorm_weekly_meal"]
    assert live_eval.grade(case, [], "차단", tools, None) == [
        "tools_at_most: get_dorm_weekly_meal ran 2 times (max 1)"
    ]
