import asyncio
import importlib
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core import ai_usage, usage_outbox
from app.services import openai_reports


@pytest.fixture(autouse=True)
def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_usage.settings, "RAW_DATA_DIR", str(tmp_path))


def response():
    return SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2))


@pytest.mark.asyncio
@pytest.mark.parametrize("disconnected", [False, True])
async def test_both_failed_writes_survive_reload_and_replay_without_duplicates(monkeypatch, disconnected):
    driver = SimpleNamespace(execute_query=AsyncMock(side_effect=RuntimeError("Neo4j outage")))
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None if disconnected else driver)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    # Reload disk access to prove recovery does not depend on an in-memory queue.
    importlib.reload(usage_outbox)
    assert len(usage_outbox.pending()) == 2
    records = {}

    async def execute(statement, parameters_):
        fields = parameters_["fields"]
        if "ON CREATE" not in statement or parameters_["id"] not in records:
            records[parameters_["id"]] = fields.copy()

    driver.execute_query = AsyncMock(side_effect=execute)
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", driver)
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []
    assert list(records) == [call.id]
    assert records[call.id]["status"] == "priced"
    assert records[call.id]["cost_nanos"] == 16500
    assert records[call.id]["created_at"] == call.fields["created_at"]
    driver.execute_query.reset_mock()
    await ai_usage.retry_usage_writes()
    driver.execute_query.assert_not_awaited()


@pytest.mark.asyncio
async def test_completion_recovers_failed_start_and_removes_superseded_event(monkeypatch):
    execute = AsyncMock(side_effect=[RuntimeError("outage"), None])
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert len(usage_outbox.pending()) == 1
    await call.complete(response())
    assert usage_outbox.pending() == []
    assert "MERGE" in execute.await_args.args[0]
    assert execute.await_args.kwargs["parameters_"]["fields"]["status"] == "priced"


@pytest.mark.asyncio
async def test_failed_completion_and_rejection_remain_retryable(monkeypatch):
    execute = AsyncMock(side_effect=[None, RuntimeError("outage")])
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    assert usage_outbox.pending()[0][2]["fields"]["status"] == "priced"
    execute.side_effect = None
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []

    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    rejected = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await rejected.reject_if_unbilled(SimpleNamespace(status_code=429))
    assert usage_outbox.pending()[-1][2]["fields"]["status"] == "rejected"
    assert "MERGE" in usage_outbox.pending()[-1][1]
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
async def test_cancelled_write_is_retained(monkeypatch):
    execute = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    with pytest.raises(asyncio.CancelledError):
        await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert len(usage_outbox.pending()) == 1


@pytest.mark.asyncio
async def test_worker_recovers_backlog_without_another_provider_call(monkeypatch):
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    recovered = asyncio.Event()

    async def execute(statement, parameters_):
        if parameters_["fields"]["status"] == "priced":
            recovered.set()

    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    worker = asyncio.create_task(ai_usage.usage_retry_worker())
    try:
        await asyncio.wait_for(recovered.wait(), 2)
        assert usage_outbox.pending() == []
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.asyncio
async def test_acknowledging_old_write_preserves_newer_completion(monkeypatch):
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    initial_sequence = usage_outbox.pending()[0][0]
    await call.complete(response())
    usage_outbox.acknowledge(call.id, initial_sequence)
    remaining = usage_outbox.pending()
    assert len(remaining) == 1
    assert remaining[0][2]["fields"]["status"] == "priced"


@pytest.mark.asyncio
async def test_comparison_is_unavailable_until_pending_interval_recovers(monkeypatch):
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    monkeypatch.setattr(ai_usage.settings, "OPENAI_USAGE_PROJECT_ID", "proj_test")
    day = datetime.now(timezone.utc).date()
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    comparison = await openai_reports.local_comparison(day, day)
    assert comparison["status"] == "unavailable"
    assert comparison["local"] is None
    assert comparison["differenceUsd"] is None
    # An unrelated reporting interval remains independent of the backlog.
    lower = datetime(2000, 1, 1, tzinfo=timezone.utc)
    upper = datetime(2000, 1, 2, tzinfo=timezone.utc)
    assert not usage_outbox.has_pending(lower, upper)
