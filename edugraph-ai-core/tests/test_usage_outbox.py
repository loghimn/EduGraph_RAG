import asyncio
import importlib
import threading
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import pytest_asyncio

from app.core import ai_usage, usage_outbox
from app.services import openai_reports


@pytest_asyncio.fixture(autouse=True)
async def storage(monkeypatch, tmp_path):
    monkeypatch.setattr(ai_usage.settings, "RAW_DATA_DIR", str(tmp_path))
    # Storage correctness tests do not assume a disk operation finishes in 50ms.
    # Latency/cancellation tests override this budget explicitly.
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 1.0)
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 1.0)
    yield
    while ai_usage._pending_writes:
        await asyncio.gather(*list(ai_usage._pending_writes), return_exceptions=True)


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
async def test_worker_delivers_completion_and_removes_superseded_events(monkeypatch):
    execute = AsyncMock()
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert len(usage_outbox.pending()) == 1
    await call.complete(response())
    assert len(usage_outbox.pending()) == 2
    execute.assert_not_awaited()
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []
    assert "MERGE" in execute.await_args.args[0]
    assert execute.await_args.kwargs["parameters_"]["fields"]["status"] == "priced"


@pytest.mark.asyncio
async def test_failed_completion_and_rejection_remain_retryable(monkeypatch):
    execute = AsyncMock(side_effect=RuntimeError("outage"))
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    assert usage_outbox.pending()[-1][2]["fields"]["status"] == "priced"
    execute.side_effect = None
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []

    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    rejected = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await rejected.reject_if_unbilled(SimpleNamespace(status_code=429))
    await ai_usage.drain_usage_writes()
    assert usage_outbox.pending()[-1][2]["fields"]["status"] == "rejected"
    assert "MERGE" in usage_outbox.pending()[-1][1]
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked_stage", ["enqueue", "delivery"])
async def test_rejection_after_completed_start_does_not_wait_for_accounting(monkeypatch, blocked_stage):
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert call._start_write.done()
    release, entered = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue
    sent = []

    def blocked_enqueue(statement, parameters):
        if parameters["fields"]["status"] == "rejected" and blocked_stage == "enqueue":
            entered.set()
            assert release.wait(3), "test did not release SQLite"
        return enqueue(statement, parameters)

    async def send(statement, parameters):
        sent.append(parameters)
        if blocked_stage == "delivery":
            entered.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
        return False

    monkeypatch.setattr(usage_outbox, "enqueue", blocked_enqueue)
    monkeypatch.setattr(ai_usage, "_send", send)
    try:
        await asyncio.wait_for(call.reject_if_unbilled(SimpleNamespace(status_code=429)), 0.2)
        assert await asyncio.to_thread(entered.wait, 1)
        assert call._deferred_write in ai_usage._pending_writes
        assert not call._deferred_write.done()
    finally:
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 3)

    events = usage_outbox.pending()
    assert [parameters["fields"]["status"] for _, _, parameters in events] == ["unknown", "rejected"]
    assert all(parameters["id"] == call.id for _, _, parameters in events)
    assert events[0][0] < events[1][0]
    assert sent[-1]["fields"]["status"] == "rejected"


@pytest.mark.asyncio
async def test_cancelled_write_is_retained(monkeypatch):
    execute = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    with pytest.raises(asyncio.CancelledError):
        await ai_usage.retry_usage_writes()
    assert len(usage_outbox.pending()) == 2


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
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await call.complete(response())
    await ai_usage.drain_usage_writes()
    day = call.fields["created_at"].astimezone(timezone.utc).date()
    session = MagicMock()
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(session=session))
    comparison = await openai_reports.local_comparison(day, day)
    session.assert_not_called()
    assert comparison["status"] == "unavailable"
    assert comparison["local"] is None
    assert comparison["differenceUsd"] is None
    # An unrelated reporting interval remains independent of the backlog.
    lower = datetime(2000, 1, 1, tzinfo=timezone.utc)
    upper = datetime(2000, 1, 2, tzinfo=timezone.utc)
    assert not usage_outbox.has_pending(lower, upper)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge", "pending", "sync_state"])
async def test_outbox_disk_waits_leave_event_loop_responsive(monkeypatch, operation):
    loop = asyncio.get_running_loop()
    event_loop_thread = threading.get_ident()
    heartbeat = threading.Event()
    original = getattr(usage_outbox, operation)
    observed_threads = []

    def disk_operation(*args, **kwargs):
        observed_threads.append(threading.get_ident())
        assert threading.get_ident() != event_loop_thread
        # Simulate disk/lock waiting until the event loop services an unrelated callback.
        loop.call_soon_threadsafe(heartbeat.set)
        assert heartbeat.wait(2), "Outbox I/O blocked the event loop"
        return original(*args, **kwargs)

    monkeypatch.setattr(usage_outbox, operation, disk_operation)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    if operation in ("enqueue", "acknowledge"):
        call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
        if operation == "acknowledge":
            await ai_usage.retry_usage_writes()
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
    assert order == ["enqueued"]
    await ai_usage.retry_usage_writes()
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
    if operation == "enqueue":
        assert "Could not record completion usage" in caplog.text
    else:
        # Acknowledge is now exclusively a delivery-worker concern. Its failure
        # happens after the provider answer has already been returned.
        assert "Could not record completion usage" not in caplog.text
        monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
        with pytest.raises(sqlite3.OperationalError):
            await ai_usage.retry_usage_writes()
    pending = usage_outbox.pending()
    assert len(pending) == (1 if operation == "enqueue" else 2)
    assert pending[-1][2]["fields"]["status"] == ("unknown" if operation == "enqueue" else "priced")
    monkeypatch.setattr(usage_outbox, "enqueue", enqueue)
    monkeypatch.setattr(usage_outbox, "acknowledge", acknowledge)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_start", [False, True])
