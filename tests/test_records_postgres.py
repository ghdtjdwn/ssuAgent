"""PostgreSQL behaviour of access events, the conversation store and redaction (ADR 0030).

Runs only with ``SSUAGENT_TEST_DATABASE_URL`` pointing at a disposable database,
like tests/test_postgres_conversation_lifecycle.py.
"""

from __future__ import annotations

import argparse
import uuid

import pytest
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg_pool import AsyncConnectionPool

from ssu_agent import config, main, observability, privacy, records, usage
from tests.test_postgres_conversation_lifecycle import TEST_DATABASE_URL, requires_postgres
from tests.test_privacy import (
    COURSE_GRADE,
    FIRST_TURN,
    GPA,
    _turn,
    academic_graph,  # noqa: F401 - fixture
)

pytestmark = [requires_postgres, pytest.mark.asyncio]


@pytest.fixture
async def pool():
    async with AsyncConnectionPool(
        conninfo=TEST_DATABASE_URL,
        max_size=10,
        kwargs={"autocommit": True, "prepare_threshold": 0},
    ) as opened:
        await AsyncPostgresSaver(opened).setup()
        await main._setup_thread_owners(opened)
        yield opened


def _student() -> str:
    return str(uuid.uuid4().int)[:8]


async def _write(pool, request: records.ChatRequest, result: records.ChatResult) -> None:
    records.start(pool)
    try:
        records.record_chat(request, result)
    finally:
        await records.stop(timeout=5.0)


async def _rows(pool, sql: str, *params) -> list[tuple]:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(sql, params)
            return await cur.fetchall()


async def test_turn_writes_an_identifiable_event_and_its_conversation(pool, monkeypatch):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    student = _student()
    request = records.ChatRequest(
        principal=student, thread_id="t-1", question="학식 알려줘", geo_country="KR"
    )
    result = records.ChatResult(
        route="supervisor",
        outcome="ok",
        duration_ms=900,
        admitted=True,
        tools=["get_today_meal"],
        answer="오늘 학식은 비빔밥이에요.",
    )

    await _write(pool, request, result)

    [event] = await _rows(
        pool,
        "SELECT user_ref, type, action, outcome, status, ip_prefix, geo_country "
        "FROM agent_access_events WHERE student_id = %s",
        student,
    )
    assert event == (f"u:{usage.user_ref(student)}", "chat", "supervisor", "ok", "OK", "none", "KR")
    [conversation] = await _rows(
        pool,
        "SELECT thread_id, tools, content_stored, question, answer "
        "FROM agent_conversations WHERE student_id = %s",
        student,
    )
    assert conversation == ("t-1", ["get_today_meal"], True, "학식 알려줘", result.answer)


async def test_academic_lookup_turn_stores_no_text(pool):
    student = _student()
    result = records.ChatResult(
        route="academic",
        outcome="ok",
        admitted=True,
        tools=["get_auth_status", "get_my_grades"],
        answer=f"평점 {GPA}",
    )

    await _write(pool, records.ChatRequest(principal=student, question="내 성적"), result)

    [row] = await _rows(
        pool,
        "SELECT content_stored, question, answer, tools FROM agent_conversations "
        "WHERE student_id = %s",
        student,
    )
    assert row == (False, None, None, ["get_auth_status", "get_my_grades"])


async def test_refused_turn_writes_an_event_but_no_conversation(pool):
    student = _student()
    await _write(
        pool,
        records.ChatRequest(principal=student, question="안녕"),
        records.ChatResult(route="none", outcome="usage_limit_user"),
    )
    assert await _rows(
        pool, "SELECT outcome FROM agent_access_events WHERE student_id = %s", student
    ) == [("refused",)]
    assert not await _rows(pool, "SELECT 1 FROM agent_conversations WHERE student_id = %s", student)


async def test_retention_deletes_only_rows_past_a_year(pool, monkeypatch):
    student = _student()
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            for age in (400, 10):
                await cur.execute(
                    "INSERT INTO agent_conversations (ts, student_id, user_ref, route, outcome, "
                    "tools, content_stored) VALUES (now() - %s * interval '1 day', %s, 'anon', "
                    "'supervisor', 'ok', '{}', true)",
                    (age, student),
                )
    monkeypatch.setattr(config, "CHAT_LOG_RETENTION_DAYS", 365)

    assert await records.cleanup(pool) >= 1

    left = await _rows(
        pool,
        "SELECT (now() - ts) < interval '30 days' FROM agent_conversations WHERE student_id = %s",
        student,
    )
    assert left == [(True,)]


