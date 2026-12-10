"""Admin reporting over the AI Core's durable provider-call records."""

from datetime import date, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query

from app.core.ai_usage import REPORT_ZONE, USD_NANOS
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
    count(u) - count(u.cost_nanos) AS unknown
"""
BY_DATE = """
    MATCH (u:AiUsage)
    WHERE u.day >= $start AND u.day <= $end AND u.status <> 'rejected'
    AND ($feature IS NULL OR coalesce(u.feature, 'unknown') = $feature)
"""
DAILY = BY_DATE + " RETURN u.day AS day, " + MEASURES
ACCOUNTS = BY_DATE + """
    RETURN u.user_id AS userId, coalesce(u.feature, 'unknown') AS feature, """ + MEASURES + """
    ORDER BY cost DESC, calls DESC, userId, feature
    SKIP $offset LIMIT $limit
"""
SESSIONS = BY_DATE + """
    AND u.session_id IS NOT NULL AND ($user IS NULL OR u.user_id = $user)
    RETURN u.session_id AS sessionId, u.user_id AS userId, """ + MEASURES + """
    ORDER BY cost DESC, calls DESC, sessionId, userId
    SKIP $offset LIMIT $limit
"""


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


def summarize(cost=0, calls=0, unknown=0):
    return {"costUsd": cost / USD_NANOS, "calls": calls, "unknownCalls": unknown}


def totals(daily, start: date, end: date):
    rows = [row for day, row in daily.items() if start <= day <= end]
    return summarize(
        sum(row["cost"] for row in rows), sum(row["calls"] for row in rows),
        sum(row["unknown"] for row in rows),
    )


def series(daily, start: date, end: date, grain: Grain):
    buckets = {}
    day = start
    while day <= end:
        key = period_start(day, grain)
        aggregate = buckets.setdefault(key, [0, 0, 0])
        if row := daily.get(day):
            aggregate[0] += row["cost"]
            aggregate[1] += row["calls"]
            aggregate[2] += row["unknown"]
        day += DAY
    return [
        {"from": max(start, key), "to": min(end, shift_period(key, grain, 1) - DAY), **summarize(*values)}
        for key, values in buckets.items()
    ]


def grouped_page(rows):
    return {
        "items": [
            {**{key: row[key] for key in ("userId", "sessionId", "feature") if key in row},
             **summarize(row["cost"], row["calls"], row["unknown"])}
            for row in rows[:PAGE_SIZE]
        ],
        "hasMore": len(rows) > PAGE_SIZE,
    }


async def _report_rows(tx, ranges, start, end, account_page, session_page, session_user, feature):
    async def query(statement, lower, upper, **kwargs):
        result = await tx.run(statement, start=lower.isoformat(), end=upper.isoformat(), feature=feature, **kwargs)
        return await result.data()

    # Avoid scanning intervening years when a historic filter and today's totals are requested.
    daily = {}
    for lower, upper in ranges:
        if any(other_lower <= lower and upper <= other_upper and (other_lower, other_upper) != (lower, upper)
               for other_lower, other_upper in ranges):
            continue
        for row in await query(DAILY, lower, upper):
            daily[date.fromisoformat(row["day"])] = row
    accounts = await query(ACCOUNTS, start, end, offset=account_page * PAGE_SIZE, limit=PAGE_SIZE + 1)
    sessions = await query(SESSIONS, start, end, offset=session_page * PAGE_SIZE, limit=PAGE_SIZE + 1, user=session_user)
    return daily, accounts, sessions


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
    async with neo4j_client.driver.session() as db:
        daily, accounts, sessions = await db.execute_read(
            _report_rows, ranges, start, end, accounts_page, sessions_page, session_user, feature,
        )
    return {
        "start": start, "end": end, "asOf": today,
        "today": totals(daily, today, today), "month": totals(daily, month, today),
        "series": series(daily, start, end, grain),
        "selected": totals(daily, start, end),
        "current": {"from": current[0], "to": current[1], **totals(daily, *current)},
        "previous": {"from": previous[0], "to": previous[1], **totals(daily, *previous)},
        "accounts": grouped_page(accounts), "sessions": grouped_page(sessions),
    }