async def test_send_upgrades_legacy_outbox_statements_with_sequence_guard(monkeypatch, legacy_start):
    execute = AsyncMock()
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    legacy = "MERGE (u:AiUsage {id: $id}) " + ("ON CREATE " if legacy_start else "") + "SET u += $fields"
    parameters = {"id": "legacy-call", "fields": {"status": "unknown"}, "sequence": 7}
    assert await ai_usage._send(legacy, parameters)
    statement = execute.await_args.args[0]
    assert statement == (ai_usage.START_USAGE if legacy_start else ai_usage.UPDATE_USAGE)
    assert execute.await_args.kwargs["parameters_"] == parameters
    if not legacy_start:
        # Lock the node before filtering: a WHERE before the dependent SET would
        # allow another transaction to change the sequence after the check.
        lock = statement.index("SET u.snapshot_sequence = coalesce(u.snapshot_sequence, 0)")
        guard = statement.index("WHERE u.snapshot_sequence < $sequence")
        update = statement.index("SET u += $fields, u.snapshot_sequence = $sequence")
        assert lock < guard < update


@pytest.mark.asyncio
async def test_stale_replay_does_not_replace_newer_stream_snapshot(monkeypatch):
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", None)
    call = await ai_usage.UsageCall.start("gemini", "gemini-2.5-flash")
    await call.complete(SimpleNamespace(usage=SimpleNamespace(
        prompt_tokens=10, completion_tokens=2, total_tokens=12,
    )))
    queued = usage_outbox.pending()
    assert len(queued) == 2
    old_sequence = queued[-1][0]
    replay_started, resume_replay = asyncio.Event(), asyncio.Event()
    stored, sent_sequences = {}, []
    first_send = True

    async def execute(statement, parameters_):
        nonlocal first_send
        if first_send:
            first_send = False
            replay_started.set()
            await resume_replay.wait()
        sequence = parameters_["sequence"]
        sent_sequences.append(sequence)
        # Model the database's locked, conditional update. The separate test
        # above checks that the actual Cypher enforces that condition.
        if statement == ai_usage.START_USAGE:
            if not stored:
                stored.update(parameters_["fields"], snapshot_sequence=sequence)
        else:
            assert statement == ai_usage.UPDATE_USAGE
            if stored.get("snapshot_sequence", 0) < sequence:
                stored.update(parameters_["fields"], snapshot_sequence=sequence)

    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    replay = asyncio.create_task(ai_usage.retry_usage_writes())
    try:
        await asyncio.wait_for(replay_started.wait(), 2)
        await call.complete(SimpleNamespace(usage=SimpleNamespace(
            prompt_tokens=10, completion_tokens=20, total_tokens=35,
        )))
        # Another delivery pass sends the latest queued snapshot while the
        # first pass is still paused on its stale list.
        await ai_usage.retry_usage_writes()
        newest = stored.copy()
        assert newest["snapshot_sequence"] > old_sequence
        assert newest["output_tokens"] == 25
        # The second delivery acknowledges even the rows in the first pass's stale list.
        assert usage_outbox.pending() == []
        resume_replay.set()
        await asyncio.wait_for(replay, 2)
        assert old_sequence in sent_sequences  # The stale snapshot really was sent.
        assert stored == newest
        assert stored["cost_nanos"] == 65500
        assert usage_outbox.pending() == []
    finally:
        resume_replay.set()
        if not replay.done():
            replay.cancel()
        await asyncio.gather(replay, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge"])
async def test_initial_storage_failure_returns_usable_call_and_preserves_pending_events(monkeypatch, caplog, operation):
    original = getattr(usage_outbox, operation)
    monkeypatch.setattr(usage_outbox, operation, MagicMock(side_effect=sqlite3.OperationalError("disk failure")))
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    with ai_usage.usage_actor("chat", "12", "42", "18"):
        call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    assert call.id
    assert call.fields["user_id"] == "12"
    assert call.fields["session_id"] == "18"
    assert ("Could not record initial usage" in caplog.text) == (operation == "enqueue")
    queued = usage_outbox.pending()
    assert len(queued) == (1 if operation == "acknowledge" else 0)
    if queued:
        assert queued[0][2]["id"] == call.id
        assert queued[0][2]["fields"]["status"] == "unknown"

    monkeypatch.setattr(usage_outbox, operation, original)
    # Completion still carries the full identity, even if the initial enqueue failed.
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=False))
    await call.complete(response())
    completed = usage_outbox.pending()[-1][2]
    assert completed["id"] == call.id
    assert completed["fields"]["user_id"] == "12"
    assert completed["fields"]["cost_nanos"] == 16500
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("primary_fails", [False, True])
async def test_persistent_initial_storage_failure_allows_provider_and_fallback(
    monkeypatch, caplog, operation, streaming, primary_fails,
):
    from app.core import llm

    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "test-fallback-key")
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEYS", "")
    client = llm.LLMClient()
    cache = MagicMock()
    cache.__contains__.return_value = False
    monkeypatch.setattr(llm, "cache", cache)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.update_from_headers", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", AsyncMock())
    original = getattr(usage_outbox, operation)
    monkeypatch.setattr(usage_outbox, operation, MagicMock(side_effect=sqlite3.OperationalError("disk failure")))
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    if streaming:
        async def chunks():
            yield SimpleNamespace(usage=usage, choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello"))])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" world"))])
        primary = AsyncMock(side_effect=RuntimeError("provider down") if primary_fails else lambda **kwargs: chunks())
        fallback = AsyncMock(side_effect=lambda **kwargs: chunks())
        monkeypatch.setattr(client.openai_client.chat.completions, "create", primary)
        monkeypatch.setattr(client.gemini_client.chat.completions, "create", fallback)
        assert [token async for token in client.generate_stream("test")] == ["Hello", " world"]
    else:
        parsed = SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            message=SimpleNamespace(content="Hello world"), finish_reason="stop")])
        raw = SimpleNamespace(headers={}, parse=lambda: parsed)
        primary = AsyncMock(side_effect=RuntimeError("provider down") if primary_fails else None, return_value=raw)
        fallback = AsyncMock(return_value=raw)
        monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", primary)
        monkeypatch.setattr(client.gemini_client.chat.completions.with_raw_response, "create", fallback)
        assert await client.generate("test", "initial-accounting-failure", {}) == "Hello world"
    primary.assert_awaited_once()
    if primary_fails:
        fallback.assert_awaited_once()
    else:
        fallback.assert_not_awaited()
    assert ("Could not record initial usage" in caplog.text) == (operation == "enqueue")
    queued = usage_outbox.pending()
    assert bool(queued) == (operation == "acknowledge")
    monkeypatch.setattr(usage_outbox, operation, original)
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["enqueue", "acknowledge"])
@pytest.mark.parametrize("recovers_on_retry", [False, True])
async def test_rejection_storage_failure_preserves_provider_error_refund_and_retry(
    monkeypatch, caplog, operation, recovers_on_retry,
):
    import httpx2
    import openai
    from tenacity import wait_none
    from app.core import llm

    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "")
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEYS", "")
    client = llm.LLMClient()
    monkeypatch.setattr(client._call_provider.retry, "wait", wait_none())
    deduct, refund = AsyncMock(), AsyncMock()
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", deduct)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", refund)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.update_from_headers", AsyncMock())
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    enqueue, acknowledge = usage_outbox.enqueue, usage_outbox.acknowledge

    def fail_rejection_enqueue(statement, parameters):
        if parameters["fields"]["status"] == "rejected":
            raise sqlite3.OperationalError("disk full")
        return enqueue(statement, parameters)

    def fail_rejection_acknowledge(call_id, sequence):
        if any(params["id"] == call_id and params["fields"]["status"] == "rejected"
               for _, _, params in usage_outbox.pending()):
            raise sqlite3.OperationalError("database locked")
        return acknowledge(call_id, sequence)

    monkeypatch.setattr(usage_outbox, operation,
                        fail_rejection_enqueue if operation == "enqueue" else fail_rejection_acknowledge)
    provider_error = openai.RateLimitError(
        "rate limited", response=httpx2.Response(429, request=httpx2.Request("POST", "https://example.test")), body=None,
    )
    parsed = SimpleNamespace(usage=None, choices=[SimpleNamespace(
        message=SimpleNamespace(content="Recovered"), finish_reason="stop")])
    raw = SimpleNamespace(headers={}, parse=lambda: parsed)
    create = AsyncMock(side_effect=[provider_error, raw] if recovers_on_retry else provider_error)
    monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", create)
    if recovers_on_retry:
        assert await client._call_provider(client.openai_client, "model", "test prompt", False) == ("Recovered", "model")
    else:
        with pytest.raises(openai.RateLimitError) as caught:
            await client._call_provider(client.openai_client, "model", "test prompt", False)
        assert caught.value is provider_error
    assert create.await_count == deduct.await_count == (2 if recovers_on_retry else 4)
    assert refund.await_count == (1 if recovers_on_retry else 4)
    assert all(call.args == (902,) for call in refund.await_args_list)
    await ai_usage.drain_usage_writes()
    assert "Could not record deferred usage" in caplog.text
    queued = usage_outbox.pending()
    failed_attempts = 1 if recovers_on_retry else 4
    assert len(queued) == failed_attempts * (2 if operation == "acknowledge" else 1) + (2 if recovers_on_retry else 0)
    assert sum(params["fields"]["status"] == "rejected" for _, _, params in queued) == (failed_attempts if operation == "acknowledge" else 0)
    monkeypatch.setattr(usage_outbox, operation, enqueue if operation == "enqueue" else acknowledge)
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []


