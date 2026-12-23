import asyncio
import json
import logging
import os
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.append(str(Path(__file__).resolve().parents[1]))

import aiohttp
import polars as pl
from tesco_api import (
    BACKOFF_BASE,
    BACKOFF_CAP,
    MAX_ATTEMPTS,
    TIMEOUT,
    RequestPacer,
    Throttled,
    Unrecoverable,
    _retry_after,
    get_headers,
)

from scraper_common.config import setup_logging
from scraper_common.ids import run_ids_job
from scraper_common.storage import Storage

logger = logging.getLogger("tesco_ids")

RETAILER = "tesco"
REFRESH_HOURS = 20
REQ_PER_SEC = float(os.environ.get("TESCO_IDS_REQ_PER_SEC", "1.0"))
PAGE_SIZE = 500
# Tesco's category endpoint caps results at 10,000; recurse into children before hitting it.
MAX_CATEGORY_TOTAL = 9500

TAXONOMY_QUERY = (
    "query GetTaxonomy { taxonomy(includeInspirationEvents: false) { "
    "id name children { id name children { id name } } } }"
)
CATEGORY_QUERY = (
    "query GetCategory($facet: ID, $page: Int, $count: Int) { "
    "category(facet: $facet, page: $page, count: $count) { "
    "info { total count pageSize page } "
    "results { node { ... on ProductInterface { tpnc } } } } }"
)


def parse_graphql_data(body) -> dict:
    """Return the `data` dict from a Tesco GraphQL response, or raise Throttled."""
    item = body[0] if isinstance(body, list) and body else body
    if not isinstance(item, dict):
        raise Throttled("GraphQL malformed response")
    errors = item.get("errors")
    if errors or "data" not in item or item["data"] is None:
        text = json.dumps(errors)[:300] if errors else "missing data"
        if "too many" in text.lower() or "429" in text:
            raise Throttled("GraphQL 429")
        raise Throttled(f"GraphQL error: {text}")
    return item["data"]


async def _post_graphql(
    session: aiohttp.ClientSession,
    operation: str,
    query: str,
    variables: dict,
    pacer: RequestPacer,
) -> dict:
    payload = [{"operationName": operation, "variables": variables, "query": query}]
    last_error = "unknown"
    for attempt in range(MAX_ATTEMPTS):
        await pacer.wait()
        try:
            async with session.post(
                "https://xapi.tesco.com/", headers=get_headers(), json=payload
            ) as response:
                if response.status == 200:
                    return parse_graphql_data(await response.json(content_type=None))
                if response.status == 429 or response.status >= 500:
                    raise Throttled(f"HTTP {response.status}", _retry_after(response))
                raise Unrecoverable(f"HTTP {response.status}")
        except Unrecoverable:
            raise
        except Throttled as e:
            last_error = e.label
            retry_after = e.retry_after
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            last_error = f"{type(e).__name__}: {e}"[:200]
            retry_after = None
        if attempt == MAX_ATTEMPTS - 1:
            break
        backoff = min(BACKOFF_CAP, BACKOFF_BASE * 2**attempt)
        delay = max(retry_after or 0, backoff) + random.uniform(0, backoff / 2)
        await pacer.penalise(delay)
        logger.warning(
            f"{operation} attempt {attempt + 1} failed ({last_error}); retrying in {delay:.1f}s"
        )
        await asyncio.sleep(delay)
    raise RuntimeError(
        f"Tesco GraphQL {operation} failed after {MAX_ATTEMPTS} attempts: {last_error}"
    )


async def fetch_taxonomy(session: aiohttp.ClientSession, pacer: RequestPacer) -> list[dict]:
    data = await _post_graphql(session, "GetTaxonomy", TAXONOMY_QUERY, {}, pacer)
    nodes = data.get("taxonomy") or []
    logger.info(f"Loaded {len(nodes)} top-level taxonomy nodes")
    return nodes


async def fetch_category_ids(
    session: aiohttp.ClientSession,
    node: dict,
    pacer: RequestPacer,
    *,
    page_limit: int | None = None,
) -> set[str]:
    ids: set[str] = set()
    page = 1
    name = node.get("name", node["id"])
    while True:
        data = await _post_graphql(
            session,
            "GetCategory",
            CATEGORY_QUERY,
            {"facet": node["id"], "page": page, "count": PAGE_SIZE},
            pacer,
        )
        category = data.get("category") or {}
        info = category.get("info") or {}
        total = int(info.get("total") or 0)
        results = category.get("results") or []

        if page == 1 and total > MAX_CATEGORY_TOTAL and node.get("children"):
            logger.info(
                f"{name}: {total} items exceeds {MAX_CATEGORY_TOTAL}; recursing into children"
            )
            for child in node["children"]:
                ids |= await fetch_category_ids(session, child, pacer, page_limit=page_limit)
            return ids

        for item in results:
            tpnc = ((item or {}).get("node") or {}).get("tpnc")
            if tpnc:
                ids.add(str(tpnc))

        logger.info(f"{name} - page {page} ({len(results)}/{total}) - category unique: {len(ids)}")
        if not results or page * PAGE_SIZE >= total or (page_limit and page >= page_limit):
            break
        page += 1
    return ids


async def scrape_all_categories(*, test_mode: bool = False) -> list[str]:
    pacer = RequestPacer(REQ_PER_SEC)
    connector = aiohttp.TCPConnector(limit=2, ttl_dns_cache=300)
    all_ids: set[str] = set()
    async with aiohttp.ClientSession(connector=connector, timeout=TIMEOUT) as session:
        nodes = await fetch_taxonomy(session, pacer)
        if not nodes:
            raise RuntimeError("Tesco taxonomy returned no nodes")
        if test_mode:
            nodes = nodes[:1]
        for node in nodes:
            node_ids = await fetch_category_ids(
                session, node, pacer, page_limit=2 if test_mode else None
            )
            all_ids |= node_ids
            logger.info(f"Finished {node['name']}: running unique total {len(all_ids)}")
    return sorted(all_ids)


def scrape() -> pl.DataFrame:
    ids = asyncio.run(scrape_all_categories(test_mode=bool(os.environ.get("TEST_MODE"))))
    return pl.DataFrame({"id": ids}, schema={"id": pl.String})


def main() -> int:
    setup_logging("tesco_ids")
    storage = Storage.from_env()
    if os.environ.get("TEST_MODE") and not storage.output_dir:
        raise SystemExit("TEST_MODE requires OUTPUT_DIR so ids/latest is not overwritten")
    return run_ids_job(RETAILER, scrape, storage, min_age_hours=REFRESH_HOURS, id_column="id")


if __name__ == "__main__":
    sys.exit(main())
