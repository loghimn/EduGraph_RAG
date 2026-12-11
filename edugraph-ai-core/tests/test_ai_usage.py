from contextlib import asynccontextmanager
import asyncio
from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import ai_usage as reports
from app.core import ai_usage
from app.core.llm import LLMClient


@pytest.mark.asyncio
@pytest.mark.parametrize("feature", ["document_ingestion", "document_review"])
async def test_document_routes_keep_document_identity_in_background_usage(monkeypatch, feature):
    from app.api import ingest as routes
    from app.core.document_tasks import DocumentTasks
    from app.schemas.ingest import IngestRequest, UpdateDraftRequest

    registry = DocumentTasks()
    release = asyncio.Event()
    write = AsyncMock()
    monkeypatch.setattr(ai_usage, "_write", write)

    async def work():
        await release.wait()
        call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
        await call.complete(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2)))

    async def ingest(req):
        registry.start(req.document_id, work)
        return {"status": "processing"}

    async def review(doc_id, *args):
        registry.start(doc_id, work)
        return {"status": "processing"}

    monkeypatch.setattr(routes.service, "ingest_document", ingest)
    monkeypatch.setattr(routes.document_review, "update_draft", review)
    for doc_id in ("101", "102"):
        if feature == "document_ingestion":
            await routes.ingest_document(IngestRequest(document_id=doc_id, course_id="26", user_id="4"),
                                         ai_usage.settings.INTERNAL_API_KEY)
        else:
            await routes.update_document_draft(doc_id, UpdateDraftRequest(review_id="review-1"),
                                               "26", "4", ai_usage.settings.INTERNAL_API_KEY)
    assert ai_usage.actor.get().document_id is None
    release.set()
    await asyncio.gather(*list(registry.tasks.values()))
    fields = [entry.kwargs["fields"] for entry in write.await_args_list]
    assert {item["document_id"] for item in fields} == {"101", "102"}
    assert all(item["feature"] == feature and item["user_id"] == "4" for item in fields)
    assert len([item for item in fields if item["status"] == "priced"]) == 2


def test_prices_cached_input_and_output_including_reasoning():
    usage = SimpleNamespace(
        prompt_tokens=1_000, completion_tokens=300,
        prompt_tokens_details=SimpleNamespace(cached_tokens=200),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=120),
    )
    values = ai_usage.usage_values("openai", "gpt-5.4-mini-2026-03-17", usage)
    assert values["cost_nanos"] == 1_965_000
    assert (values["input_cost_nanos"], values["cached_input_cost_nanos"], values["output_cost_nanos"]) == (600_000, 15_000, 1_350_000)
    assert ai_usage.usage_values("openai", "unknown-model", usage)["cost_nanos"] is None
    assert ai_usage.usage_values("openai", "gpt-5.4-mini", None)["cost_nanos"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("provider,project,expected", [
    ("openai", " proj_current ", "proj_current"),
    ("openai", "", None),
    ("gemini", "proj_current", None),
])
async def test_usage_retains_project_at_call_start(monkeypatch, provider, project, expected):
    monkeypatch.setattr(ai_usage.settings, "OPENAI_USAGE_PROJECT_ID", project)
    write = AsyncMock()
    monkeypatch.setattr(ai_usage, "_write", write)
    call = await ai_usage.UsageCall.start(provider, "test-model")
    assert write.await_args.kwargs["fields"]["project_id"] == expected
    monkeypatch.setattr(ai_usage.settings, "OPENAI_USAGE_PROJECT_ID", "proj_next")
    await call.complete(SimpleNamespace(usage=None))
    assert write.await_args.kwargs["fields"]["project_id"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("thinking", [0, 120])
async def test_gemini_prices_visible_and_thinking_output_from_total_tokens(monkeypatch, thinking):
    from openai.types import CompletionUsage

    usage = CompletionUsage(prompt_tokens=1000, completion_tokens=300, total_tokens=1300 + thinking,
                            prompt_tokens_details={"cached_tokens": 200})
    write = AsyncMock()
    monkeypatch.setattr(ai_usage, "_write", write)
    call = await ai_usage.UsageCall.start("gemini", "gemini-2.5-flash")
    await call.complete(SimpleNamespace(usage=usage))
    fields = write.await_args.kwargs["fields"]
    assert fields["status"] == "priced"
    assert fields["output_tokens"] == 300 + thinking
    assert fields["output_cost_nanos"] == 750_000 + thinking * 2500
    assert fields["cost_nanos"] == 996_000 + thinking * 2500
    assert fields["input_cost_nanos"] == 240_000
    assert fields["cached_input_cost_nanos"] == 6_000
    assert sum(fields[key] for key in ("input_cost_nanos", "cached_input_cost_nanos", "output_cost_nanos")) == fields["cost_nanos"]


@pytest.mark.asyncio
@pytest.mark.parametrize("total", [None, -1, 1299, "1420", True])
async def test_gemini_unknown_thinking_count_is_not_stored_as_priced(monkeypatch, total):
    usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=300)
    if total is not None:
        usage.total_tokens = total
    write = AsyncMock()
    monkeypatch.setattr(ai_usage, "_write", write)
    call = await ai_usage.UsageCall.start("gemini", "gemini-2.5-flash")
    await call.complete(SimpleNamespace(usage=usage))
    fields = write.await_args.kwargs["fields"]
    assert fields["status"] == "unknown"
    assert fields["input_tokens"] == 1000
    assert fields["output_tokens"] is None
    assert fields["cost_nanos"] is None
    assert fields["output_cost_nanos"] is None
    assert fields["rates_usd_per_million"] is None


def test_known_tokens_remain_available_when_the_model_price_is_unknown():
    usage = SimpleNamespace(prompt_tokens=100, completion_tokens=20,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=40))
    values = ai_usage.usage_values("openai", "unknown-model", usage)
    assert (values["input_tokens"], values["cached_input_tokens"], values["output_tokens"]) == (100, 40, 20)
    assert all(values[key] is None for key in (
        "cost_nanos", "input_cost_nanos", "cached_input_cost_nanos", "output_cost_nanos",
    ))