@pytest.mark.asyncio
async def test_start_is_durable_without_waiting_for_a_neo4j_send(monkeypatch):
    send = AsyncMock(side_effect=AssertionError("start must not send to Neo4j"))
    monkeypatch.setattr(ai_usage, "_send", send)
    call = await asyncio.wait_for(ai_usage.UsageCall.start("openai", "gpt-5.4-mini"), 0.5)
    await ai_usage.drain_usage_writes()
    send.assert_not_awaited()
    events = usage_outbox.pending()
    assert len(events) == 1
    assert events[0][2]["id"] == call.id
    assert events[0][2]["fields"]["status"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("use_fallback", [False, True])
async def test_slow_sqlite_does_not_delay_stream_dispatch_first_tokens_or_fallback(monkeypatch, use_fallback):
    import httpx2
    import openai
    from app.services import ai_usage as reports
    from app.core import llm

    monkeypatch.setattr(llm.settings, "GEMINI_API_KEY", "test-fallback-key")
    monkeypatch.setattr(llm.settings, "GEMINI_API_KEYS", "")
    monkeypatch.setattr(llm.settings, "MODEL_FALLBACK", "gemini-2.5-flash")
    monkeypatch.setattr(llm.settings, "STREAM_FIRST_TOKEN_TIMEOUT", 0.2)
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 0.15)
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.01)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", AsyncMock())
    send = AsyncMock(return_value=False)
    monkeypatch.setattr(ai_usage, "_send", send)
    release = threading.Event()
    enqueue = usage_outbox.enqueue

    def slow_enqueue(*args):
        assert release.wait(3), "test did not release SQLite"
        return enqueue(*args)

    monkeypatch.setattr(usage_outbox, "enqueue", slow_enqueue)
    client = llm.LLMClient()

    async def chunks():
        for text, output in (("Hello", 2), (" world", 20)):
            await asyncio.sleep(0.1)
            yield SimpleNamespace(
                usage=SimpleNamespace(prompt_tokens=10, completion_tokens=output, total_tokens=10 + output),
                choices=[SimpleNamespace(delta=SimpleNamespace(content=text))],
            )

    provider_error = openai.RateLimitError(
        "rate limited", response=httpx2.Response(429, request=httpx2.Request("POST", "https://example.test")), body=None,
    )
    primary = AsyncMock(side_effect=provider_error if use_fallback else lambda **kwargs: chunks())
    fallback = AsyncMock(side_effect=lambda **kwargs: chunks())
    monkeypatch.setattr(client.openai_client.chat.completions, "create", primary)
    monkeypatch.setattr(client.gemini_client.chat.completions, "create", fallback)

    async def consume():
        return [token async for token in client.generate_stream("test")]

    try:
        # Both provider dispatch and usage-bearing first chunks finish while
        # SQLite is still blocked, even though its wait exceeds the provider timer.
        assert await asyncio.wait_for(consume(), 1.5) == ["Hello", " world"]
        assert not release.is_set()
        primary.assert_awaited_once()
        assert fallback.await_count == int(use_fallback)
        send.assert_not_awaited()
        today = datetime.now(ai_usage.REPORT_ZONE).date()
        assert await reports.usage_sync_status({(today, today)}) == ("syncing", None)
    finally:
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 3)
    assert all(entry.args[1]["fields"]["status"] == "rejected" for entry in send.await_args_list)
    grouped = {}
    for sequence, _, parameters in usage_outbox.pending():
        grouped.setdefault(parameters["id"], []).append((sequence, parameters["fields"]))
    assert len(grouped) == (2 if use_fallback else 1)
    for snapshots in grouped.values():
        assert snapshots[0][1]["status"] == "unknown"
        assert [sequence for sequence, _ in snapshots] == sorted(sequence for sequence, _ in snapshots)
        if snapshots[-1][1]["status"] == "priced":
            assert [fields["output_tokens"] for _, fields in snapshots[1:]] == [2, 20]
        else:
            assert snapshots[-1][1]["status"] == "rejected"


