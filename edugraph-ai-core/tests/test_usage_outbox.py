import asyncio
import importlib
import threading
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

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
        async def drained():
            while await asyncio.to_thread(usage_outbox.pending):
                await asyncio.sleep(0)
        await asyncio.wait_for(drained(), 2)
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


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge", "pending", "has_pending"])
async def test_outbox_disk_waits_leave_event_loop_responsive(monkeypatch, operation):
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    heartbeat = threading.Event()
    original = getattr(usage_outbox, operation)
    observed_threads = []

    def disk_operation(*args):
        observed_threads.append(threading.get_ident())
        assert threading.get_ident() != event_loop_thread
        # Simulate disk/lock waiting until the event loop services an unrelated callback.
        loop.call_soon_threadsafe(heartbeat.set)
        assert heartbeat.wait(2), "Outbox I/O blocked the event loop"
        return original(*args)

    monkeypatch.setattr(usage_outbox, operation, disk_operation)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    if operation in ("enqueue", "acknowledge"):
        await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    elif operation == "pending":
        await ai_usage.retry_usage_writes()
    else:
        monkeypatch.setattr(ai_usage.settings, "OPENAI_USAGE_PROJECT_ID", "proj_test")
        day = datetime.now(timezone.utc).date()
        await openai_reports.local_comparison(day, day)
    assert observed_threads
    assert heartbeat.is_set()


@pytest.mark.asyncio
async def test_enqueue_finishes_before_send_and_acknowledge(monkeypatch):
    order = []
    enqueue = usage_outbox.enqueue
    acknowledge = usage_outbox.acknowledge

    def store(*args):
        sequence = enqueue(*args)
        order.append("enqueued")
        return sequence

    async def send(*args):
        assert order == ["enqueued"]
        assert len(await asyncio.to_thread(usage_outbox.pending)) == 1
        order.append("sent")
        return True

    def ack(*args):
        assert order == ["enqueued", "sent"]
        acknowledge(*args)
        order.append("acknowledged")

    monkeypatch.setattr(usage_outbox, "enqueue", store)
    monkeypatch.setattr(usage_outbox, "acknowledge", ack)
    monkeypatch.setattr(ai_usage, "_send", send)
    await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert order == ["enqueued", "sent", "acknowledged"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("fallback_configured", [False, True])
async def test_completion_storage_failure_preserves_answer_without_fallback(
    monkeypatch, caplog, operation, streaming, fallback_configured,
):
    from app.core import llm

    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "test-fallback-key" if fallback_configured else "")
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEYS", "")
    client = llm.LLMClient()
    cache = MagicMock()
    cache.__contains__.return_value = False
    monkeypatch.setattr(llm, "cache", cache)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.update_from_headers", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", AsyncMock())
    # Retain the initial unknown event; a successful completion would supersede it.
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(side_effect=lambda _, params: params["fields"].get("cost_nanos") is not None))
    enqueue, acknowledge = usage_outbox.enqueue, usage_outbox.acknowledge

    def fail_completion_enqueue(statement, parameters):
        if parameters["fields"].get("cost_nanos") is not None:
            raise sqlite3.OperationalError("database or disk is full")
        return enqueue(statement, parameters)

    def fail_completion_acknowledge(*args):
        if any(event[2]["fields"].get("cost_nanos") is not None for event in usage_outbox.pending()):
            raise sqlite3.OperationalError("database is locked")
        return acknowledge(*args)

    monkeypatch.setattr(usage_outbox, operation,
                        fail_completion_enqueue if operation == "enqueue" else fail_completion_acknowledge)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    if streaming:
        async def chunks():
            # Accounting fails before yielding this chunk; later tokens must still arrive.
            yield SimpleNamespace(usage=usage, choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello"))])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" world"))])
        create = AsyncMock(side_effect=lambda **kwargs: chunks())
        monkeypatch.setattr(client.openai_client.chat.completions, "create", create)
        if fallback_configured:
            fallback = AsyncMock()
            monkeypatch.setattr(client.gemini_client.chat.completions, "create", fallback)
        assert [token async for token in client.generate_stream("test")] == ["Hello", " world"]
    else:
        parsed = SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            message=SimpleNamespace(content="Hello world"), finish_reason="stop")])
        raw = SimpleNamespace(headers={}, parse=lambda: parsed)
        create = AsyncMock(return_value=raw)
        monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", create)
        if fallback_configured:
            fallback = AsyncMock()
            monkeypatch.setattr(client.gemini_client.chat.completions.with_raw_response, "create", fallback)
        assert await client.generate("test", "accounting-failure", {}) == "Hello world"
    create.assert_awaited_once()
    if fallback_configured:
        fallback.assert_not_awaited()
    assert "Could not record completion usage" in caplog.text
    pending = usage_outbox.pending()
    assert len(pending) == (1 if operation == "enqueue" else 2)
    assert pending[-1][2]["fields"]["status"] == ("unknown" if operation == "enqueue" else "priced")
    monkeypatch.setattr(usage_outbox, "enqueue", enqueue)
    monkeypatch.setattr(usage_outbox, "acknowledge", acknowledge)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []
