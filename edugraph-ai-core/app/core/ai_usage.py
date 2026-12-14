"""Record provider calls without persisting conversational content."""

import asyncio
import logging
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from app.config import settings
from app.db.neo4j_client import neo4j_client
from app.core import usage_outbox
from app.core.document_tasks import to_thread_owned

logger = logging.getLogger(__name__)
REPORT_ZONE = timezone(timedelta(hours=7), "Asia/Ho_Chi_Minh")
USD_NANOS = 1_000_000_000
START_ENQUEUE_TIMEOUT = 0.05
COMPLETION_ENQUEUE_TIMEOUT = 0.05
_pending_writes: dict[asyncio.Task, dict] = {}
_write_generations: dict[str, int] = {}
USAGE_DDL = (
    "CREATE CONSTRAINT ai_usage_id IF NOT EXISTS FOR (u:AiUsage) REQUIRE u.id IS UNIQUE",
    "CREATE INDEX ai_usage_day IF NOT EXISTS FOR (u:AiUsage) ON (u.day)",
)
START_USAGE = """
    MERGE (u:AiUsage {id: $id})
    ON CREATE SET u += $fields, u.snapshot_sequence = $sequence
"""
UPDATE_USAGE = """
    MERGE (u:AiUsage {id: $id})
    SET u.snapshot_sequence = coalesce(u.snapshot_sequence, 0)
    WITH u
    WHERE u.snapshot_sequence < $sequence
    SET u += $fields, u.snapshot_sequence = $sequence
"""
# The dependent SET above acquires the node's write lock before the sequence
# check. Keep the check and snapshot update in that same locked transaction.

# Standard text rates in USD per million tokens. Deployment overrides take precedence.
# https://developers.openai.com/api/docs/models/gpt-5.4-mini
# https://ai.google.dev/gemini-api/docs/pricing#gemini-2.5-flash
DEFAULT_RATES = {
    "openai:gpt-5.4-mini": tuple(map(Decimal, ("0.75", "0.075", "4.50"))),
    "gemini:gemini-2.5-flash": tuple(map(Decimal, ("0.30", "0.03", "2.50"))),
}


@dataclass(frozen=True)
class UsageActor:
    feature: str = "system"
    user_id: str | None = None
    course_id: str | None = None
    session_id: str | None = None
    document_id: str | None = None


actor: ContextVar[UsageActor] = ContextVar("ai_usage_actor", default=UsageActor())


@contextmanager
def usage_actor(feature: str, user_id: str, course_id: str | None, session_id: str | None = None,
                *, document_id: str | None = None):
    token = actor.set(UsageActor(feature, user_id, course_id, session_id, document_id))
    try:
        yield
    finally:
        actor.reset(token)


def usage_values(provider, model, usage, service_tier=None):
    prompt = getattr(usage, "prompt_tokens", None)
    output = getattr(usage, "completion_tokens", None)
    if provider == "gemini":
        # Gemini's OpenAI-compatible endpoint excludes thinking from completion_tokens.
        # total_tokens includes it: thinking = total - prompt - completion.
        # https://discuss.ai.google.dev/t/question-with-usage-in-openai-compatibility/98760
        total = getattr(usage, "total_tokens", None)
        if (all(type(value) is int and value >= 0 for value in (prompt, output, total))
                and total >= prompt + output):
            thinking = total - prompt - output
            output += thinking
        else:
            # Never record a partial output count as a fully priced call.
            output = None
    details = getattr(usage, "prompt_tokens_details", None)
    cached = getattr(details, "cached_tokens", None) or 0
    rates = {**DEFAULT_RATES, **(settings.AI_USAGE_PRICES or {})}
    key = f"{provider}:{model}"
    # OpenAI can return a dated snapshot of the requested model.
    alias = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model) if provider == "openai" else model
    price = rates.get(f"{key}:{service_tier}") or rates.get(f"{provider}:{alias}:{service_tier}")
    if price is None and service_tier in (None, "default", "standard"):
        price = rates.get(key, rates.get(f"{provider}:{alias}"))
    cost = None
    input_cost = cached_cost = output_cost = None
    if (
        price is not None and isinstance(prompt, int) and isinstance(output, int)
        and 0 <= cached <= prompt and output >= 0 and not getattr(details, "cache_write_tokens", 0)
    ):
        input_price, cached_price, output_price = price
        usd_nanos = ((prompt - cached) * input_price + cached * cached_price + output * output_price) * 1000
        cost = int(usd_nanos.to_integral_value(rounding=ROUND_HALF_UP))
        input_cost = int(((prompt - cached) * input_price * 1000).to_integral_value(rounding=ROUND_HALF_UP))
        input_and_cache = ((prompt - cached) * input_price + cached * cached_price) * 1000
        cached_cost = int(input_and_cache.to_integral_value(rounding=ROUND_HALF_UP)) - input_cost
        # Keep the components equal to the recorded total even for fractional nano-USD rates.
        output_cost = cost - input_cost - cached_cost
    return {
        "model": model, "input_tokens": prompt, "cached_input_tokens": cached if prompt is not None else None,
        "output_tokens": output, "cost_nanos": cost, "service_tier": service_tier,
        "input_cost_nanos": input_cost, "cached_input_cost_nanos": cached_cost,
        "output_cost_nanos": output_cost,
        "rates_usd_per_million": [str(value) for value in price] if cost is not None else None,
    }


