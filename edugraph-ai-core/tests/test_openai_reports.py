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
def configuration(monkeypatch, tmp_path):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 11, 12, tzinfo=UTC).astimezone(tz or UTC)
    monkeypatch.setattr(reports, "datetime", Clock)
    monkeypatch.setattr(reports.settings, "OPENAI_ADMIN_KEY", SecretStr("secret-admin-test"))
    monkeypatch.setattr(reports.settings, "OPENAI_USAGE_PROJECT_ID", "proj_test")
    monkeypatch.setattr(reports, "_cache", {})
    monkeypatch.setattr(reports, "_inflight", {})
    monkeypatch.setattr(reports.settings, "RAW_DATA_DIR", str(tmp_path))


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
        SimpleNamespace(data=AsyncMock(return_value=[{"projectId": "proj_test", "cost": 100000000, "calls": 2, "unknownCalls": unknown,
            "inputTokens": 100, "cachedInputTokens": 20, "outputTokens": 30}])),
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
    assert "u.project_id = $project" in run.await_args_list[0].args[0]
    assert run.await_args_list[0].kwargs == {"project": "proj_test"}
    assert "u.project_id AS projectId" in run.await_args.args[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_project", ["proj_old", None, ""])
@pytest.mark.parametrize("has_current_records", [False, True])
async def test_project_change_and_legacy_records_prevent_a_misleading_difference(monkeypatch, foreign_project, has_current_records):
    tracked = datetime(2026, 12, 1, tzinfo=UTC) if has_current_records else None
    rows = [{"projectId": foreign_project, "cost": 900000000, "calls": 1}]
    if has_current_records:
        rows.append({"projectId": "proj_test", "cost": 100000000, "calls": 1})
    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": tracked})),
        SimpleNamespace(data=AsyncMock(return_value=rows)),
    ])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value={"totals": {"costUsd": Decimal("0.1")}}))
    result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
    assert result["comparison"]["status"] == "scope_unavailable"
    assert result["comparison"]["local"] is None
    assert result["comparison"]["differenceUsd"] is None


@pytest.mark.asyncio
async def test_current_project_only_retains_available_difference(monkeypatch):
    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": datetime(2026, 12, 1, tzinfo=UTC)})),
        SimpleNamespace(data=AsyncMock(return_value=[{"projectId": "proj_test", "cost": 100000000,
            "calls": 1, "unknownCalls": 0, "inputTokens": 10, "cachedInputTokens": 0, "outputTokens": 2}])),
    ])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value={"totals": {"costUsd": Decimal("0.3")}}))
    result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
    assert result["comparison"]["status"] == "available"
    assert result["comparison"]["differenceUsd"] == Decimal("0.2")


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


@pytest.mark.asyncio
async def test_unrelated_fetches_and_valid_cache_hits_are_independent(monkeypatch):
    cached_day = date(2026, 12, 8)
    days = [date(2026, 12, 9), date(2026, 12, 10)]
    started = {day: asyncio.Event() for day in days}
    release = asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        day = datetime.fromtimestamp(int(request.url.params["start_time"]), UTC).date()
        if day in started:
            started[day].set()
            await release.wait()
        return httpx.Response(200, json={"data": [], "has_more": False})

    mock_http(monkeypatch, handler)
    cached = await reports.provider_report(cached_day, cached_day)
    tasks = [asyncio.create_task(reports.provider_report(day, day)) for day in days]
    try:
        async with asyncio.timeout(2):
            for event in started.values():
                await event.wait()
            assert await reports.provider_report(cached_day, cached_day) is cached
    finally:
        release.set()
        await asyncio.gather(*tasks)
    assert len(calls) == 6
    assert await reports.provider_report(cached_day, cached_day) is cached
    assert len(calls) == 6
    assert reports._inflight == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize("status", [200, 500])
async def test_same_key_coalesces_fetches_and_cleans_up_for_retry(monkeypatch, refresh, status):
    day = date(2026, 12, 10)
    started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(status, json={"data": [], "has_more": False})

    async def follower():
        joined.set()
        return await reports.provider_report(day, day, refresh)

    mock_http(monkeypatch, handler)
    first = asyncio.create_task(reports.provider_report(day, day, refresh))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(follower())
    await asyncio.wait_for(joined.wait(), 2)
    release.set()
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert len(calls) == 2
    assert reports._inflight == {}
    if status == 200:
        assert results[0] is results[1]
        assert not isinstance(results[0], Exception)
    else:
        assert all(isinstance(result, HTTPException) and result.status_code == 502 for result in results)
        assert reports._cache == {}
        status = 200
        assert (await reports.provider_report(day, day))["source"] == "openai"
        assert len(calls) == 4


