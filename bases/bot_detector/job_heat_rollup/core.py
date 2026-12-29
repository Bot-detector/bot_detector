import asyncio
import logging

from bot_detector.clickhouse import ClickHouseClient
from bot_detector.job_heat_rollup.promote import promote_cascade
from pydantic import Field, HttpUrl, PositiveInt, SecretStr
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)


class Settings(BaseSettings):
    CLICKHOUSE_URL: HttpUrl = Field(default=...)
    CLICKHOUSE_USER: str = "default"
    CLICKHOUSE_PASSWORD: SecretStr = Field(default=...)
    # closed slots are promoted once they ended this long ago; a small
    # completeness margin so in-flight batches land before promotion
    PROMOTION_MARGIN_MINUTES: PositiveInt = 30


async def main() -> None:
    settings = Settings()
    client = ClickHouseClient(
        url=str(settings.CLICKHOUSE_URL),
        user=settings.CLICKHOUSE_USER,
        password=settings.CLICKHOUSE_PASSWORD.get_secret_value(),
    )
    async with client:
        results = await promote_cascade(
            runner=client,
            margin_seconds=settings.PROMOTION_MARGIN_MINUTES * 60,
        )
    for result in results:
        if result.error is not None:
            raise RuntimeError(
                f"heat promotion failed for layer {result.layer.name}"
            ) from result.error
        if result.slots is None:
            logger.info({"msg": "heat layer up to date", "layer": result.layer.name})
            continue
        logger.info(
            {
                "msg": "heat layer promoted",
                "layer": result.layer.name,
                "from": min(result.slots),
                "to": max(result.slots),
                "buckets": len(result.slots),
            }
        )


def run() -> None:
    try:
        asyncio.run(main())
    except Exception:
        logger.exception("job_heat_rollup failed")
        raise SystemExit(1)


if __name__ == "__main__":
    run()
