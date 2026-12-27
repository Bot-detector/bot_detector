import asyncio
import logging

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
from prometheus_client import Counter, start_http_server
from pydantic import Field, HttpUrl, PositiveInt, SecretStr
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)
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


async def consume_batch(
    queue: QueueConsumer[ReportsToInsertStruct],
    client: ClickHouseClient,
    settings: ClickHouseSettings,
) -> None:
    """Fail before polling again so Kafka can replay an unacknowledged batch."""
    batch = await queue.get_many(settings.MAX_BATCH_SIZE)
    if isinstance(batch, Exception):
        raise batch
    rows = [
        row
        for record in batch
        if (report := record.supported_report()) is not None
        and (row := encode_report(report)) is not None
    ]
    reports_dropped_counter.inc(len(batch) - len(rows))
    if rows:
        error = await client.insert_json_each_row(
            table=REPORT_EVENTS_TABLE,
            rows=rows,
        )
        if error is not None:
            raise error
        reports_inserted_counter.inc(len(rows))
        logger.info("Inserted %d reports into ClickHouse", len(rows))

    # A poll containing only rejected records can still advance Kafka offsets.
    # Idle polls re-commit unchanged offsets (~10/s at MAX_INTERVAL_MS=100);
    # tolerable next to tracking "position moved" across the adapter boundary.
    error = await queue.commit()
    if error is not None:
        raise error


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
