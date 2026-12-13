"""Read project-scoped OpenAI billing reports; never use the inference key."""
import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
import time as clock

import httpx
from fastapi import HTTPException

from app.config import settings
from app.db.neo4j_client import neo4j_client
from app.core.document_tasks import gather_owned
from app.core import usage_outbox
from app.core.ai_usage import has_pending_writes_between

UTC = timezone.utc
COMPARISON_TIMEOUT = 3.0
OUTBOX_LOCK_TIMEOUT = 0.1
_cache: dict = {}
_inflight: dict = {}


def report_range(start: date | None, end: date | None):
    today = datetime.now(UTC).date()
    end = end or today
    start = start or end.replace(day=1)
    if not today - timedelta(days=365) <= start <= end <= today:
        raise HTTPException(422, "Choose a UTC date range within the last 366 days through today.")
    return start, end


async def fetch_pages(client, path, params):
    rows, seen = [], set()
    while True:
        response = await client.get(path, params=params)
        if response.status_code in (401, 403):
            raise HTTPException(502, "OpenAI reports access denied. Check the Admin key permissions and project.")
        if response.status_code == 429:
            raise HTTPException(503, "OpenAI reports are rate limited. Try again shortly.")
        if not response.is_success:
            raise HTTPException(502, "OpenAI could not return reports for this date range and project.")
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            raise ValueError("Invalid report data")
        rows.extend(payload["data"])
        if not payload.get("has_more"):
            return rows
        cursor = payload.get("next_page")
        if not isinstance(cursor, str) or not cursor or cursor in seen or len(seen) >= 100:
            raise ValueError("Invalid report pagination")
        seen.add(cursor)
        params = [(key, value) for key, value in params if key != "page"] + [("page", cursor)]


def aggregate_reports(costs, usage, start, end, project):
    days = {}
    cursor = start
    while cursor <= end:
        days[cursor.isoformat()] = {"day": cursor.isoformat(), "costUsd": Decimal(0),
                                   "inputTokens": 0, "cachedInputTokens": 0, "outputTokens": 0, "calls": 0}
        cursor += timedelta(days=1)
    items, models = {}, {}
    for bucket in costs:
        day = datetime.fromtimestamp(bucket["start_time"], UTC).date().isoformat()
        if day not in days:
            continue
        for row in bucket["results"]:
            # Reject a mismatched scope instead of silently reporting another project's data.
            if row.get("project_id") != project:
                raise ValueError("Unexpected project in cost report")
            amount = row.get("amount") or {}
            if amount.get("currency") != "usd" or amount.get("value") is None:
                raise ValueError("Missing USD amount")
            value = Decimal(str(amount["value"]))
            if not value.is_finite():
                raise ValueError("Invalid amount")
            days[day]["costUsd"] += value
            item = row.get("line_item") or "Other charges"
            items[item] = items.get(item, Decimal(0)) + value
    for bucket in usage:
        day = datetime.fromtimestamp(bucket["start_time"], UTC).date().isoformat()
        if day not in days:
            continue
        for row in bucket["results"]:
            if row.get("project_id") != project:
                raise ValueError("Unexpected project in usage report")
            model = row.get("model") or "Unknown model"
            summary = models.setdefault(model, {"model": model, "inputTokens": 0,
                                                "cachedInputTokens": 0, "outputTokens": 0, "calls": 0})
            for key, source in (("inputTokens", "input_tokens"), ("cachedInputTokens", "input_cached_tokens"),
                                ("outputTokens", "output_tokens"), ("calls", "num_model_requests")):
                value = (row.get(source) or 0) if source == "input_cached_tokens" else row[source]
                if not isinstance(value, int) or value < 0:
                    raise ValueError("Invalid usage")
                days[day][key] += value
                summary[key] += value
    for summary in [*days.values(), *models.values()]:
        summary["totalTokens"] = summary["inputTokens"] + summary["outputTokens"]
    totals = {key: sum(row[key] for row in days.values()) for key in
              ("costUsd", "inputTokens", "cachedInputTokens", "outputTokens", "totalTokens", "calls")}
    return {"totals": totals, "series": list(days.values()),
            "models": sorted(models.values(), key=lambda row: (-row["totalTokens"], row["model"])),
            "costItems": [{"lineItem": item, "costUsd": value} for item, value in sorted(items.items(), key=lambda pair: (-pair[1], pair[0]))]}


def _provider_cache_key(start, end):
    return (settings.OPENAI_ADMIN_KEY.get_secret_value().strip(), settings.OPENAI_USAGE_PROJECT_ID.strip(), start, end)


async def provider_report(start, end, refresh=False):
    cache_key = _provider_cache_key(start, end)
    key, project = cache_key[:2]
    if not key or not project:
        raise HTTPException(503, "Configure OPENAI_ADMIN_KEY and OPENAI_USAGE_PROJECT_ID on AI Core.")
    cached = _cache.get(cache_key)
    if not refresh and cached and clock.monotonic() - cached[0] < 60:
        return cached[1]
    task = _inflight.get(cache_key)
    if task is None:
        task = asyncio.create_task(_fetch_provider_report(key, project, start, end, cache_key))
        _inflight[cache_key] = task

        def finished(done):
            _inflight.pop(cache_key, None)
            # A cancelled caller may leave no waiter to retrieve a provider failure.
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
    # One caller's cancellation must not cancel a fetch shared with other callers.
    return await asyncio.shield(task)


