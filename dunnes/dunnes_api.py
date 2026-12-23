import asyncio
import logging
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

import aiohttp

from scraper_common.config import RunConfig, setup_logging
from scraper_common.ids import read_id_hints
from scraper_common.runner import run_scrape
from scraper_common.storage import Storage
from scraper_common.storefront import REQUEST_TIMEOUT, Storefront

logger = logging.getLogger("dunnes_api")

RETAILER = "dunnes"
STOREFRONT = Storefront(
    gateway="https://storefrontgateway.dunnesstoresgrocery.com",
    site="https://www.dunnesstoresgrocery.com",
    user_agents=[
        "Mozilla/5.0 (Windows NT 6.1; WOW64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/45.0.2454.85 Safari/537.36",
        "Mozilla/5.0 (Windows NT 6.1) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/45.0.2454.85 Safari/537.36",
    ],
    store_listing_user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    # Without x-shopping-mode, /products/{id} omits SAVE/HALF PRICE promotions and returns pre-promo prices.
    extra_headers={
        "x-site-host": "https://www.dunnesstoresgrocery.com",
        "x-site-location": "HeadersBuilderInterceptor",
        "x-shopping-mode": "11111111-1111-1111-1111-111111111111",
    },
)


async def scrape(cfg: RunConfig, storage: Storage) -> int:
    ids, store_hints = read_id_hints(storage, RETAILER)
    stores = STOREFRONT.stores_for_chunk(STOREFRONT.fetch_store_ids(), cfg.chunk_id)
    stats: dict[str, int] = {}
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        fetch_one = STOREFRONT.make_fetch_one(session, stores, store_hints=store_hints, stats=stats)
        code = await run_scrape(cfg, storage, ids, fetch_one)
    logger.info(f"Gateway request stats: {stats}")
    return code


def main() -> int:
    setup_logging(RETAILER)
    cfg = RunConfig.from_env(RETAILER, max_not_found_rate=0.85)
    return asyncio.run(scrape(cfg, Storage(cfg.output_dir)))


if __name__ == "__main__":
    sys.exit(main())
