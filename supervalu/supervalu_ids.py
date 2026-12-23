import asyncio
import logging
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1]))

import aiohttp
import polars as pl
from supervalu_api import STOREFRONT

from scraper_common.config import setup_logging
from scraper_common.ids import run_ids_job
from scraper_common.storage import Storage
from scraper_common.storefront import REQUEST_TIMEOUT

logger = logging.getLogger("supervalu_ids")

RETAILER = "supervalu"
REFRESH_HOURS = 7 * 24
# shop.supervalu.ie/sitemap.xml has been frozen at lastmod 2025-02-19, so query the live gateway
# across multiple stores instead. 5550 is SuperValu's only Corporate store ("SuperValu Online")
# and has the broadest catalogue; the rest are regional branches for local/regulated assortment.
# Search lists only what a store sells online, so regional lines need their stores. Measured
# 2026-12-22 against the 12-15 scrape: the first six kept 93.0% of for-sale products, the last six
# (picked greedily by new IDs) raise that to 96.0%; further stores added <0.3% combined.
DEFAULT_STORE_IDS = [
    *("5550", "1708", "260", "1261", "276", "364"),
    *("5557", "322", "1993", "363", "951", "333"),
]
REQUEST_DELAY = float(os.environ.get("SUPERVALU_IDS_DELAY", "0.25"))


def _store_ids() -> list[str]:
    raw = os.environ.get("SUPERVALU_IDS_STORES", "").strip()
    if raw:
        return [s.strip() for s in raw.split(",") if s.strip()]
    return DEFAULT_STORE_IDS


async def scrape_all_stores(*, test_mode: bool = False) -> list[tuple[str, str]]:
    """Return sorted `(product_id, store_id)` pairs so the API scraper queries a known store first."""
    store_by_id: dict[str, str] = {}
    store_ids = _store_ids()[:1] if test_mode else _store_ids()
    async with aiohttp.ClientSession(timeout=REQUEST_TIMEOUT) as session:
        for store_id in store_ids:
            found = await STOREFRONT.fetch_category_ids(
                session,
                store_id,
                request_delay=REQUEST_DELAY,
                page_limit=2 if test_mode else None,
            )
            for pid in found:
                store_by_id.setdefault(pid, store_id)
            logger.info(
                f"Store {store_id}: {len(found)} IDs (running unique total {len(store_by_id)})"
            )
    return sorted(store_by_id.items())


def scrape() -> pl.DataFrame:
    rows = asyncio.run(scrape_all_stores(test_mode=bool(os.environ.get("TEST_MODE"))))
    return pl.DataFrame(
        {
            "product_id": [pid for pid, _ in rows],
            "store_id": [sid for _, sid in rows],
        },
        schema={"product_id": pl.String, "store_id": pl.String},
    )


def main() -> int:
    setup_logging(RETAILER)
    storage = Storage.from_env()
    if os.environ.get("TEST_MODE") and not storage.output_dir:
        raise SystemExit("TEST_MODE requires OUTPUT_DIR so ids/latest is not overwritten")
    return run_ids_job(RETAILER, scrape, storage, min_age_hours=REFRESH_HOURS)


if __name__ == "__main__":
    sys.exit(main())