async def _fetch_provider_report(key, project, start, end, cache_key):
    lower = int(datetime.combine(start, time.min, UTC).timestamp())
    upper = int(datetime.combine(end + timedelta(days=1), time.min, UTC).timestamp())
    common = [("start_time", lower), ("end_time", upper), ("bucket_width", "1d"),
              ("project_ids", project), ("group_by", "project_id")]
    try:
        # Entire paginated fetch stays below core-service's 30-second read timeout.
        async with asyncio.timeout(23):
            async with httpx.AsyncClient(base_url="https://api.openai.com/v1/", timeout=10,
                                         headers={"Authorization": f"Bearer {key}"}) as client:
                costs, usage = await gather_owned(
                    fetch_pages(client, "organization/costs", common + [("group_by", "line_item"), ("limit", 180)]),
                    fetch_pages(client, "organization/usage/completions", common + [("group_by", "model"), ("limit", 31)]),
                )
        result = {"source": "openai", "projectId": project, "start": start, "end": end,
                  "timezone": "UTC", "fetchedAt": datetime.now(UTC),
                  **aggregate_reports(costs, usage, start, end, project)}
    except HTTPException:
        raise
    except (TimeoutError, httpx.RequestError):
        raise HTTPException(503, "OpenAI reports are temporarily unavailable. Try again shortly.") from None
    except (ValueError, TypeError, KeyError, OverflowError, AttributeError, InvalidOperation):
        raise HTTPException(502, "OpenAI returned an invalid or incomplete report.") from None
    for expired in [item for item, (stored, _) in _cache.items() if clock.monotonic() - stored >= 60]:
        del _cache[expired]
    _cache[cache_key] = (clock.monotonic(), result)
    return result


async def local_comparison(start, end):
    """Compare only explicitly attributed OpenAI usage in the same project and UTC interval."""
    project = settings.OPENAI_USAGE_PROJECT_ID.strip()
    if not project:
        return {"status": "scope_unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
    lower = datetime.combine(start, time.min, UTC)
    upper = datetime.combine(end + timedelta(days=1), time.min, UTC)
    try:
        async with asyncio.timeout(COMPARISON_TIMEOUT):
            # This read can safely finish in its thread after cancellation: it
            # neither acknowledges events nor sends anything to Neo4j.
            if has_pending_writes_between(lower, upper):
                return {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
            before_generation, before_pending = await asyncio.to_thread(
                usage_outbox.sync_state, [(lower, upper)], timeout=OUTBOX_LOCK_TIMEOUT,
            )
            if before_pending or has_pending_writes_between(lower, upper):
                return {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
            async with neo4j_client.driver.session() as session:
                first = await (await session.run("""
                    MATCH (u:AiUsage) WHERE u.provider = 'openai' AND u.status <> 'rejected'
                    AND u.project_id = $project
                    RETURN min(u.created_at) AS trackedFrom
                """, project=project)).single()
                tracked = first["trackedFrom"] if first else None
                tracked = tracked.to_native() if hasattr(tracked, "to_native") else tracked
                rows = await (await session.run("""
                    MATCH (u:AiUsage) WHERE u.provider = 'openai' AND u.status <> 'rejected'
                    AND u.created_at >= $start AND u.created_at < $end
                    RETURN u.project_id AS projectId, sum(u.cost_nanos) AS cost, count(u) AS calls,
                        count(u) - count(u.cost_nanos) AS unknownCalls,
                        sum(u.input_tokens) AS inputTokens, sum(u.cached_input_tokens) AS cachedInputTokens,
                        sum(u.output_tokens) AS outputTokens
                """, start=lower, end=upper)).data()
                after_generation, after_pending = await asyncio.to_thread(
                    usage_outbox.sync_state, [(lower, upper)], timeout=OUTBOX_LOCK_TIMEOUT,
                )
                if after_pending or after_generation != before_generation or has_pending_writes_between(lower, upper):
                    return {"status": "unavailable", "trackedFrom": tracked, "local": None, "differenceUsd": None}
                # Legacy records have no proven project; never assign them to today's project.
                if any(row["projectId"] != project for row in rows):
                    return {"status": "scope_unavailable", "trackedFrom": tracked, "local": None, "differenceUsd": None}
                if tracked is None:
                    return {"status": "no_records", "trackedFrom": None, "local": None, "differenceUsd": None}
                row = next((row for row in rows if row["projectId"] == project), {})
                local = {key: row.get(key) or 0 for key in ("calls", "unknownCalls", "inputTokens", "cachedInputTokens", "outputTokens")}
                local["costUsd"] = Decimal(row.get("cost") or 0) / 1_000_000_000
                local["totalTokens"] = local["inputTokens"] + local["outputTokens"]
                status = "before_tracking" if lower < tracked else "unknown_cost" if local["unknownCalls"] else "available"
                return {"status": status, "trackedFrom": tracked, "local": local, "differenceUsd": None}
    except Exception:
        # Provider reports remain usable if the local graph is unavailable.
        return {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}


async def report(start=None, end=None, refresh=False):
    start, end = report_range(start, end)
    cached = _cache.get(_provider_cache_key(start, end))
    external = await provider_report(start, end, refresh)
    if not refresh and cached is not None and external is cached[1]:
        # Do not subtract a new local observation from an older provider snapshot.
        comparison = {"status": "unavailable", "trackedFrom": None, "local": None, "differenceUsd": None}
    else:
        comparison = await local_comparison(start, end)
    if comparison["status"] == "available":
        comparison["differenceUsd"] = external["totals"]["costUsd"] - comparison["local"]["costUsd"]
    return {**external, "comparison": comparison}