@pytest.mark.asyncio
async def test_cancelled_waiter_does_not_cancel_shared_fetch(monkeypatch):
    day = date(2026, 12, 10)
    started, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def handler(request):
        calls.append(request)
        started.set()
        await release.wait()
        return httpx.Response(200, json={"data": [], "has_more": False})

    async def follower():
        joined.set()
        return await reports.provider_report(day, day)

    mock_http(monkeypatch, handler)
    first = asyncio.create_task(reports.provider_report(day, day))
    await asyncio.wait_for(started.wait(), 2)
    second = asyncio.create_task(follower())
    await asyncio.wait_for(joined.wait(), 2)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    release.set()
    result = await asyncio.wait_for(second, 2)
    assert result["source"] == "openai"
    assert len(calls) == 2
    assert reports._inflight == {}
    assert await reports.provider_report(day, day) is result


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_observation", [1, 2])
async def test_stalled_outbox_comparison_keeps_successful_provider_report_within_budget(monkeypatch, stalled_observation):
    import threading
    from app.api import openai_reports as routes

    started, release, finished = threading.Event(), threading.Event(), threading.Event()
    day = date(2026, 12, 10)
    provider = {"source": "openai", "projectId": "proj_test", "totals": {"costUsd": Decimal("0.3")},
                "series": [{"day": day.isoformat(), "costUsd": Decimal("0.3")}], "models": [], "costItems": []}

    async def slow_success(*args):
        await asyncio.sleep(0.15)
        return provider

    checks = 0

    def stalled_check(intervals, *, timeout):
        nonlocal checks
        checks += 1
        assert timeout == reports.OUTBOX_LOCK_TIMEOUT
        assert intervals == [(datetime(2026, 12, 10, tzinfo=UTC), datetime(2026, 12, 11, tzinfo=UTC))]
        if checks != stalled_observation:
            return 0, False
        started.set()
        try:
            assert release.wait(3), "test did not release outbox read"
            return 0, False
        finally:
            finished.set()

    monkeypatch.setattr(reports, "provider_report", slow_success)
    monkeypatch.setattr(reports, "COMPARISON_TIMEOUT", 0.1)
    monkeypatch.setattr(reports.usage_outbox, "sync_state", stalled_check)
    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": datetime(2026, 12, 1, tzinfo=UTC)})),
        SimpleNamespace(data=AsyncMock(return_value=[{"projectId": "proj_test", "cost": 100000000, "calls": 1, "unknownCalls": 0}])),
    ])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    try:
        # Simulate a provider fetch using most of the route's overall budget.
        # The optional comparison must not drain its stalled disk thread.
        result = await asyncio.wait_for(routes.report(reports.settings.INTERNAL_API_KEY, day, day), 0.6)
        assert started.is_set()
        assert not release.is_set()
        assert result == {**provider, "comparison": {
            "status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None,
        }}
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 1)
    await asyncio.sleep(0)  # The abandoned read cannot resume the Neo4j comparison.
    assert run.await_count == (0 if stalled_observation == 1 else 2)