@pytest.mark.asyncio
async def test_cancelled_start_queues_rejection_after_its_pending_enqueue(monkeypatch):
    release, started = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue

    def slow_enqueue(*args):
        started.set()
        assert release.wait(3)
        return enqueue(*args)

    monkeypatch.setattr(usage_outbox, "enqueue", slow_enqueue)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=False))
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 2)
    start = asyncio.create_task(ai_usage.UsageCall.start("openai", "gpt-5.4-mini"))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(start, 0.5)
    finally:
        release.set()
        await ai_usage.drain_usage_writes()
        await asyncio.gather(start, return_exceptions=True)
    events = usage_outbox.pending()
    assert [parameters["fields"]["status"] for _, _, parameters in events] == ["unknown", "rejected"]
    assert events[0][0] < events[1][0]
    assert events[0][2]["id"] == events[1][2]["id"]


@pytest.mark.asyncio
async def test_shutdown_closes_neo4j_while_worker_sqlite_read_is_stalled(monkeypatch):
    from app import main
    from app.core.document_tasks import document_tasks
    from app.services import ingest

    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await ai_usage.drain_usage_writes()
    pending = usage_outbox.pending
    release, started, finished = threading.Event(), threading.Event(), threading.Event()
    worker_tasks = []
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_usage, "_send", send)

    def stalled_pending():
        started.set()
        try:
            assert release.wait(3), "test did not release SQLite"
            return pending()
        finally:
            finished.set()

    async def worker():
        worker_tasks.append(asyncio.current_task())
        await ai_usage.usage_retry_worker()

    async def shutdown(task):
        await ai_usage.shutdown_usage(task, timeout=0.02)

    close = AsyncMock()
    monkeypatch.setattr(usage_outbox, "pending", stalled_pending)
    monkeypatch.setattr(main.neo4j_client, "connect", AsyncMock())
    monkeypatch.setattr(main.neo4j_client, "close", close)
    monkeypatch.setattr(main, "EmbeddingModel", MagicMock())
    monkeypatch.setattr(main, "usage_retry_worker", worker)
    monkeypatch.setattr(main, "shutdown_usage", shutdown)
    monkeypatch.setattr(document_tasks, "shutdown", AsyncMock())
    monkeypatch.setattr(ingest, "recover_processing_documents", AsyncMock())

    async def lifecycle():
        async with main.lifespan(main.app):
            assert await asyncio.to_thread(started.wait, 1)

    try:
        await asyncio.wait_for(lifecycle(), 1)
        close.assert_awaited_once()
        assert not release.is_set()
        send.assert_not_awaited()
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        await asyncio.gather(*worker_tasks, return_exceptions=True)
    send.assert_not_awaited()
    assert [params["id"] for _, _, params in pending()] == [call.id]


