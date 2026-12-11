"""Admin reporting over the AI Core's durable provider-call records."""

import asyncio

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query

from app.core.ai_usage import REPORT_ZONE, USD_NANOS, has_pending_writes
from app.core import usage_outbox
from app.core.internal_auth import verify_internal_key
from app.db.neo4j_client import neo4j_client

router = APIRouter()
DAY = timedelta(days=1)
PAGE_SIZE = 20
Period = Literal["week", "month", "quarter", "year"]
Grain = Literal["day", "week", "month", "quarter", "year"]
UsageFeature = Literal["chat", "document_ingestion", "document_review", "learning_path", "prerequisites", "system", "unknown"]

# A missing price or missing provider usage contributes to unknownCalls.
MEASURES = """
    sum(u.cost_nanos) AS cost, count(u) AS calls,
    count(u) - count(u.cost_nanos) AS unknown,
    sum(u.input_tokens) AS input, sum(u.cached_input_tokens) AS cached,
    sum(u.output_tokens) AS output,
    sum(CASE WHEN u.input_tokens IS NULL OR u.cached_input_tokens IS NULL
        OR u.output_tokens IS NULL THEN 1 ELSE 0 END) AS unknown_tokens,
    sum(input_cost) AS input_cost, sum(cached_cost) AS cached_cost,
    sum(output_cost) AS output_cost,
    count(u) - count(output_cost) AS unknown_breakdown
"""
# Existing records retain the prices used at call time. Recover their breakdown
# from those prices, never from today's configured prices, without a data migration.
ENRICH = """
    WITH u, CASE WHEN u.cost_nanos IS NOT NULL AND size(u.rates_usd_per_million) = 3
        AND u.input_tokens IS NOT NULL AND u.cached_input_tokens IS NOT NULL
        AND u.output_tokens IS NOT NULL
        THEN (u.input_tokens - u.cached_input_tokens) * toFloat(u.rates_usd_per_million[0]) * 1000
        END AS legacy_input,
        CASE WHEN u.cost_nanos IS NOT NULL AND size(u.rates_usd_per_million) = 3
        AND u.input_tokens IS NOT NULL AND u.cached_input_tokens IS NOT NULL
        AND u.output_tokens IS NOT NULL
        THEN u.cached_input_tokens * toFloat(u.rates_usd_per_million[1]) * 1000
        END AS legacy_cached
    WITH u,
        coalesce(u.input_cost_nanos, toInteger(round(legacy_input, 0, 'HALF_UP'))) AS input_cost,
        coalesce(u.cached_input_cost_nanos,
            toInteger(round(legacy_input + legacy_cached, 0, 'HALF_UP'))
            - toInteger(round(legacy_input, 0, 'HALF_UP'))) AS cached_cost,
        coalesce(u.output_cost_nanos, u.cost_nanos
            - toInteger(round(legacy_input + legacy_cached, 0, 'HALF_UP'))) AS output_cost
"""
BY_DATE = """
    MATCH (u:AiUsage)
    WHERE u.day >= $start AND u.day <= $end AND u.status <> 'rejected'
    AND ($feature IS NULL OR coalesce(u.feature, 'unknown') = $feature)
"""
# Materialize measures at the shared grain before deriving any report view.
DAILY = BY_DATE + ENRICH + """
    RETURN u.day AS day, coalesce(u.feature, 'unknown') AS feature,
        u.user_id AS userId, u.session_id AS sessionId, u.document_id AS documentId,
""" + MEASURES


