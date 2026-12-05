from app.config.loader import load_strategy_config
from app.config.paths import resolve_strategy_config_path
from app.core.db import create_schema, get_session_factory
from app.core.settings import get_settings
from app.exchange.factory import make_exchange_client
from app.services.ranking_scan import RankingScanService


async def main() -> None:
    settings = get_settings()
    await create_schema()
    config = load_strategy_config(resolve_strategy_config_path(settings.strategy_config_path))
    config.execution_phase = settings.execution_phase
    client = make_exchange_client(settings)
    service = RankingScanService(client, config)
    factory = get_session_factory()
    async with factory() as session:
        snapshot = await service.scan(session)
        print(f"saved snapshot {snapshot.id} items={snapshot.item_count}")
    await client.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