@pytest.mark.asyncio
async def test_shutdown_abandons_slow_enqueue_without_sending_deferred_snapshots(monkeypatch):
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.01)
    enqueue = usage_outbox.enqueue
    release, started, finished = threading.Event(), threading.Event(), threading.Event()
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(ai_usage, "_send", send)
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 0.01)

    def stalled_enqueue(*args):
        started.set()
        try:
            assert release.wait(3), "test did not release SQLite"
            return enqueue(*args)
        finally:
            finished.set()

    monkeypatch.setattr(usage_outbox, "enqueue", stalled_enqueue)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    tasks = list(ai_usage._pending_writes)
    try:
        assert await asyncio.to_thread(started.wait, 1)
        await call.complete(response())
        tasks = list(ai_usage._pending_writes)
        await asyncio.wait_for(ai_usage.shutdown_usage(None, timeout=0.02), 0.5)
        assert not release.is_set()
        send.assert_not_awaited()
    finally:
        release.set()
        assert await asyncio.to_thread(finished.wait, 1)
        await asyncio.gather(*tasks, return_exceptions=True)
    send.assert_not_awaited()
    # The committed start was never acknowledged, so it can be replayed on restart.
    assert [params["id"] for _, _, params in usage_outbox.pending()] == [call.id]


def test_sync_watermark_survives_acknowledge_and_reload():
    lower = datetime(2026, 1, 1, tzinfo=timezone.utc)
    upper = datetime(2026, 1, 2, tzinfo=timezone.utc)
    intervals = [(lower, upper)]
    assert usage_outbox.sync_state(intervals) == (0, False)
    parameters = {"id": "watermark-call", "fields": {"created_at": lower, "status": "unknown"}}
    first = usage_outbox.enqueue(ai_usage.START_USAGE, parameters)
    assert usage_outbox.sync_state(intervals) == (first, True)
    usage_outbox.acknowledge(parameters["id"], first)
    importlib.reload(usage_outbox)
    assert usage_outbox.pending() == []
    assert usage_outbox.sync_state(intervals) == (first, False)
    second = usage_outbox.enqueue(ai_usage.UPDATE_USAGE, parameters)
    assert second > first
    usage_outbox.acknowledge(parameters["id"], second)
    assert usage_outbox.sync_state(intervals) == (second, False)