@pytest.mark.asyncio
async def test_sqlite_lock_wait_is_bounded_and_does_not_hide_provider_report(monkeypatch):
    from app.core import usage_outbox

    provider = {"source": "openai", "totals": {"costUsd": Decimal("0.3")}}
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value=provider))
    monkeypatch.setattr(reports, "OUTBOX_LOCK_TIMEOUT", 0.02)
    # This is a real SQLite lock, rather than a simulated timeout exception.
    with usage_outbox.database() as connection:
        connection.execute("BEGIN EXCLUSIVE")
        result = await asyncio.wait_for(reports.report(date(2026, 12, 10), date(2026, 12, 10)), 0.5)
    assert result["totals"] == provider["totals"]
    assert result["comparison"]["status"] == "unavailable"
    assert result["comparison"]["local"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("created_at,pending_in_interval", [
    ("2026-12-10T00:00:00+00:00", True),
    ("2026-12-10T18:00:00+00:00", True),   # Local day is Dec 11, still in the UTC range.
    ("2026-12-09T18:00:00+00:00", False),  # Local day is Dec 10, outside the UTC range.
    ("2026-12-10T23:59:59+00:00", True),
    ("2026-12-11T00:00:00+00:00", False),  # Exclusive end boundary.
    ("2026-12-10T00:00:00+07:00", False),
    ("2026-12-11T00:00:00+07:00", True),
])
async def test_comparison_withholds_difference_for_memory_writes_by_utc_timestamp(monkeypatch, created_at, pending_in_interval):
    from app.core import ai_usage

    created = datetime.fromisoformat(created_at)
    fields = {"created_at": created, "day": created.astimezone(ai_usage.REPORT_ZONE).date().isoformat()}
    monkeypatch.setattr(ai_usage, "_pending_writes", {object(): fields})
    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": datetime(2026, 12, 1, tzinfo=UTC)})),
        SimpleNamespace(data=AsyncMock(return_value=[{"projectId": "proj_test", "cost": 100000000,
            "calls": 1, "unknownCalls": 0, "inputTokens": 10, "cachedInputTokens": 0, "outputTokens": 2}])),
    ])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    provider = {"source": "openai", "totals": {"costUsd": Decimal("0.3")}, "series": [{"day": "2026-12-10", "calls": 2}]}
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value=provider))
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
    assert result["totals"] == provider["totals"]
    assert result["series"] == provider["series"]
    if pending_in_interval:
        run.assert_not_awaited()
        assert result["comparison"] == {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
    else:
        assert result["comparison"]["status"] == "available"
        assert result["comparison"]["differenceUsd"] == Decimal("0.2")


@pytest.mark.asyncio
async def test_comparison_rechecks_memory_writes_after_graph_read(monkeypatch):
    from app.core import ai_usage

    pending = {}
    monkeypatch.setattr(ai_usage, "_pending_writes", pending)
    tracked = datetime(2026, 12, 1, tzinfo=UTC)

    async def data():
        pending[object()] = {"created_at": datetime(2026, 12, 10, 18, tzinfo=UTC), "day": "2026-12-11"}
        return [{"projectId": "proj_test", "cost": 100000000, "calls": 1, "unknownCalls": 0}]

    run = AsyncMock(side_effect=[SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": tracked})),
                                SimpleNamespace(data=data)])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    provider = {"source": "openai", "totals": {"costUsd": Decimal("0.3")}}
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value=provider))
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
    assert run.await_count == 2
    assert result["totals"] == provider["totals"]
    assert result["comparison"] == {"status": "unavailable", "trackedFrom": tracked, "local": None, "differenceUsd": None}


@pytest.mark.asyncio
async def test_slow_start_enqueue_cannot_produce_an_available_local_difference(monkeypatch):
    import threading
    from unittest.mock import Mock
    from app.core import ai_usage, usage_outbox

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 18, tzinfo=UTC).astimezone(tz or UTC)

    monkeypatch.setattr(ai_usage, "datetime", Clock)
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 0.01)
    release, entered = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue

    def slow_enqueue(*args):
        entered.set()
        assert release.wait(3), "test did not release initial enqueue"
        return enqueue(*args)

    monkeypatch.setattr(usage_outbox, "enqueue", slow_enqueue)
    session = Mock()
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    provider = {"source": "openai", "totals": {"costUsd": Decimal("0.3")}, "models": [{"model": "gpt-test"}]}
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value=provider))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        assert not call._start_write.done()
        assert usage_outbox.pending() == []
        assert call.fields["day"] == "2026-12-11"
        result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
        session.assert_not_called()
        assert result["models"] == provider["models"]
        assert result["totals"] == provider["totals"]
        assert result["comparison"]["status"] == "unavailable"
        assert result["comparison"]["differenceUsd"] is None
    finally:
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("write_state", ["pending", "acknowledged", "idle"])
async def test_comparison_rechecks_durable_state_after_graph_read(monkeypatch, write_state):
    from app.core import ai_usage, usage_outbox

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 10, 18, tzinfo=UTC).astimezone(tz or UTC)

    monkeypatch.setattr(ai_usage, "datetime", Clock)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    original = usage_outbox.sync_state
    observations = []

    def observe(*args, **kwargs):
        state = original(*args, **kwargs)
        observations.append(state)
        return state

    async def data():
        # These measures were observed before the new call started. Its memory
        # task finishes during the read, leaving either a durable event or only
        # the durable sequence watermark after successful acknowledgement.
        rows = [{"projectId": "proj_test", "cost": 100000000, "calls": 1, "unknownCalls": 0,
                 "inputTokens": 10, "cachedInputTokens": 0, "outputTokens": 2}]
        if write_state != "idle":
            call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
            await ai_usage.drain_usage_writes()
            if write_state == "acknowledged":
                await call.complete(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2)))
                await ai_usage.retry_usage_writes()
        assert not ai_usage.has_pending_writes_between(datetime(2026, 12, 10, tzinfo=UTC), datetime(2026, 12, 11, tzinfo=UTC))
        assert bool(usage_outbox.pending()) == (write_state == "pending")
        return rows

    run = AsyncMock(side_effect=[
        SimpleNamespace(single=AsyncMock(return_value={"trackedFrom": datetime(2026, 12, 1, tzinfo=UTC)})),
        SimpleNamespace(data=data),
    ])

    @asynccontextmanager
    async def session():
        yield SimpleNamespace(run=run)

    provider = {"source": "openai", "totals": {"costUsd": Decimal("0.3")}, "series": [{"day": "2026-12-10", "calls": 2}]}
    monkeypatch.setattr(usage_outbox, "sync_state", observe)
    monkeypatch.setattr(reports, "provider_report", AsyncMock(return_value=provider))
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session))
    result = await reports.report(date(2026, 12, 10), date(2026, 12, 10))
    assert result["totals"] == provider["totals"]
    assert result["series"] == provider["series"]
    assert len(observations) == 2
    assert observations[0] == (0, False)
    if write_state == "idle":
        assert observations[1] == observations[0]
        assert result["comparison"]["status"] == "available"
        assert result["comparison"]["differenceUsd"] == Decimal("0.2")
    else:
        assert observations[1][0] > observations[0][0]
        assert observations[1][1] == (write_state == "pending")
        assert result["comparison"]["status"] == "unavailable"
        assert result["comparison"]["local"] is None
        assert result["comparison"]["differenceUsd"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["not-a-number", "", "secret-admin-test private amount details", "NaN", "Infinity"])
