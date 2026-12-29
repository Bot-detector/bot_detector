import asyncio
import logging
import time

from bot_detector.clickhouse import ClickHouseClient
from bot_detector.clickhouse.report import REPORT_EVENTS_TABLE, encode_report
from bot_detector.event_queue.adapters.kafka import (
    KafkaConfig,
    KafkaConsumerConfig,
    KafkaSettings,
)
from bot_detector.event_queue.core import QueueConsumer
from bot_detector.event_queue.factory import QueueFactory
from bot_detector.event_queue.structs import ReportsToInsertStruct
from bot_detector.wide_event import WideEventLogger
from prometheus_client import Counter, start_http_server
from pydantic import Field, HttpUrl, PositiveInt, SecretStr
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)
# one event per batch cycle, sampled; errors bypass sampling
wide_event = WideEventLogger(sample_ratio=0.1)
reports_inserted_counter = Counter(
    "worker_report_clickhouse_reports_inserted", "Report rows inserted into ClickHouse"
)
reports_dropped_counter = Counter(
    "worker_report_clickhouse_reports_dropped",
    "Reports with unsupported versions or out-of-range values",
)


class ClickHouseSettings(BaseSettings):
    CLICKHOUSE_URL: HttpUrl = Field(default=...)
    CLICKHOUSE_USER: str = "default"
    CLICKHOUSE_PASSWORD: SecretStr = Field(default=...)
    MAX_BATCH_SIZE: PositiveInt = 10_000
    # below 1ms of remaining budget the poll loop truncates to zero and
    # degenerates to empty polls; keep a usable minimum
    MAX_INTERVAL_MS: PositiveInt = Field(default=5_000, ge=100)
    METRICS_PORT: PositiveInt = 8000


def _dump_error(error: Exception) -> dict[str, str]:
    """JSON-safe error fields for wide events, dumped at the log site."""
    message = str(error).strip()
    if message:
        return {"type": type(error).__name__, "message": message}
    return {"type": type(error).__name__, "repr": repr(error)}


def _emit() -> None:
    """Emits one wide event per batch cycle.

    Errors always log (they crash the worker); routine outcomes log only
    when forced or sampled so the caught-up steady state stays quiet.
    """
    ctx = wide_event.get()
    force_log = bool(ctx.pop("force_log", False))
    if ctx.get("outcome") == "error":
        logger.error(ctx)
    elif force_log:
        ctx.update({"log_reason": "force"})
        logger.info(ctx)
    elif wide_event.sample():
        ctx.update({"log_reason": "sample"})
        logger.info(ctx)


def _ms(started: float) -> float:
    return round((time.monotonic() - started) * 1000, 3)


async def consume_batch(
    queue: QueueConsumer[ReportsToInsertStruct],
    client: ClickHouseClient,
    settings: ClickHouseSettings,
) -> None:
    """Fail before polling again so Kafka can replay an unacknowledged batch.

    Emits one wide event per cycle: outcome, batch counts and stage
    durations. Errors are recorded before re-raising so the crash lands
    in the same event that carries the batch context.
    """
    token = wide_event.set({})
    cycle_started = time.monotonic()
    try:
        poll_started = time.monotonic()
        batch = await queue.get_many(settings.MAX_BATCH_SIZE)
        wide_event.add({"durations_ms": {"poll": _ms(poll_started)}})
        if isinstance(batch, Exception):
            wide_event.add({"outcome": "error", "error": _dump_error(batch)})
            raise batch
        rows = [
            row
            for record in batch
            if (report := record.supported_report()) is not None
            and (row := encode_report(report)) is not None
        ]
        wide_event.add(
            {
                "batch": {
                    "polled": len(batch),
                    "dropped": len(batch) - len(rows),
                    "inserted": len(rows),
                }
            }
        )
        reports_dropped_counter.inc(len(batch) - len(rows))
        if rows:
            insert_started = time.monotonic()
            error = await client.insert_json_each_row(
                table=REPORT_EVENTS_TABLE,
                rows=rows,
            )
            wide_event.add({"durations_ms": {"insert": _ms(insert_started)}})
            if error is not None:
                wide_event.add({"outcome": "error", "error": _dump_error(error)})
                raise error
            reports_inserted_counter.inc(len(rows))

        # A poll containing only rejected records can still advance Kafka offsets.
        # Idle polls re-commit unchanged offsets (~10/s at MAX_INTERVAL_MS=100);
        # tolerable next to tracking "position moved" across the adapter boundary.
        commit_started = time.monotonic()
        error = await queue.commit()
        wide_event.add({"durations_ms": {"commit": _ms(commit_started)}})
        if error is not None:
            wide_event.add({"outcome": "error", "error": _dump_error(error)})
            raise error
        wide_event.add({"outcome": "inserted" if rows else "idle"})
        wide_event.add({"durations_ms": {"total": _ms(cycle_started)}})
    finally:
        _emit()
        wide_event.reset(token)


async def main() -> None:
    settings = ClickHouseSettings()
    config = KafkaConfig(
        topic="reports.to_insert",
        bootstrap_servers=KafkaSettings().bootstrap_servers,
        consumer=True,
        consumer_config=KafkaConsumerConfig(
            group_id="report_clickhouse_worker",
            enable_auto_commit=False,
            consume_timeout_ms=settings.MAX_INTERVAL_MS,
            eager_flush=True,
        ),
    )
    queue = QueueFactory.create_queue(
        model=ReportsToInsertStruct,
        queue_type="consumer",
        backend_type="kafka",
        config=config,
    )
    if isinstance(queue, Exception):
        raise queue
    if not isinstance(queue, QueueConsumer):
        raise TypeError("Expected a Kafka consumer")
    start_http_server(settings.METRICS_PORT)
    client = ClickHouseClient(
        url=str(settings.CLICKHOUSE_URL),
        user=settings.CLICKHOUSE_USER,
        password=settings.CLICKHOUSE_PASSWORD.get_secret_value(),
    )
    async with client:
        await queue.start()
        try:
            while True:
                await consume_batch(queue, client, settings)
        finally:
            await queue.stop()


def run() -> None:
    asyncio.run(main())