@pytest.mark.asyncio
async def test_direct_completion_is_pending_before_sqlite_commit_and_keeps_report_provisional(monkeypatch):
    from contextlib import asynccontextmanager
    from datetime import date
    from app.api.ai_usage import ai_usage_report
    from app.services import ai_usage as reports

    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=True))
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await ai_usage.drain_usage_writes()
    await ai_usage.retry_usage_writes()
    assert call._start_write.done()
    assert usage_outbox.pending() == []
    day = date.fromisoformat(call.fields["day"])
    intervals = [(datetime.combine(day, datetime.min.time(), ai_usage.REPORT_ZONE).astimezone(timezone.utc),
                  datetime.combine(day + reports.DAY, datetime.min.time(), ai_usage.REPORT_ZONE).astimezone(timezone.utc))]
    generation = usage_outbox.sync_state(intervals)[0]
    release, started = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue

    def stalled_enqueue(*args):
        started.set()
        assert release.wait(3), "test did not release completion enqueue"
        return enqueue(*args)

    manager = object()

    @asynccontextmanager
    async def session(*, bookmark_manager):
        assert bookmark_manager is manager
        yield SimpleNamespace(execute_read=AsyncMock(return_value=(
            {day: {"cost": 0, "calls": 1, "unknown": 1}}, [], [], [], [],
        )))

    monkeypatch.setattr(usage_outbox, "enqueue", stalled_enqueue)
    monkeypatch.setattr(reports.neo4j_client, "driver", SimpleNamespace(session=session, execute_query_bookmark_manager=manager))
    completion = asyncio.create_task(call.complete(response()))
    try:
        assert await asyncio.to_thread(started.wait, 1)
        # SQLite and its durable watermark have not changed yet.
        assert usage_outbox.sync_state(intervals) == (generation, False)
        assert ai_usage.has_pending_writes({(day, day)})
        report = await ai_usage_report(ai_usage.settings.INTERNAL_API_KEY, start=day, end=day)
        assert report["sync"] == {"status": "syncing", "retryAfterSeconds": 5}
        assert report["selected"]["unknownCalls"] == 1
        assert not completion.done()
    finally:
        release.set()
        await asyncio.wait_for(completion, 2)
    assert not ai_usage.has_pending_writes({(day, day)})
    assert usage_outbox.pending()[-1][2]["fields"]["status"] == "priced"
    assert (await reports.usage_sync_status({(day, day)}))[0] == "syncing"
    await ai_usage.retry_usage_writes()
    assert usage_outbox.pending() == []
    status, after_generation = await reports.usage_sync_status({(day, day)})
    assert status == "complete"
    assert after_generation > generation


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "cancel", "cancel_then_error"])
async def test_direct_snapshot_preserves_result_error_and_cancellation(monkeypatch, caplog, outcome):
    from datetime import date

    entered, release = asyncio.Event(), asyncio.Event()
    fields = {"day": "2026-01-01", "status": "priced"}
    marker = object()
    error = sqlite3.OperationalError("disk full")

    async def write(*args, **kwargs):
        # Registration must precede the write coroutine's first await.
        assert ai_usage._pending_writes[asyncio.current_task()] is fields
        entered.set()
        await release.wait()
        if outcome in {"error", "cancel_then_error"}:
            raise error
        return marker

    monkeypatch.setattr(ai_usage, "_write", write)
    call = ai_usage.UsageCall("direct-call", "openai", "model", fields)
    task = asyncio.create_task(call._write_snapshot(fields))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        assert ai_usage.has_pending_writes({(date(2026, 1, 1), date(2026, 1, 1))})
        if outcome.startswith("cancel"):
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert ai_usage.has_pending_writes({(date(2026, 1, 1), date(2026, 1, 1))})
            release.set()
            await ai_usage.drain_usage_writes()
            if outcome == "cancel_then_error":
                assert "Direct usage write failed for call direct-call" in caplog.text
        else:
            release.set()
            if outcome == "error":
                with pytest.raises(sqlite3.OperationalError) as caught:
                    await task
                assert caught.value is error
            else:
                assert await task is marker
        assert not ai_usage.has_pending_writes({(date(2026, 1, 1), date(2026, 1, 1))})
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_shutdown_drains_other_snapshots_after_a_direct_write_fails(monkeypatch, caplog):
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.01)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=False))
    failing_call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await ai_usage.drain_usage_writes()
    enqueue = usage_outbox.enqueue
    release_start, start_entered = threading.Event(), threading.Event()
    release_failure, failure_entered = threading.Event(), threading.Event()
    error = sqlite3.OperationalError("disk full for one completion")

    def store(statement, parameters):
        if parameters["id"] == failing_call.id and parameters["fields"]["status"] == "priced":
            failure_entered.set()
            assert release_failure.wait(3)
            raise error
        if parameters["id"] != failing_call.id and parameters["fields"]["status"] == "unknown":
            start_entered.set()
            assert release_start.wait(3)
        return enqueue(statement, parameters)

    drain_entered = asyncio.Event()
    original_drain = ai_usage.drain_usage_writes

    async def drain():
        drain_entered.set()
        await original_drain()

    monkeypatch.setattr(usage_outbox, "enqueue", store)
    monkeypatch.setattr(ai_usage, "drain_usage_writes", drain)
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 0.01)
    direct = shutdown = None
    tasks = []
    try:
        waiting_call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
        assert await asyncio.to_thread(start_entered.wait, 1)
        await waiting_call.complete(response())  # Deferred behind the blocked start.
        direct = asyncio.create_task(failing_call._write_snapshot(failing_call.fields | {"status": "priced"}, send=False))
        assert await asyncio.to_thread(failure_entered.wait, 1)
        tasks = list(ai_usage._pending_writes)
        shutdown = asyncio.create_task(ai_usage.shutdown_usage(None, timeout=1))
        await asyncio.wait_for(drain_entered.wait(), 1)
        release_failure.set()
        with pytest.raises(sqlite3.OperationalError) as caught:
            await direct
        assert caught.value is error  # The original caller still receives its failure.
        done, _ = await asyncio.wait({shutdown}, timeout=0.05)
        assert not done  # A single failure must not end the shutdown drain early.
        assert "Usage write failed during drain" in caplog.text
        release_start.set()
        await asyncio.wait_for(shutdown, 2)
        assert not waiting_call._deferred_write.cancelled()
        completed = [params["fields"] for _, _, params in usage_outbox.pending()
                     if params["id"] == waiting_call.id and params["fields"]["status"] == "priced"]
        assert len(completed) == 1
        assert completed[0]["cost_nanos"] == 16500
        assert completed[0]["output_tokens"] == 2
    finally:
        release_failure.set()
        release_start.set()
        await asyncio.gather(*(tasks + [task for task in (direct, shutdown) if task is not None]), return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_start_rejects_even_if_enqueue_finishes_before_cancellation(monkeypatch):
    initial_done, hold_start = asyncio.Event(), asyncio.Event()
    reject_entered, release_reject = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue
    wait_for = asyncio.wait_for

    async def hold_after_enqueue(awaitable, timeout):
        result = await wait_for(awaitable, timeout=timeout)
        if timeout == 2:
            initial_done.set()
            await hold_start.wait()
        return result

    def store(statement, parameters):
        if parameters["fields"]["status"] == "rejected":
            reject_entered.set()
            assert release_reject.wait(3), "test did not release rejection enqueue"
        return enqueue(statement, parameters)

    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 2)
    monkeypatch.setattr(ai_usage.asyncio, "wait_for", hold_after_enqueue)
    monkeypatch.setattr(usage_outbox, "enqueue", store)
    monkeypatch.setattr(ai_usage, "_send", AsyncMock(return_value=False))
    start = asyncio.create_task(ai_usage.UsageCall.start("openai", "gpt-5.4-mini"))
    try:
        await wait_for(initial_done.wait(), timeout=1)
        assert len(usage_outbox.pending()) == 1
        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await wait_for(start, timeout=0.5)
        assert await asyncio.to_thread(reject_entered.wait, 1)
        assert not release_reject.is_set()  # Cancellation did not wait for the rejection write.
    finally:
        release_reject.set()
        hold_start.set()
        await ai_usage.drain_usage_writes()
        await asyncio.gather(start, return_exceptions=True)
    events = usage_outbox.pending()
    assert [parameters["fields"]["status"] for _, _, parameters in events] == ["unknown", "rejected"]
    assert events[0][0] < events[1][0]
    assert events[0][2]["id"] == events[1][2]["id"]