def period_start(day: date, grain: Grain) -> date:
    if grain == "day":
        return day
    if grain == "week":
        return day - day.weekday() * DAY
    if grain == "month":
        return day.replace(day=1)
    if grain == "quarter":
        return day.replace(month=((day.month - 1) // 3) * 3 + 1, day=1)
    return day.replace(month=1, day=1)


def shift_period(start: date, grain: Grain, amount: int) -> date:
    if grain in ("day", "week"):
        return start + amount * (7 if grain == "week" else 1) * DAY
    months = {"month": 1, "quarter": 3, "year": 12}[grain] * amount
    year, month = divmod(start.year * 12 + start.month - 1 + months, 12)
    return date(year, month + 1, 1)


def comparison_ranges(end: date, period: Period):
    current_start = period_start(end, period)
    previous_start = shift_period(current_start, period, -1)
    # Full periods compare to the full prior period. Partial periods compare the same
    # elapsed calendar days, limited by the length of the previous period.
    previous_end = current_start - DAY
    if end < shift_period(current_start, period, 1) - DAY:
        previous_end = min(previous_end, previous_start + (end - current_start))
    return (current_start, end), (previous_start, previous_end)


METRICS = ("input", "cached", "output", "unknown_tokens", "input_cost", "cached_cost", "output_cost", "unknown_breakdown")


def summarize(cost=0, calls=0, unknown=0, **metrics):
    return {
        "costUsd": cost / USD_NANOS, "calls": calls, "unknownCalls": unknown,
        "tokens": {
            "input": metrics.get("input", 0), "cachedInput": metrics.get("cached", 0),
            "output": metrics.get("output", 0),
            "total": metrics.get("input", 0) + metrics.get("output", 0),
            "unknownCalls": metrics.get("unknown_tokens", 0),
        },
        "costs": {
            "inputUsd": metrics.get("input_cost", 0) / USD_NANOS,
            "cachedInputUsd": metrics.get("cached_cost", 0) / USD_NANOS,
            "outputUsd": metrics.get("output_cost", 0) / USD_NANOS,
            "unknownCalls": metrics.get("unknown_breakdown", 0),
        },
    }


def aggregate(rows):
    return summarize(
        sum(row["cost"] for row in rows), sum(row["calls"] for row in rows),
        sum(row["unknown"] for row in rows),
        **{key: sum(row.get(key, 0) or 0 for row in rows) for key in METRICS},
    )


def totals(daily, start: date, end: date):
    rows = [row for day, row in daily.items() if start <= day <= end]
    return aggregate(rows)


def series(daily, start: date, end: date, grain: Grain):
    buckets = {}
    day = start
    while day <= end:
        key = period_start(day, grain)
        bucket_rows = buckets.setdefault(key, [])
        if row := daily.get(day):
            bucket_rows.append(row)
        day += DAY
    return [
        {"from": max(start, key), "to": min(end, shift_period(key, grain, 1) - DAY), **aggregate(values)}
        for key, values in buckets.items()
    ]


def grouped_page(rows):
    return {
        "items": [
            {**{key: row[key] for key in ("userId", "sessionId", "documentId", "feature") if key in row},
             **aggregate([row])}
            for row in rows[:PAGE_SIZE]
        ],
        "hasMore": len(rows) > PAGE_SIZE,
    }


async def _report_rows(tx, ranges, start, end, account_page, session_page, session_user, feature, document_page=0, document_user=None):
    async def query(statement, lower, upper):
        result = await tx.run(statement, start=lower.isoformat(), end=upper.isoformat(), feature=feature)
        return await result.data()

    # Avoid scanning intervening years when a historic filter and today's totals are requested.
    merged_ranges = []
    for lower, upper in sorted(ranges):
        if merged_ranges and lower <= merged_ranges[-1][1] + DAY:
            merged_ranges[-1] = (merged_ranges[-1][0], max(upper, merged_ranges[-1][1]))
        else:
            merged_ranges.append((lower, upper))

    def accumulate(groups, identity, row):
        measures = groups.setdefault(identity, dict.fromkeys(("cost", "calls", "unknown", *METRICS), 0))
        for key in measures:
            measures[key] += row.get(key, 0) or 0

    def page(groups, fields, number):
        # Match Cypher's ascending identity order, including nulls last.
        identities = sorted(groups, key=lambda values: tuple((value is None, value or "") for value in values))
        offset = number * PAGE_SIZE
        return [
            {**dict(zip(fields, identity)), **groups[identity]}
            for identity in identities[offset:offset + PAGE_SIZE + 1]
        ]

    daily, feature_rows, account_rows, session_rows, document_rows = {}, {}, {}, {}, {}
    for lower, upper in merged_ranges:
        for row in await query(DAILY, lower, upper):
            day = date.fromisoformat(row["day"])
            accumulate(daily, day, row)
            if not start <= day <= end:
                continue
            name, user = row["feature"], row.get("userId")
            accumulate(feature_rows, name, row)
            accumulate(account_rows, (user, name), row)
            session = row.get("sessionId")
            if session is not None and (session_user is None or user == session_user):
                accumulate(session_rows, (session, user), row)
            if name in ("document_ingestion", "document_review") and (document_user is None or user == document_user):
                accumulate(document_rows, (row.get("documentId"), user), row)
    accounts = page(account_rows, ("userId", "feature"), account_page)
    sessions = page(session_rows, ("sessionId", "userId"), session_page)
    documents = page(document_rows, ("documentId", "userId"), document_page)
    features = [{"feature": name, **measures} for name, measures in feature_rows.items()]
    features.sort(key=lambda row: (-row["cost"], row["feature"]))
    return daily, accounts, sessions, documents, features


async def usage_sync_status(ranges):
    def has_pending():
        return any(
            usage_outbox.has_pending(
                datetime.combine(lower, datetime.min.time(), REPORT_ZONE).astimezone(timezone.utc),
                datetime.combine(upper + DAY, datetime.min.time(), REPORT_ZONE).astimezone(timezone.utc),
                timeout=0.1,
            )
            for lower, upper in ranges
        )

    if has_pending_writes(ranges):
        return "syncing"
    try:
        # A read-only check may finish in its thread after the budget expires.
        async with asyncio.timeout(0.5):
            return "syncing" if await asyncio.to_thread(has_pending) else "complete"
    except Exception:
        return "unavailable"


@router.get("/internal/ai-usage")
async def ai_usage_report(
    x_internal_key: Annotated[str, Header()],
    start: date | None = None,
    end: date | None = None,
    grain: Grain = "day",
    compare: Period = "month",
    accounts_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    sessions_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    session_user: Annotated[str | None, Query(pattern=r"^[0-9]{1,19}$")] = None,
    feature: UsageFeature | None = None,
    documents_page: Annotated[int, Query(ge=0, le=100000)] = 0,
    document_user: Annotated[str | None, Query(pattern=r"^[0-9]{1,19}$")] = None,
):
    verify_internal_key(x_internal_key)
    today = datetime.now(REPORT_ZONE).date()
    end = end or today
    start = start or end.replace(day=1)
    if not date(1970, 1, 1) <= start <= end <= today or (end - start).days > 3660:
        raise HTTPException(422, "Choose a valid date range of up to 3,661 days through today.")

    month = today.replace(day=1)
    current, previous = comparison_ranges(end, compare)
    ranges = {(start, end), (month, today), current, previous}
    before_sync = await usage_sync_status(ranges)
    async with neo4j_client.driver.session() as db:
        daily, accounts, sessions, documents, features = await db.execute_read(
            _report_rows, ranges, start, end, accounts_page, sessions_page, session_user, feature, documents_page, document_user,
        )
    # Also catch writes queued while the Neo4j observations were being read.
    after_sync = await usage_sync_status(ranges)
    # A queue drained during the query can still contain observations the query missed.
    sync_status = ("syncing" if "syncing" in (before_sync, after_sync) else
                   "unavailable" if "unavailable" in (before_sync, after_sync) else "complete")
    return {
        "generatedAt": datetime.now(timezone.utc),
        "sync": {"status": sync_status, "retryAfterSeconds": 5 if sync_status != "complete" else None},
        "start": start, "end": end, "asOf": today,
        "today": totals(daily, today, today), "month": totals(daily, month, today),
        "series": series(daily, start, end, grain),
        "selected": totals(daily, start, end),
        "current": {"from": current[0], "to": current[1], **totals(daily, *current)},
        "previous": {"from": previous[0], "to": previous[1], **totals(daily, *previous)},
        "accounts": grouped_page(accounts), "sessions": grouped_page(sessions),
        "documents": grouped_page(documents),
        "features": [{"feature": row["feature"], **aggregate([row])} for row in features],
    }
