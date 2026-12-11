import asyncio
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pydantic import SecretStr
from app.api.openai_reports import router
from app.services import openai_reports as reports

UTC = timezone.utc
DAY = int(datetime(2026, 12, 10, tzinfo=UTC).timestamp())


@pytest.fixture(autouse=True)
def configuration(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 11, 12, tzinfo=UTC).astimezone(tz or UTC)
    monkeypatch.setattr(reports, "datetime", Clock)
    monkeypatch.setattr(reports.settings, "OPENAI_ADMIN_KEY", SecretStr("secret-admin-test"))
    monkeypatch.setattr(reports.settings, "OPENAI_USAGE_PROJECT_ID", "proj_test")
    monkeypatch.setattr(reports, "_cache", {})
    monkeypatch.setattr(reports, "_lock", asyncio.Lock())


def mock_http(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(reports.httpx, "AsyncClient", lambda **kwargs: original(**kwargs, transport=httpx.MockTransport(handler)))


def cost(value, project="proj_test"):
    return {"project_id": project, "line_item": "model input", "amount": {"value": value, "currency": "usd"}}


def usage(input_tokens=100, cached=30, output=20):
    return {"project_id": "proj_test", "model": "gpt-test", "input_tokens": input_tokens,
            "input_cached_tokens": cached, "output_tokens": output, "num_model_requests": 1}


@pytest.mark.asyncio
async def test_project_filter_pagination_decimal_costs_tokens_cache_and_refresh(monkeypatch):
    calls = []
    def handler(request):
        calls.append(request)
        assert request.headers["authorization"] == "Bearer secret-admin-test"
        assert request.url.params.get_list("project_ids") == ["proj_test"]
        assert request.url.params["start_time"] == str(DAY)
        assert request.url.params["end_time"] == str(DAY + 86400)
        second = "page" in request.url.params
        is_cost = request.url.path.endswith("/costs")
        assert request.url.params.get_list("group_by") == ["project_id", "line_item" if is_cost else "model"]
        row = cost(0.2 if second else 0.1) if is_cost else usage(200, 10, 50) if second else usage()
        return httpx.Response(200, json={"data": [{"start_time": DAY, "results": [row]}],
                                         "has_more": not second, "next_page": None if second else "next"})
    mock_http(monkeypatch, handler)
    start = date(2026, 12, 10)
    report = await reports.provider_report(start, start)
    assert report["totals"] == {"costUsd": Decimal("0.3"), "inputTokens": 300,
                                "cachedInputTokens": 40, "outputTokens": 70, "totalTokens": 370, "calls": 2}
    assert report["models"][0]["totalTokens"] == 370
    assert report["costItems"][0]["costUsd"] == Decimal("0.3")
    assert report["timezone"] == "UTC"
    assert len(calls) == 4
    await reports.provider_report(start, start)
    assert len(calls) == 4
    await reports.provider_report(start, start, refresh=True)
    assert len(calls) == 8
    assert "secret-admin-test" not in str(report)


@pytest.mark.asyncio
@pytest.mark.parametrize("status,expected", [(401, 502), (403, 502), (429, 503), (500, 502)])
async def test_provider_errors_are_sanitized(monkeypatch, status, expected):
    mock_http(monkeypatch, lambda request: httpx.Response(status, json={"error": "secret-admin-test private details"}))
    with pytest.raises(HTTPException) as failure:
        await reports.provider_report(date(2026, 12, 10), date(2026, 12, 10))
    assert failure.value.status_code == expected
    assert "secret-admin-test" not in failure.value.detail
    assert "private details" not in failure.value.detail


@pytest.mark.asyncio
async def test_missing_configuration_does_not_fall_back_to_inference_key(monkeypatch):
    monkeypatch.setattr(reports.settings, "OPENAI_ADMIN_KEY", SecretStr(""))
    with pytest.raises(HTTPException) as failure:
        await reports.provider_report(date(2026, 12, 10), date(2026, 12, 10))
    assert failure.value.status_code == 503


@pytest.mark.asyncio
async def test_mismatched_project_or_incomplete_pagination_is_not_silently_accepted(monkeypatch):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={
        "data": [{"start_time": DAY, "results": [cost(1, "proj_other")] if request.url.path.endswith('/costs') else []}], "has_more": False,
    }))
    with pytest.raises(HTTPException) as failure:
        await reports.provider_report(date(2026, 12, 10), date(2026, 12, 10))
    assert failure.value.status_code == 502
    client = SimpleNamespace(get=AsyncMock(return_value=httpx.Response(200, json={"data": [], "has_more": True})))
    with pytest.raises(ValueError):
        await reports.fetch_pages(client, "organization/costs", [])


@pytest.mark.asyncio
@pytest.mark.parametrize("tracked,unknown,status", [
    (datetime(2026, 12, 10, 1, tzinfo=UTC), 0, "before_tracking"),
    (datetime(2026, 12, 1, tzinfo=UTC), 1, "unknown_cost"),
    (datetime(2026, 12, 1, tzinfo=UTC), 0, "available"),
])
async def test_local_comparison_uses_raw_utc_timestamps_and_excludes_gemini(monkeypatch, tracked, unknown, status):
    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": tracked})),
        SimpleNamespace(single=AsyncMock(return_value={"cost": 100000000, "calls": 2, "unknownCalls": unknown,
            "inputTokens": 100, "cachedInputTokens": 20, "outputTokens": 30})),
    ])
    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    result = await reports.local_comparison(date(2026, 12, 10), date(2026, 12, 10))
    assert result["status"] == status
    assert result["local"]["costUsd"] == Decimal("0.1")
    assert result["local"]["totalTokens"] == 130
    assert run.await_args.kwargs == {"start": datetime(2026, 12, 10, tzinfo=UTC), "end": datetime(2026, 12, 11, tzinfo=UTC)}
    assert all("u.provider = 'openai'" in call.args[0] for call in run.await_args_list)


def test_internal_route_auth_and_date_validation():
    app = FastAPI(); app.include_router(router)
    client = TestClient(app)
    assert client.get('/internal/openai-reports', headers={'X-Internal-Key': 'wrong'}).status_code == 403
    for query in ('start=2026-12-12', 'start=2026-12-10&end=2026-12-01', 'start=2020-01-01'):
        response = client.get('/internal/openai-reports?' + query, headers={'X-Internal-Key': reports.settings.INTERNAL_API_KEY})
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_graph_failure_does_not_hide_provider_reports(monkeypatch):
    monkeypatch.setattr(reports.neo4j_client, "driver", None)
    local = await reports.local_comparison(date(2026, 12, 10), date(2026, 12, 10))
    assert local["status"] == "unavailable"
    assert local["differenceUsd"] is None
