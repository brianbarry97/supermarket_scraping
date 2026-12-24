import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parents[1]))

import aiohttp

from scraper_common.config import RunConfig, setup_logging
from scraper_common.ids import read_id_hints
from scraper_common.runner import run_scrape
from scraper_common.storage import Storage
from scraper_common.storefront import REQUEST_TIMEOUT, Storefront

logger = logging.getLogger("supervalu_api")

RETAILER = "supervalu"
CONCURRENCY = int(os.environ.get("SUPERVALU_CONCURRENCY", "1"))
REQUEST_DELAY = float(os.environ.get("SUPERVALU_REQUEST_DELAY", "1.0"))
STOREFRONT = Storefront(
    gateway="https://storefrontgateway.supervalu.ie",
    site="https://shop.supervalu.ie",
    user_agents=[
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    ],
    store_listing_user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
    extra_headers={
        "x-site-host": "https://shop.supervalu.ie",
        "x-site-location": "HeadersBuilderInterceptor",
        "x-shopping-mode": "11111111-1111-1111-1111-111111111111",
    },
)


async def scrape(cfg: RunConfig, storage: Storage) -> int:
    ids, store_hints = read_id_hints(storage, RETAILER)
    stores = STOREFRONT.stores_for_chunk(STOREFRONT.fetch_store_ids(), cfg.chunk_id)
    stats: dict[str, int] = {}
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        fetch_one = STOREFRONT.make_fetch_one(
            session,
            stores,
            store_hints=store_hints,
            stats=stats,
            request_delay=REQUEST_DELAY,
        )
        # Pass request_delay=0 here so make_fetch_one paces every HTTP request (including fallback
        # store probes) exactly once without double-sleeping on hint hits.
        code = await run_scrape(
            cfg,
            storage,
            ids,
            fetch_one,
            concurrency=CONCURRENCY,
            request_delay=0,
        )
    logger.info(f"Gateway request stats: {stats}")
    return code


def main() -> int:
    setup_logging(RETAILER)
    cfg = RunConfig.from_env(RETAILER)
    return asyncio.run(scrape(cfg, Storage(cfg.output_dir)))


if __name__ == "__main__":
    sys.exit(main())