async def test_person_report_prints_text_only_on_request(pool, monkeypatch, capsys):
    monkeypatch.setattr(config, "DATABASE_URL", TEST_DATABASE_URL)
    student = _student()
    await _write(
        pool,
        records.ChatRequest(principal=student, thread_id="t-9", question="도서관 몇 시까지야?"),
        records.ChatResult(route="library", outcome="ok", admitted=True, answer="22시까지예요."),
    )

    await usage._cli(
        argparse.Namespace(command="person", student_id=student, days=7, show_text=False)
    )
    hidden = capsys.readouterr().out
    await usage._cli(
        argparse.Namespace(command="person", student_id=student, days=7, show_text=True)
    )
    shown = capsys.readouterr().out

    assert "access events (1)" in hidden and "conversations (1)" in hidden
    assert "도서관 몇 시까지야?" not in hidden and "22시까지예요." not in hidden
    assert "도서관 몇 시까지야?" in shown and "22시까지예요." in shown


async def test_forget_dry_run_counts_and_apply_deletes_everything(pool, monkeypatch, capsys):
    monkeypatch.setattr(config, "DATABASE_URL", TEST_DATABASE_URL)
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    student = _student()
    thread = f"forget-{uuid.uuid4()}"
    monkeypatch.setattr(main, "_pool", pool)
    await main.claim_or_verify_thread_owner(thread, None, student)
    saver = AsyncPostgresSaver(pool)
    from langgraph.checkpoint.base import empty_checkpoint

    await saver.aput(
        {"configurable": {"thread_id": thread, "checkpoint_ns": ""}}, empty_checkpoint(), {}, {}
    )
    ref = usage.user_ref(student)
    await usage.record_turn(pool, ref, usage.TurnUsage(), True, usage.kst_today())
    await _write(
        pool,
        records.ChatRequest(principal=student, thread_id=thread, question="q"),
        records.ChatResult(route="supervisor", outcome="ok", admitted=True, answer="a"),
    )

    await usage._cli(argparse.Namespace(command="forget", student_id=student, apply=False))
    dry = capsys.readouterr().out
    assert "dry run" in dry
    assert await _rows(pool, "SELECT 1 FROM agent_access_events WHERE student_id = %s", student)

    await usage._cli(argparse.Namespace(command="forget", student_id=student, apply=True))

    for sql, value in (
        ("SELECT 1 FROM agent_access_events WHERE student_id = %s", student),
        ("SELECT 1 FROM agent_conversations WHERE student_id = %s", student),
        ("SELECT 1 FROM agent_usage_daily WHERE user_ref = %s", usage.user_ref(student)),
        ("SELECT 1 FROM checkpoints WHERE thread_id = %s", thread),
    ):
        assert not await _rows(pool, sql, value), sql
    assert await _rows(
        pool, "SELECT owner, owner_kind FROM thread_owners WHERE thread_id = %s", thread
    ) == [(None, "deleted")]
    assert "threads                1" in dry


async def test_postgres_checkpoints_hold_no_grades_and_old_ones_can_be_purged(
    pool,
    academic_graph,  # noqa: F811
    capsys,
    monkeypatch,
):
    thread = f"grades-{uuid.uuid4()}"
    graph, _model = await academic_graph(list(FIRST_TURN), AsyncPostgresSaver(pool))

    events = await _turn(graph, "내 성적 알려줘", thread)

    assert GPA in "".join(e.get("content", "") for e in events)
    dump = await _rows(
        pool,
        "SELECT convert_to(checkpoint::text, 'UTF8') FROM checkpoints WHERE thread_id = %s "
        "UNION ALL SELECT blob FROM checkpoint_blobs WHERE thread_id = %s AND blob IS NOT NULL "
        "UNION ALL SELECT blob FROM checkpoint_writes WHERE thread_id = %s",
        thread,
        thread,
        thread,
    )
    stored = b"".join(bytes(row[0]) for row in dump)
    assert GPA.encode() not in stored and COURSE_GRADE.encode() not in stored
    assert privacy.REDACTED_ANSWER.encode() in stored
    # The academic sub-agent checkpoints under its own namespace, which the
    # one-time purge of pre-redaction threads relies on.
    assert await _rows(
        pool,
        "SELECT 1 FROM checkpoints WHERE thread_id = %s "
        "AND checkpoint_ns LIKE 'academic\\_agent:%%'",
        thread,
    )

    monkeypatch.setattr(config, "DATABASE_URL", TEST_DATABASE_URL)
    await usage._cli(argparse.Namespace(command="purge-academic-checkpoints", apply=False))
    assert await _rows(pool, "SELECT 1 FROM checkpoints WHERE thread_id = %s", thread)
    await usage._cli(argparse.Namespace(command="purge-academic-checkpoints", apply=True))
    assert not await _rows(pool, "SELECT 1 FROM checkpoints WHERE thread_id = %s", thread)
    assert "deleted checkpoints of" in capsys.readouterr().out