@pytest.mark.asyncio
async def test_cancellation_after_provider_dispatch_keeps_unknown_usage(monkeypatch):
    from app.core.llm import LLMClient

    client = LLMClient()
    entered, release = asyncio.Event(), asyncio.Event()
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())

    async def provider(**kwargs):
        entered.set()
        await release.wait()

    create = AsyncMock(side_effect=provider)
    monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", create)
    request = asyncio.create_task(client._call_provider(client.openai_client, "gpt-5.4-mini", "test", False))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        release.set()
        await asyncio.gather(request, return_exceptions=True)
        await ai_usage.drain_usage_writes()
    create.assert_awaited_once()
    events = usage_outbox.pending()
    assert len(events) == 1
    assert events[0][2]["fields"]["status"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_provider_result_returns_after_durable_enqueue_without_waiting_for_neo4j(monkeypatch, streaming):
    from app.chat import context
    from app.core import llm

    monkeypatch.setattr(llm.settings, "MODEL_MAIN", "gpt-5.4-mini")
    client = llm.LLMClient()
    cache = MagicMock()
    cache.__contains__.return_value = False
    monkeypatch.setattr(llm, "cache", cache)
    monkeypatch.setattr(context, "llm_client", client)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.update_from_headers", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", AsyncMock())
    graph_entered, release_graph = asyncio.Event(), asyncio.Event()

    async def deliver(*args, **kwargs):
        graph_entered.set()
        await release_graph.wait()

    execute = AsyncMock(side_effect=deliver)
    monkeypatch.setattr(ai_usage.neo4j_client, "driver", SimpleNamespace(execute_query=execute))
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    if streaming:
        async def chunks():
            yield SimpleNamespace(usage=usage, choices=[SimpleNamespace(delta=SimpleNamespace(content="Hello"))])
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=" world"))])
        create = AsyncMock(side_effect=lambda **kwargs: chunks())
        monkeypatch.setattr(client.openai_client.chat.completions, "create", create)

        async def answer():
            return [token async for token in client.generate_stream("test")]
        work, expected = answer(), ["Hello", " world"]
    else:
        parsed = SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"query":"standalone rewritten question"}'), finish_reason="stop")])
        raw = SimpleNamespace(headers={}, parse=lambda: parsed)
        create = AsyncMock(return_value=raw)
        monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", create)
        work = context.resolve_question("nó là gì?", [{"role": "user", "content": "Explain NULL"}])
        expected = "standalone rewritten question"
    replay = None
    try:
        assert await asyncio.wait_for(work, 0.5) == expected
        create.assert_awaited_once()
        execute.assert_not_awaited()
        # The response is usable, and its completion is already durable even
        # though Neo4j cannot yet accept delivery.
        queued = usage_outbox.pending()
        assert [params["fields"]["status"] for _, _, params in queued] == ["unknown", "priced"]
        assert queued[-1][2]["fields"]["cost_nanos"] == 16500
        assert queued[-1][2]["fields"]["output_tokens"] == 2
        assert not ai_usage._pending_writes
        replay = asyncio.create_task(ai_usage.retry_usage_writes())
        await asyncio.wait_for(graph_entered.wait(), 1)
        assert usage_outbox.pending()  # Delivery is blocked; nothing was acknowledged.
        release_graph.set()
        await asyncio.wait_for(replay, 1)
        assert execute.await_count == 2
        assert usage_outbox.pending() == []
        assert execute.await_args.kwargs["parameters_"]["fields"]["status"] == "priced"
    finally:
        release_graph.set()
        if replay is not None:
            await asyncio.gather(replay, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_caller_before_direct_task_starts_still_enqueues_final_usage(monkeypatch):
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await ai_usage.drain_usage_writes()
    create_task, write = asyncio.create_task, ai_usage._write
    entered, release = asyncio.Event(), asyncio.Event()
    children = []

    async def held_write(*args, **kwargs):
        entered.set()
        await release.wait()
        return await write(*args, **kwargs)

    def cancel_before_child_runs(coro, *args, **kwargs):
        child = create_task(coro, *args, **kwargs)
        if kwargs.get("name") == f"usage-direct-{call.id}":
            assert not entered.is_set()
            children.append(child)
            asyncio.current_task().cancel()
        return child

    monkeypatch.setattr(ai_usage, "_write", held_write)
    monkeypatch.setattr(ai_usage.asyncio, "create_task", cancel_before_child_runs)
    caller = create_task(call.complete(response()))
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(caller, 0.5)
        await asyncio.wait_for(entered.wait(), 1)
        assert len(children) == 1
        assert not children[0].cancelled()
        assert children[0] in ai_usage._pending_writes
        assert [params["fields"]["status"] for _, _, params in usage_outbox.pending()] == ["unknown"]
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 2)
        events = usage_outbox.pending()
        assert [params["fields"]["status"] for _, _, params in events] == ["unknown", "priced"]
        assert events[-1][2]["id"] == call.id
        assert events[-1][2]["fields"]["cost_nanos"] == 16500
        assert events[-1][2]["fields"]["output_tokens"] == 2
        assert children[0] not in ai_usage._pending_writes
    finally:
        release.set()
        await asyncio.gather(caller, *children, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_slow_completion_enqueue_does_not_hold_response_or_stream_done(monkeypatch, streaming):
    from app.chat import context
    from app.core import llm
    from app.services import chat

    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.01)
    monkeypatch.setattr(llm.settings, "MODEL_MAIN", "gpt-5.4-mini")
    client = llm.LLMClient()
    cache = MagicMock()
    cache.__contains__.return_value = False
    monkeypatch.setattr(llm, "cache", cache)
    monkeypatch.setattr(context, "llm_client", client)
    monkeypatch.setattr(chat, "llm_client", client)
    monkeypatch.setattr(chat, "read_answer", lambda *args: None)
    monkeypatch.setattr(chat, "save_answer", lambda *args: None)
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.wait_and_deduct", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.update_from_headers", AsyncMock())
    monkeypatch.setattr("app.core.rate_limiter.token_limiter.refund", AsyncMock())
    send = AsyncMock(return_value=False)
    monkeypatch.setattr(ai_usage, "_send", send)
    enqueue = usage_outbox.enqueue
    entered, release = threading.Event(), threading.Event()

    def slow_enqueue(statement, parameters):
        if parameters["fields"]["status"] == "priced":
            entered.set()
            assert release.wait(3), "test did not release completion storage"
        return enqueue(statement, parameters)

    monkeypatch.setattr(usage_outbox, "enqueue", slow_enqueue)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12)
    if streaming:
        async def chunks():
            for word in ("Hello", " world"):
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=word))])
            yield SimpleNamespace(usage=usage, choices=[])
        monkeypatch.setattr(client.openai_client.chat.completions, "create", AsyncMock(side_effect=lambda **kwargs: chunks()))

        async def answer():
            return [frame async for frame in chat._answer_events("test", [])]
        work = answer()
    else:
        parsed = SimpleNamespace(usage=usage, choices=[SimpleNamespace(
            message=SimpleNamespace(content='{"query":"standalone rewritten question"}'), finish_reason="stop")])
        raw = SimpleNamespace(headers={}, parse=lambda: parsed)
        monkeypatch.setattr(client.openai_client.chat.completions.with_raw_response, "create", AsyncMock(return_value=raw))
        work = context.resolve_question("nó là gì?", [{"role": "user", "content": "Explain NULL"}])
    try:
        result = await asyncio.wait_for(work, 0.5)
        assert await asyncio.to_thread(entered.wait, 1)
        if streaming:
            assert any("event: answer" in frame and "Hello world" in frame for frame in result)
            assert "event: done" in result[-1]
        else:
            assert result == "standalone rewritten question"
        assert not release.is_set()
        assert [params["fields"]["status"] for _, _, params in usage_outbox.pending()] == ["unknown"]
        assert ai_usage._pending_writes
        assert all(not task.cancelled() for task in ai_usage._pending_writes)
    finally:
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 2)
    send.assert_not_awaited()
    queued = usage_outbox.pending()
    assert [params["fields"]["status"] for _, _, params in queued] == ["unknown", "priced"]
    assert queued[-1][2]["fields"]["cost_nanos"] == 16500
    assert queued[-1][2]["fields"]["output_tokens"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("first_fails", [False, True])
async def test_timed_out_completion_keeps_newer_snapshots_ordered(monkeypatch, first_fails):
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.01)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    await ai_usage.drain_usage_writes()
    enqueue = usage_outbox.enqueue
    first_entered, second_entered, release = threading.Event(), threading.Event(), threading.Event()

    def store(statement, parameters):
        output = parameters["fields"].get("output_tokens")
        if output == 2:
            first_entered.set()
            assert release.wait(3), "test did not release first completion"
            if first_fails:
                raise sqlite3.OperationalError("first completion failed")
        elif output == 20:
            second_entered.set()
        return enqueue(statement, parameters)

    monkeypatch.setattr(usage_outbox, "enqueue", store)
    try:
        await asyncio.wait_for(call.complete(response()), 0.5)
        assert await asyncio.to_thread(first_entered.wait, 1)
        await asyncio.wait_for(call.complete(SimpleNamespace(usage=SimpleNamespace(prompt_tokens=10, completion_tokens=20))), 0.5)
        assert not second_entered.is_set()
        assert len(usage_outbox.pending()) == 1
    finally:
        release.set()
        await asyncio.wait_for(ai_usage.drain_usage_writes(), 2)
    outputs = [params["fields"].get("output_tokens") for _, _, params in usage_outbox.pending()]
    assert outputs == ([None, 20] if first_fails else [None, 2, 20])
    assert usage_outbox.pending()[-1][2]["fields"]["cost_nanos"] == 97500


@pytest.mark.asyncio
async def test_deferred_completion_that_finishes_within_budget_is_durable_before_return(monkeypatch):
    monkeypatch.setattr(ai_usage, "START_ENQUEUE_TIMEOUT", 0.01)
    monkeypatch.setattr(ai_usage, "COMPLETION_ENQUEUE_TIMEOUT", 0.5)
    entered, release = threading.Event(), threading.Event()
    enqueue = usage_outbox.enqueue

    def store(statement, parameters):
        if parameters["fields"]["status"] == "unknown":
            entered.set()
            assert release.wait(3), "test did not release initial enqueue"
        return enqueue(statement, parameters)

    monkeypatch.setattr(usage_outbox, "enqueue", store)
    call = await ai_usage.UsageCall.start("openai", "gpt-5.4-mini")
    completion = asyncio.create_task(call.complete(response()))
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        done, _ = await asyncio.wait({completion}, timeout=0.02)
        assert not done
        release.set()
        await asyncio.wait_for(completion, 1)
        assert [params["fields"]["status"] for _, _, params in usage_outbox.pending()] == ["unknown", "priced"]
    finally:
        release.set()
        await asyncio.gather(completion, return_exceptions=True)
        await ai_usage.drain_usage_writes()