async def test_malformed_usd_amount_returns_sanitized_502(monkeypatch, value):
    mock_http(monkeypatch, lambda request: httpx.Response(200, json={
        "data": [{"start_time": DAY, "results": [cost(value)] if request.url.path.endswith("/costs") else [usage()]}],
        "has_more": False,
    }))
    with pytest.raises(HTTPException) as caught:
        await reports.provider_report(date(2026, 12, 10), date(2026, 12, 10))
    assert caught.value.status_code == 502
    assert caught.value.detail == "OpenAI returned an invalid or incomplete report."
    assert "secret-admin-test" not in caught.value.detail
    assert "private amount details" not in caught.value.detail
    assert reports._cache == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh", [False, True])
async def test_cached_provider_totals_do_not_use_a_new_local_comparison(monkeypatch, refresh):
    day = date(2026, 12, 11)  # Active UTC interval under the fixed fixture clock.
    timestamp = int(datetime.combine(day, datetime.min.time(), UTC).timestamp())
    provider_value, local_value = "1", Decimal("1")
    requests = []

    def handler(request):
        requests.append(request)
        rows = [cost(provider_value)] if request.url.path.endswith("/costs") else [usage()]
        return httpx.Response(200, json={"data": [{"start_time": timestamp, "results": rows}], "has_more": False})

    async def comparison(*args):
        return {"status": "available", "trackedFrom": datetime(2026, 12, 1, tzinfo=UTC),
                "local": {"costUsd": local_value}, "differenceUsd": None}

    local = AsyncMock(side_effect=comparison)
    mock_http(monkeypatch, handler)
    monkeypatch.setattr(reports, "local_comparison", local)
    first = await reports.report(day, day)
    assert first["totals"]["costUsd"] == Decimal("1")
    assert first["comparison"]["differenceUsd"] == 0
    assert len(requests) == 2
    provider_value, local_value = "2", Decimal("2")
    cached = await reports.report(day, day)
    assert cached["totals"] == first["totals"]
    assert cached["series"] == first["series"]
    assert cached["fetchedAt"] == first["fetchedAt"]
    assert cached["comparison"] == {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
    assert len(requests) == 2  # Keep serving provider cache without a new fetch.
    local.assert_awaited_once()  # Never compare the old $1 with a new local $2.
    if not refresh:
        key = reports._provider_cache_key(day, day)
        stored, snapshot = reports._cache[key]
        reports._cache[key] = (stored - 61, snapshot)
    fresh = await reports.report(day, day, refresh=refresh)
    assert fresh["totals"]["costUsd"] == Decimal("2")
    assert fresh["comparison"]["status"] == "available"
    assert fresh["comparison"]["differenceUsd"] == 0
    assert len(requests) == 4
    assert local.await_count == 2
