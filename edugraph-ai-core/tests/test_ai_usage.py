from contextlib import asynccontextmanager
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import ai_usage as reports
from app.core import ai_usage
from app.core.llm import LLMClient


def test_prices_cached_input_and_output_including_reasoning():
    usage = SimpleNamespace(
        prompt_tokens=1_000, completion_tokens=300,
        prompt_tokens_details=SimpleNamespace(cached_tokens=200),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=120),
    )
    assert ai_usage.usage_values("openai", "gpt-5.4-mini-2026-03-17", usage)["cost_nanos"] == 1_965_000
    assert ai_usage.usage_values("gemini", "gemini-2.5-flash", usage)["cost_nanos"] == 996_000
    assert ai_usage.usage_values("openai", "unknown-model", usage)["cost_nanos"] is None
    assert ai_usage.usage_values("openai", "gpt-5.4-mini", None)["cost_nanos"] is None


@pytest.mark.parametrize(("end", "period", "expected"), [
    ("2026-01-07", "week", ("2026-01-05", "2026-01-07", "2025-12-29", "2025-12-31")),
    ("2026-03-31", "month", ("2026-03-01", "2026-03-31", "2026-02-01", "2026-02-28")),
    ("2026-10-07", "quarter", ("2026-10-01", "2026-10-07", "2026-07-01", "2026-07-07")),
    ("2024-02-29", "year", ("2024-01-01", "2024-02-29", "2023-01-01", "2023-03-01")),
])
def test_comparison_uses_calendar_periods_and_matching_elapsed_days(end, period, expected):
    current, previous = reports.comparison_ranges(date.fromisoformat(end), period)
    assert tuple(day.isoformat() for day in (*current, *previous)) == expected


def test_series_keeps_empty_and_unknown_buckets_distinct():
    daily = {date(2026, 1, 2): {"cost": 0, "calls": 1, "unknown": 1}}
    points = reports.series(daily, date(2026, 1, 1), date(2026, 1, 3), "day")
    assert [point["calls"] for point in points] == [0, 1, 0]
    assert [point["unknownCalls"] for point in points] == [0, 1, 0]


@pytest.mark.asyncio
async def test_stream_records_final_usage_and_attributes_each_call(monkeypatch):
    write = AsyncMock()
    monkeypatch.setattr(ai_usage, "_write", write)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    client = LLMClient()

    async def provider_stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello"))])
        yield SimpleNamespace(
            choices=[], model="gpt-5.4-mini", id="provider-response",
            usage=SimpleNamespace(prompt_tokens=20, completion_tokens=3),
        )

    create = AsyncMock(side_effect=lambda **kwargs: provider_stream())
    monkeypatch.setattr(client.openai_client.chat.completions, "create", create)
    with ai_usage.usage_actor("chat", "12", "42", "123"):
        assert [token async for token in client.generate_stream("test")] == ["Hello"]
    assert create.await_args.kwargs["stream_options"] == {"include_usage": True}
    opened, completed = (entry.kwargs for entry in write.await_args_list)
    assert opened["id"] == completed["id"]
    assert opened["fields"]["status"] == "unknown"
    assert completed["fields"]["cost_nanos"] == 28_500
    assert completed["fields"]["session_id"] == "123"
    assert completed["fields"]["user_id"] == "12"

    with ai_usage.usage_actor("chat", "99", "42", "124"):
        stream = client.generate_stream("test")
        assert await anext(stream) == "Hello"
        await stream.aclose()
    assert write.await_count == 3
    assert write.await_args.kwargs["fields"]["status"] == "unknown"
    assert write.await_args.kwargs["fields"]["session_id"] == "124"


def test_usage_report_requires_internal_key_and_rejects_backwards_dates():
    app = FastAPI()
    app.include_router(reports.router)
    client = TestClient(app)
    assert client.get("/internal/ai-usage", headers={"X-Internal-Key": "wrong"}).status_code == 403
    response = client.get(
        "/internal/ai-usage?start=2026-02-01&end=2026-01-01",
        headers={"X-Internal-Key": ai_usage.settings.INTERNAL_API_KEY},
    )
    assert response.status_code == 422
    response = client.get(
        "/internal/ai-usage?feature=invalid",
        headers={"X-Internal-Key": ai_usage.settings.INTERNAL_API_KEY},
    )
    assert response.status_code == 422


def test_usage_report_keeps_today_and_month_totals_independent_of_the_filter(monkeypatch):
    today = date(2026, 12, 10)
    selected = date(2026, 10, 3)
    monkeypatch.setattr(reports, "datetime", SimpleNamespace(
        now=lambda zone: datetime.combine(today, datetime.min.time(), zone),
    ))
    rows = AsyncMock(return_value=(
        {
            selected: {"cost": 2_000_000, "calls": 2, "unknown": 1},
            today: {"cost": 3_000_000, "calls": 1, "unknown": 0},
            date(2026, 12, 1): {"cost": 4_000_000, "calls": 1, "unknown": 0},
        },
        [
            {"cost": 2_000_000, "calls": 1, "unknown": 0, "userId": "12", "feature": "chat"},
            {"cost": 0, "calls": 1, "unknown": 1, "userId": "12", "feature": "document_ingestion"},
        ],
        [{"cost": 2_000_000, "calls": 2, "unknown": 1, "userId": "12", "sessionId": "18"}],
    ))

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(execute_read=rows)

    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    app = FastAPI()
    app.include_router(reports.router)
    response = TestClient(app).get(
        "/internal/ai-usage?start=2026-10-01&end=2026-10-03&grain=week&compare=quarter"
        "&accounts_page=1&sessions_page=2&session_user=12",
        headers={"X-Internal-Key": ai_usage.settings.INTERNAL_API_KEY},
    )
    assert response.status_code == 200
    report = response.json()
    assert report["today"]["costUsd"] == 0.003
    assert report["month"]["costUsd"] == 0.007
    assert report["selected"]["costUsd"] == 0.002
    assert report["series"] == [{
        "from": "2026-10-01", "to": "2026-10-03", "costUsd": 0.002, "calls": 2, "unknownCalls": 1,
    }]
    assert report["previous"]["to"] == "2026-07-03"
    assert report["accounts"]["items"][0]["userId"] == "12"
    assert [(row["feature"], row["costUsd"]) for row in report["accounts"]["items"]] == [
        ("chat", 0.002), ("document_ingestion", 0),
    ]
    assert report["sessions"]["items"][0]["sessionId"] == "18"
    assert rows.await_args.args[-4:] == (1, 2, "12", None)


@pytest.mark.asyncio
async def test_task_filter_applies_to_totals_and_both_paginated_tables():
    tx = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(data=AsyncMock(return_value=[]))))
    first, last = date(2026, 1, 1), date(2026, 1, 15)
    await reports._report_rows(tx, {(first, last)}, first, last, 1, 2, "12", "chat")

    daily, accounts, sessions = tx.run.await_args_list
    assert all(query.kwargs["feature"] == "chat" for query in (daily, accounts, sessions))
    assert all("$feature" in query.args[0] for query in (daily, accounts, sessions))
    assert accounts.kwargs["offset"] == 20
    assert sessions.kwargs["offset"] == 40
    assert sessions.kwargs["user"] == "12"