async def test_a_bad_row_cannot_take_the_batch_down(pool):
    """A NUL in a question is cleaned; a row the database still rejects fails alone."""
    students = [_student() for _ in range(3)]
    records.start(pool)
    try:
        records._db_queue.put_nowait(
            (records._INSERT_CONVERSATION_SQL, (None,) * 10, "conversation")  # NOT NULL fails
        )
        for index, student in enumerate(students):
            question = "hi\x00" if index == 1 else "hi"
            records.record_chat(
                records.ChatRequest(principal=student, question=question),
                records.ChatResult(route="supervisor", outcome="ok", admitted=True, answer="a"),
            )
        before = observability.RECORDS_DROPPED.labels("conversation", "write_failed")._value.get()
    finally:
        await records.stop(timeout=5.0)
    after = observability.RECORDS_DROPPED.labels("conversation", "write_failed")._value.get()

    stored = await _rows(
        pool,
        "SELECT question FROM agent_conversations WHERE student_id = ANY(%s)",
        students,
    )
    assert sorted(stored) == [("hi",)] * 3
    events = await _rows(
        pool, "SELECT count(*) FROM agent_access_events WHERE student_id = ANY(%s)", students
    )
    assert events == [(3,)]
    assert after - before == 1


async def test_forget_also_removes_pre_login_rows_of_the_persons_threads(pool, monkeypatch):
    monkeypatch.setattr(config, "USAGE_HMAC_KEY", "k" * 32)
    monkeypatch.setattr(main, "_pool", pool)
    student = _student()
    thread = f"anon-then-login-{uuid.uuid4()}"
    session = "session-before-login"
    await main.claim_or_verify_thread_owner(thread, session, None)
    await _write(
        pool,
        records.ChatRequest(principal=None, thread_id=thread, question="안녕"),
        records.ChatResult(route="supervisor", outcome="ok", admitted=True, answer="안녕하세요"),
    )
    await main.claim_or_verify_thread_owner(thread, session, student)  # signs in: rebound

    async with pool.connection() as conn:
        counts = await records.forget(conn, student, apply=True)

    assert counts["agent_conversations"] == 1 and counts["agent_access_events"] == 1
    assert not await _rows(pool, "SELECT 1 FROM agent_conversations WHERE thread_id = %s", thread)


async def test_contract_columns_union_with_ssumcp_and_views_answer(pool):
    student = _student()
    await _write(
        pool,
        records.ChatRequest(principal=student, thread_id="t-u"),
        records.ChatResult(route="none", outcome="ok"),
    )
    # The documented shared-column query (docs/privacy.md) runs against this table.
    rows = await _rows(
        pool,
        "SELECT ts, service, type, channel, student_id, NULL::varchar AS name, "
        "NULL::varchar AS major, user_ref, session, client, provider, action, outcome, status, "
        "duration_ms, ip_prefix, geo_country, geo_city, geo_lat, geo_lon, net_org, via, ua, rid, "
        "tokens, cost_usd FROM agent_access_events WHERE student_id = %s",
        student,
    )
    assert len(rows) == 1 and rows[0][15:18] == ("none", "none", "none")
    [person] = await _rows(
        pool, "SELECT turns FROM agent_access_people WHERE student_id = %s", student
    )
    assert person == (1,)
    assert await _rows(pool, "SELECT people FROM agent_access_daily_actives LIMIT 1")
    assert await _rows(pool, "SELECT people FROM agent_access_monthly_actives LIMIT 1")