async def init_usage_schema():
    async with neo4j_client.driver.session() as session:
        for statement in USAGE_DDL:
            await (await session.run(statement)).consume()


async def _write(statement: str, *, send=True, **parameters):
    sequence = await to_thread_owned(usage_outbox.enqueue, statement, parameters)
    if send and await _send(statement, parameters | {"sequence": sequence}):
        await to_thread_owned(usage_outbox.acknowledge, parameters["id"], sequence)


def _register_write(task, fields):
    # Retain a day-level watermark after a task leaves the pending registry.
    # Registration runs before the first await, on the event loop thread.
    day = fields["day"]
    _write_generations[day] = _write_generations.get(day, 0) + 1
    _pending_writes[task] = fields


def usage_write_generation(ranges):
    return sum(
        generation for day, generation in _write_generations.items()
        if any(lower.isoformat() <= day <= upper.isoformat() for lower, upper in ranges)
    )


def has_pending_writes(ranges):
    return any(
        lower.isoformat() <= fields["day"] <= upper.isoformat()
        for fields in _pending_writes.values() for lower, upper in ranges
    )


def has_pending_writes_between(start, end):
    # OpenAI reports use UTC instants, not the local reporting-day field.
    return any(start <= fields["created_at"] < end for fields in _pending_writes.values())