def test_fractional_nano_prices_keep_nonnegative_components_equal_to_the_total(monkeypatch):
    from decimal import Decimal
    monkeypatch.setattr(ai_usage.settings, "AI_USAGE_PRICES", {
        "openai:test": (Decimal("0.0005"), Decimal("0.0005"), Decimal("0.0005")),
    })
    usage = SimpleNamespace(prompt_tokens=2, completion_tokens=0,
                            prompt_tokens_details=SimpleNamespace(cached_tokens=1))
    values = ai_usage.usage_values("openai", "test", usage)
    parts = [values[key] for key in ("input_cost_nanos", "cached_input_cost_nanos", "output_cost_nanos")]
    assert values["cost_nanos"] == 1
    assert min(parts) >= 0
    assert sum(parts) == values["cost_nanos"]


def test_report_aggregates_tokens_without_double_counting_cache_and_preserves_unknowns():
    first, last = date(2026, 1, 1), date(2026, 1, 2)
    priced = {"cost": 1_965_000, "calls": 1, "unknown": 0,
              "input": 1000, "cached": 200, "output": 300,
              "input_cost": 600_000, "cached_cost": 15_000, "output_cost": 1_350_000,
              "unknown_tokens": 0, "unknown_breakdown": 0}
    missing = {"cost": 0, "calls": 1, "unknown": 1,
               "input": None, "cached": None, "output": None,
               "unknown_tokens": 1, "unknown_breakdown": 1}
    total = reports.totals({first: priced, last: missing}, first, last)
    assert total["tokens"] == {"input": 1000, "cachedInput": 200, "output": 300, "total": 1300, "unknownCalls": 1}
    assert total["costs"] == {"inputUsd": 0.0006, "cachedInputUsd": 0.000015, "outputUsd": 0.00135, "unknownCalls": 1}
    assert total["costUsd"] == pytest.approx(sum(total["costs"][key] for key in ("inputUsd", "cachedInputUsd", "outputUsd")))
    bucket = reports.series({first: priced, last: missing}, first, last, "month")[0]
    assert bucket["tokens"] == total["tokens"]
    assert bucket["costs"] == total["costs"]
    page = reports.grouped_page([{**priced, "userId": "12", "sessionId": "18"}])
    assert page["items"][0]["tokens"]["total"] == 1300
    assert page["items"][0]["costs"]["cachedInputUsd"] == 0.000015
    assert reports.aggregate([])["tokens"]["total"] == 0
    assert reports.aggregate([])["costs"]["unknownCalls"] == 0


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
    assert completed["fields"]["input_tokens"] == 20
    assert completed["fields"]["cached_input_tokens"] == 0
    assert completed["fields"]["output_tokens"] == 3
    assert completed["fields"]["input_cost_nanos"] == 15_000
    assert completed["fields"]["output_cost_nanos"] == 13_500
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
        [{"cost": 2_000_000, "calls": 2, "unknown": 1, "userId": "12", "documentId": "101"}],
        [{"cost": 2_000_000, "calls": 1, "unknown": 0, "feature": "chat"},
         {"cost": 0, "calls": 1, "unknown": 1, "feature": "document_ingestion"}],
    ))

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(execute_read=rows)

    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    app = FastAPI()
    app.include_router(reports.router)
    response = TestClient(app).get(
        "/internal/ai-usage?start=2026-10-01&end=2026-10-03&grain=week&compare=quarter"
        "&accounts_page=1&sessions_page=2&session_user=12&documents_page=3&document_user=13",
        headers={"X-Internal-Key": ai_usage.settings.INTERNAL_API_KEY},
    )
    assert response.status_code == 200
    report = response.json()
    assert report["today"]["costUsd"] == 0.003
    assert report["month"]["costUsd"] == 0.007
    assert report["selected"]["costUsd"] == 0.002
    assert report["series"] == [{
        "from": "2026-10-01", "to": "2026-10-03", **reports.summarize(2_000_000, 2, 1),
    }]
    assert report["previous"]["to"] == "2026-07-03"
    assert report["accounts"]["items"][0]["userId"] == "12"
    assert [(row["feature"], row["costUsd"]) for row in report["accounts"]["items"]] == [
        ("chat", 0.002), ("document_ingestion", 0),
    ]
    assert report["sessions"]["items"][0]["sessionId"] == "18"
    assert report["documents"]["items"][0]["documentId"] == "101"
    assert [(row["feature"], row["costUsd"]) for row in report["features"]] == [("chat", 0.002), ("document_ingestion", 0)]
    assert sum(row["calls"] for row in report["features"]) == report["selected"]["calls"]
    assert rows.await_args.args[-6:] == (1, 2, "12", None, 3, "13")


