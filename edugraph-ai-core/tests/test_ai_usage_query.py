"""Read-only Neo4j checks: EXPLAIN and rollups over synthetic scalar maps only."""
import asyncio

import pytest
import pytest_asyncio
from neo4j import AsyncGraphDatabase

from app.services import ai_usage as reports
from app.config import settings
from app.db.neo4j_client import _connection_options

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def graph():
    uri, options = _connection_options()
    async with AsyncGraphDatabase.driver(
        uri, auth=(settings.NEO4J_USERNAME, settings.NEO4J_PASSWORD),
        connection_timeout=5, max_transaction_retry_time=0, **options,
    ) as driver:
        yield driver


def parameters(page=0, user=None):
    return {
        "ranges": [{"start": "2026-01-01", "end": "2026-01-02"}],
        "start": "2026-01-01", "end": "2026-01-02", "feature": None,
        "account_offset": page * reports.PAGE_SIZE, "session_offset": page * reports.PAGE_SIZE, "document_offset": page * reports.PAGE_SIZE,
        "session_user": user, "document_user": user, "limit": reports.PAGE_SIZE + 1,
    }


async def run(graph, statement, **params):
    async with asyncio.timeout(15):
        return await graph.execute_query(statement, parameters_=params, routing_="r")


async def rollups(graph, observations, **params):
    # Deliberately bypass MATCH: these tests never read or write real usage data.
    statement = "WITH $observations AS observations " + reports.REPORT[len(reports.OBSERVATIONS):]
    result = await run(graph, statement, observations=observations, **params)
    assert len(result.records) == 1
    return result.records[0]


async def test_complete_query_compiles_without_reading_usage(graph):
    result = await run(graph, "EXPLAIN " + reports.REPORT, **parameters())
    assert result.summary.plan is not None


async def test_empty_observations_still_return_empty_pages(graph):
    row = await rollups(graph, [], **parameters(page=3))
    assert dict(row) == {key: [] for key in ("daily", "accounts", "sessions", "documents")}


@pytest.mark.parametrize("user", [None, "12"])
@pytest.mark.parametrize("page", [0, 1, 4, 8, 9])
async def test_rollups_page_in_database_and_sum_the_shared_observations(graph, page, user):
    base = {key: 0 for key in reports.MEASURE_KEYS}
    base.update(cost=10, calls=1, input=5, cached=1, output=2, input_cost=3, cached_cost=1, output_cost=6)
    rows = [
        {**base, "day": day, "userId": f"{i:02}", "feature": feature,
         "sessionId": f"s{i:02}", "documentId": f"d{i:02}"}
        for day in ("2026-01-01", "2026-01-02") for i in range(21)
        for feature in ("document_ingestion", "document_review")
    ]
    # Unattributed, unpriced usage is a real group, ordered after concrete IDs.
    missing = {key: 0 for key in reports.MEASURE_KEYS}
    missing.update(calls=1, unknown=1, unknown_tokens=1, unknown_breakdown=1)
    rows.append({**missing, "day": "2026-01-01", "userId": None, "feature": "document_review",
                 "sessionId": None, "documentId": None})
    rows.append({**base, "cost": 9999, "day": "2025-01-01", "userId": "historic",
                 "feature": "chat", "sessionId": "historic", "documentId": None})
    row = await rollups(graph, list(reversed(rows)), **parameters(page, user))
    account_ids = [(f"{i:02}", feature) for i in range(21) for feature in ("document_ingestion", "document_review")]
    account_ids.append((None, "document_review"))
    session_ids = [(f"s{i:02}", f"{i:02}") for i in range(21) if user is None or f"{i:02}" == user]
    document_ids = [(f"d{i:02}", f"{i:02}") for i in range(21) if user is None or f"{i:02}" == user]
    if user is None:
        document_ids.append((None, None))
    offset = page * reports.PAGE_SIZE
    for name, fields, expected in (
        ("accounts", ("userId", "feature"), account_ids),
        ("sessions", ("sessionId", "userId"), session_ids),
        ("documents", ("documentId", "userId"), document_ids),
    ):
        assert [tuple(item[key] for key in fields) for item in row[name]] == expected[offset:offset + reports.PAGE_SIZE + 1]
        assert len(row[name]) <= reports.PAGE_SIZE + 1
        assert reports.grouped_page(row[name])["hasMore"] == (len(expected) > offset + reports.PAGE_SIZE)
        for item in row[name]:
            if item["userId"] is None:
                assert (item["cost"], item["unknown"]) == (0, 1)
            else:
                multiplier = 2 if name == "accounts" else 4
                assert (item["cost"], item["calls"], item["input"], item["output_cost"]) == (
                    10 * multiplier, multiplier, 5 * multiplier, 6 * multiplier,
                )
    selected = [item for item in row["daily"] if "2026-01-01" <= item["day"] <= "2026-01-02"]
    assert sum(item["cost"] for item in selected) == 840
    assert sum(item["calls"] for item in selected) == 85
    assert sum(item["unknown"] for item in selected) == 1
    assert sum(item["cost"] for item in row["daily"]) == 10839


async def test_source_measures_legacy_prices_and_pages_share_the_same_materialization(graph):
    pending = {"day": "2026-01-01", "feature": "document_review", "user_id": "12",
               "session_id": "18", "document_id": "101", "status": "unknown"}
    priced = {**pending, "status": "priced", "cost_nanos": 19650, "input_tokens": 10,
              "cached_input_tokens": 2, "output_tokens": 3, "rates_usd_per_million": ["0.75", "0.075", "4.5"]}
    calls = [pending, priced, {**priced, "status": "rejected", "cost_nanos": 999999},
             {**priced, "feature": "chat", "user_id": "13"}]
    # Execute the real enrichment, scalar materialization and all rollups over
    # supplied maps. Only the graph MATCH is replaced; no real records are used.
    source = """
        UNWIND $calls AS u
        WITH u WHERE any(bounds IN $ranges WHERE u.day >= bounds.start AND u.day <= bounds.end)
            AND u.status <> 'rejected' AND ($feature IS NULL OR coalesce(u.feature, 'unknown') = $feature)
    """
    statement = source + reports.OBSERVATIONS[reports.OBSERVATIONS.index(reports.ENRICH):] + reports.REPORT[len(reports.OBSERVATIONS):]
    params = {**parameters(), "feature": "document_review"}
    result = await run(graph, statement, calls=calls, **params)
    row = result.records[0]
    total = reports.aggregate(row["daily"])
    for name in ("accounts", "sessions", "documents"):
        assert reports.aggregate(row[name]) == total
    assert total["costUsd"] == 0.00001965
    assert total["calls"] == 2
    assert total["unknownCalls"] == 1
    assert total["tokens"]["unknownCalls"] == 1
    assert total["costs"] == {"inputUsd": 0.000006, "cachedInputUsd": 0.00000015,
                              "outputUsd": 0.0000135, "unknownCalls": 1}