async def drain_usage_writes():
    # Finish disk enqueues and their deferred snapshots on shutdown, leaving
    # committed events available for replay on the next startup.
    def finished(task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Usage write failed during drain: %s", task.get_name(), exc_info=error)

    while _pending_writes:
        tasks = list(_pending_writes)
        for task in tasks:
            task.add_done_callback(finished)
        await asyncio.gather(*tasks, return_exceptions=True)


async def shutdown_usage(worker, timeout=5.0):
    # Cancellation of to_thread_owned eventually re-raises CancelledError before
    # returning to _send. Its SQLite thread can finish without starting a retry.
    if worker is not None:
        worker.cancel()
    drain = asyncio.create_task(drain_usage_writes(), name="ai-usage-drain")
    tasks = {drain} | ({worker} if worker is not None else set())

    def finished(task):
        if not task.cancelled() and (error := task.exception()) is not None:
            logger.error("Usage shutdown task failed", exc_info=error)

    try:
        _, pending = await asyncio.wait(tasks, timeout=timeout)
        if pending:
            logger.warning("Usage shutdown exceeded %.1fs; leaving queued events for replay", timeout)
    finally:
        # Do not join again: cancellation may still be draining a stalled thread.
        # Include deferred snapshots so none can send after Neo4j cleanup begins.
        for task in tasks | set(_pending_writes):
            if not task.done():
                task.cancel()
            task.add_done_callback(finished)


async def _send(statement, parameters):
    driver = neo4j_client.driver
    if driver is None:
        logger.warning("AI usage could not be stored because Neo4j is disconnected")
        return False
    try:
        async with asyncio.timeout(3):
            # Upgrade legacy outbox statements too, so previously queued snapshots
            # cannot bypass the sequence guard after deployment.
            statement = START_USAGE if "ON CREATE" in statement else UPDATE_USAGE
            await driver.execute_query(statement, parameters_=parameters)
        return True
    except Exception:
        logger.exception("Could not persist AI usage call %s", parameters["id"])
        return False


async def retry_usage_writes():
    for sequence, statement, parameters in await to_thread_owned(usage_outbox.pending):
        if not await _send(statement, parameters | {"sequence": sequence}):
            break
        await to_thread_owned(usage_outbox.acknowledge, parameters["id"], sequence)


async def usage_retry_worker():
    while True:
        try:
            await retry_usage_writes()
        except Exception:
            logger.exception("Could not replay pending AI usage events")
        await asyncio.sleep(5)


@dataclass(frozen=True)
class UsageCall:
    id: str
    provider: str
    model: str
    fields: dict
    _start_write: asyncio.Task | None = field(default=None, repr=False, compare=False)
    _deferred_write: asyncio.Task | None = field(default=None, repr=False, compare=False)

    @classmethod
    async def start(cls, provider: str, model: str):
        current = actor.get()
        now = datetime.now(timezone.utc)
        call = cls(uuid4().hex, provider, model, {
            "created_at": now, "day": now.astimezone(REPORT_ZONE).date().isoformat(),
            "provider": provider, "model": model, "feature": current.feature,
            "project_id": (settings.OPENAI_USAGE_PROJECT_ID.strip() or None) if provider == "openai" else None,
            "user_id": current.user_id, "course_id": current.course_id, "session_id": current.session_id,
            "document_id": current.document_id,
            "status": "unknown",
        })

        async def enqueue():
            try:
                # Only SQLite is on the start path; the worker sends to Neo4j.
                await _write(START_USAGE, send=False, id=call.id, fields=call.fields)
            except Exception:
                logger.exception("Could not record initial usage for call %s", call.id)

        task = asyncio.create_task(enqueue(), name=f"usage-start-{call.id}")
        object.__setattr__(call, "_start_write", task)
        _register_write(task, call.fields)
        task.add_done_callback(lambda completed: _pending_writes.pop(completed, None))
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=START_ENQUEUE_TIMEOUT)
        except TimeoutError:
            # Keep ownership and let SQLite finish without delaying dispatch.
            logger.warning("Initial usage enqueue continues in background for call %s", call.id)
        except asyncio.CancelledError:
            # The caller cannot dispatch until start returns. Queue an ordered
            # rejection independently, even if the initial enqueue just finished.
            await call._write_snapshot(call.fields | {"status": "rejected"}, defer=True)
            raise
        return call

    async def _write_snapshot(self, fields, *, defer=False, send=True, wait=False):
        previous = self._deferred_write or self._start_write
        if not defer and (previous is None or previous.done()):
            task = asyncio.create_task(_write(UPDATE_USAGE, send=send, id=self.id, fields=fields), name=f"usage-direct-{self.id}")
            object.__setattr__(self, "_deferred_write", task)
            _register_write(task, fields)

            def finished(completed):
                _pending_writes.pop(completed, None)
                if not completed.cancelled() and (error := completed.exception()) is not None:
                    logger.error("Direct usage write failed for call %s", self.id, exc_info=error)

            task.add_done_callback(finished)
            return await asyncio.shield(task)

        async def deferred():
            try:
                # Preserve enqueue order if the initial disk write exceeded its
                # budget, without delaying a first token or fallback attempt.
                if previous is not None:
                    try:
                        await asyncio.shield(previous)
                    except Exception:
                        # Each snapshot is complete. A failed older enqueue must
                        # not prevent this newer snapshot from being persisted.
                        pass
                await _write(UPDATE_USAGE, send=send, id=self.id, fields=fields)
            except Exception:
                logger.exception("Could not record deferred usage for call %s", self.id)

        task = asyncio.create_task(deferred(), name=f"usage-snapshot-{self.id}")
        object.__setattr__(self, "_deferred_write", task)
        _register_write(task, self.fields)
        task.add_done_callback(lambda completed: _pending_writes.pop(completed, None))
        if wait:
            return await asyncio.shield(task)

    async def complete(self, response):
        model = getattr(response, "model", None) or self.model
        fields = usage_values(self.provider, model, getattr(response, "usage", None),
                              getattr(response, "service_tier", None))
        fields["status"] = "priced" if fields["cost_nanos"] is not None else "unknown"
        fields["provider_response_id"] = getattr(response, "id", None)
        # Keep graph delivery out of the provider response path. The retry worker
        # delivers snapshots after their durable SQLite enqueue.
        try:
            async with asyncio.timeout(COMPLETION_ENQUEUE_TIMEOUT):
                await self._write_snapshot(self.fields | fields, send=False, wait=True)
        except TimeoutError:
            logger.warning("Completion usage enqueue continues in background for call %s", self.id)

    async def reject_if_unbilled(self, error: Exception):
        status = getattr(error, "status_code", None)
        if status in (400, 401, 403, 404, 422, 429):
            try:
                await self._write_snapshot(self.fields | {"status": "rejected"}, defer=True)
            except Exception:
                # Preserve the provider error so callers can refund and retry.
                # Successfully queued events remain available to the worker.
                logger.exception("Could not record rejected usage for call %s", self.id)