@pytest.mark.asyncio
async def test_task_filter_applies_to_totals_and_both_paginated_tables():
    tx = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(data=AsyncMock(return_value=[]))))
    first, last = date(2026, 1, 1), date(2026, 1, 15)
    await reports._report_rows(tx, {(first, last)}, first, last, 1, 2, "12", "chat", 3, "13")

    daily, accounts, sessions, documents = tx.run.await_args_list
    assert all(query.kwargs["feature"] == "chat" for query in (daily, accounts, sessions, documents))
    assert all("$feature" in query.args[0] for query in (daily, accounts, sessions, documents))
    assert accounts.kwargs["offset"] == 20
    assert sessions.kwargs["offset"] == 40
    assert sessions.kwargs["user"] == "12"
    assert documents.kwargs["offset"] == 60
    assert documents.kwargs["user"] == "13"
    assert "$user IS NULL OR u.user_id = $user" in documents.args[0]
    assert "user" not in accounts.kwargs and "user" not in daily.kwargs
    assert "u.document_id AS documentId" in documents.args[0]
    assert "u.feature IN ['document_ingestion', 'document_review']" in documents.args[0]
    assert "SKIP" not in daily.args[0] and "LIMIT" not in daily.args[0]
    assert "coalesce(u.feature, 'unknown') AS feature" in daily.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("completes_after_read", [False, True])
async def test_daily_and_features_share_materialized_observations(completes_after_read):
    first, middle, last = date(2026, 1, 1), date(2026, 1, 2), date(2026, 1, 3)
    rows = [
        {"day": first.isoformat(), "feature": "chat", "cost": 100, "calls": 1, "unknown": 0},
        {"day": middle.isoformat(), "feature": "chat", "cost": 200, "calls": 1, "unknown": 0,
         "input": 10, "cached": 2, "output": 4, "input_cost": 100, "cached_cost": 20, "output_cost": 80},
        {"day": middle.isoformat(), "feature": "unknown", "cost": 0, "calls": 1, "unknown": 1,
         "unknown_tokens": 1, "unknown_breakdown": 1},
        {"day": last.isoformat(), "feature": "chat", "cost": 300, "calls": 1, "unknown": 0},
    ]

    async def run(statement, **params):
        if statement != reports.DAILY:
            return SimpleNamespace(data=AsyncMock(return_value=[]))
        assert (params["start"], params["end"]) == (first.isoformat(), last.isoformat())
        observed = [row.copy() for row in rows]
        if completes_after_read:
            rows[2].update(cost=500, unknown=0, unknown_tokens=0, unknown_breakdown=0)
        return SimpleNamespace(data=AsyncMock(return_value=observed))

    tx = SimpleNamespace(run=AsyncMock(side_effect=run))
    daily, _, _, _, features = await reports._report_rows(
        tx, {(first, middle), (middle, last)}, middle, last, 0, 0, None, None,
    )
    assert sum(call.args[0] == reports.DAILY for call in tx.run.await_args_list) == 1
    assert [row["feature"] for row in features] == ["chat", "unknown"]
    selected = reports.totals(daily, middle, last)
    assert reports.aggregate(features) == selected
    assert selected["costUsd"] == 500 / ai_usage.USD_NANOS
    assert selected["calls"] == 3
    assert selected["unknownCalls"] == 1
    assert selected["tokens"]["total"] == 14
    assert selected["tokens"]["unknownCalls"] == 1
    assert reports.totals(daily, first, last)["calls"] == 4


@pytest.mark.asyncio
async def test_materialized_report_keeps_empty_features_empty():
    tx = SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(data=AsyncMock(return_value=[]))))
    day = date(2026, 1, 1)
    daily, _, _, _, features = await reports._report_rows(tx, {(day, day)}, day, day, 0, 0, None, None)
    assert daily == {}
    assert features == []
    assert reports.aggregate(features) == reports.totals(daily, day, day)
