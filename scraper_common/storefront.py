"""Shared client for the Musgrave-style storefront gateway used by SuperValu and Dunnes."""

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass, field

import aiohttp
import requests

from scraper_common.http import Response, request_with_retry

logger = logging.getLogger(__name__)

NOT_FOUND = "Not found in any store"
MAX_CONSECUTIVE_STORE_ERRORS = 3
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=10, sock_read=30)
CATALOG_TAKE = 100
# Gateway rejects skip + take > 10,000, so stores above this sweep opposite sort orders.
CATALOG_MAX_WINDOW = 10_000
CATALOG_MIN_COVERAGE = 0.98


@dataclass(frozen=True)
class Storefront:
    gateway: str  # e.g. https://storefrontgateway.supervalu.ie
    site: str  # e.g. https://shop.supervalu.ie
    user_agents: list[str]
    store_listing_user_agent: str
    extra_headers: dict[str, str] = field(default_factory=dict)
    stores_per_chunk: int = 60

    def store_listing_headers(self) -> dict:
        return {
            "User-Agent": self.store_listing_user_agent,
            "Accept": "application/json, text/plain, */*",
            "x-site-host": self.site,
            "x-site-location": "HeadersBuilderInterceptor",
            "x-correlation-id": str(uuid.uuid4()),
            "x-shopping-mode": "11111111-1111-1111-1111-111111111111",
            "x-customer-session-id": f"{self.site}|{uuid.uuid4()}",
            "Referer": f"{self.site}/",
        }

    def product_headers(self) -> dict:
        return {
            "User-Agent": random.choice(self.user_agents),
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-GB,en;q=0.9",
            "Accept-Encoding": "gzip, deflate",
            "Origin": self.site,
            "Referer": f"{self.site}/",
            "Connection": "keep-alive",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
            **self.extra_headers,
        }

    def fetch_store_ids(self) -> list:
        response = requests.get(
            f"{self.gateway}/api/stores", headers=self.store_listing_headers(), timeout=30
        )
        response.raise_for_status()
        ids = [store["retailerStoreId"] for store in response.json()["items"]]
        if not ids:
            raise RuntimeError(f"{self.gateway} returned no stores")
        logger.info(f"Loaded {len(ids)} store IDs")
        return ids

    def stores_for_chunk(self, store_ids: list, chunk_id: int) -> list:
        """Each chunk tries a different shuffled subset of stores for better coverage."""
        shuffled = store_ids[:]
        random.Random(chunk_id).shuffle(shuffled)
        return shuffled[: self.stores_per_chunk]

    async def _get(self, session: aiohttp.ClientSession, url: str) -> Response:
        try:
            async with session.get(url, headers=self.product_headers()) as resp:
                if resp.status == 200:
                    return Response(200, data=await resp.json(content_type=None))
                retry_after = resp.headers.get("Retry-After", "")
                return Response(
                    resp.status,
                    error=f"HTTP {resp.status}",
                    retry_after=float(retry_after) if retry_after.isdigit() else None,
                )
        except (aiohttp.ClientError, TimeoutError, ValueError) as e:
            return Response(0, error=f"{type(e).__name__}: {e}")

    def make_fetch_one(
        self,
        session: aiohttp.ClientSession,
        store_ids: list,
        *,
        store_hints: dict[str, str] | None = None,
        stats: dict[str, int] | None = None,
        request_delay: float = 0.0,
        cooldown_base: float = 5.0,
        cooldown_cap: float = 300.0,
    ):
        """Return fetch_one(product_id): first store that has the product wins.

        When `store_hints` maps a product_id to the store that listed it during ID discovery, that
        store is tried before falling back to `store_ids`. `request_delay` paces every HTTP request
        (including fallback store probes) so misses cannot trigger a burst of unpaced requests.
        Any HTTP 429 pushes back a shared cooldown so concurrent workers pause together.
        """
        cooldown_until = 0.0
        next_request_at = 0.0

        async def _get_with_cooldown(url: str) -> Response:
            nonlocal cooldown_until, next_request_at
            if request_delay:
                now = time.monotonic()
                slot = max(now, next_request_at)
                next_request_at = slot + request_delay
                if slot > now:
                    await asyncio.sleep(slot - now)
            wait = cooldown_until - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)
            if stats is not None:
                stats["requests"] = stats.get("requests", 0) + 1
            resp = await self._get(session, url)
            if resp.status == 429:
                if stats is not None:
                    stats["http_429"] = stats.get("http_429", 0) + 1
                pause = min(cooldown_cap, max(resp.retry_after or 0.0, cooldown_base))
                cooldown_until = max(cooldown_until, time.monotonic() + pause)
            return resp

        async def fetch_one(product_id: str) -> dict:
            hint = (
                str(store_hints[product_id]) if store_hints and product_id in store_hints else None
            )
            candidates = (
                [hint, *(s for s in store_ids if str(s) != hint)] if hint is not None else store_ids
            )
            misses = errors = consecutive_errors = 0
            last_error = None
            for store_id in candidates:
                url = f"{self.gateway}/api/stores/{store_id}/products/{product_id}"
                resp = await request_with_retry(lambda url=url: _get_with_cooldown(url), attempts=3)
                if resp.status == 200 and isinstance(resp.data, dict) and resp.data.get("name"):
                    if stats is not None and hint is not None and str(store_id) == hint:
                        stats["hint_hits"] = stats.get("hint_hits", 0) + 1
                    return {
                        "product_id": product_id,
                        "store_id": store_id,
                        "data": resp.data,
                        "error": None,
                    }
                if resp.status in (200, 404):
                    misses += 1
                    consecutive_errors = 0
                else:
                    errors += 1
                    consecutive_errors += 1
                    last_error = resp.error
                    if consecutive_errors >= MAX_CONSECUTIVE_STORE_ERRORS:
                        break
            error = last_error if errors and errors >= misses else NOT_FOUND
            return {"product_id": product_id, "store_id": None, "data": None, "error": error}

        return fetch_one

    async def _fetch_catalog_page(
        self,
        session: aiohttp.ClientSession,
        store_id: str | int,
        category_id: str,
        sort: str,
        skip: int,
    ) -> dict:
        url = (
            f"{self.gateway}/api/stores/{store_id}/categories/{category_id}/search"
            f"?take={CATALOG_TAKE}&skip={skip}&sort={sort}"
        )

        async def send() -> Response:
            try:
                async with session.get(url, headers=self.store_listing_headers()) as resp:
                    if resp.status == 200:
                        return Response(200, data=await resp.json(content_type=None))
                    retry_after = resp.headers.get("Retry-After", "")
                    return Response(
                        resp.status,
                        error=f"HTTP {resp.status}",
                        retry_after=float(retry_after) if retry_after.isdigit() else None,
                    )
            except (aiohttp.ClientError, TimeoutError, ValueError) as e:
                return Response(0, error=f"{type(e).__name__}: {e}")

        res = await request_with_retry(send, attempts=5, base_delay=2.0, max_delay=60.0)
        if res.status != 200 or not isinstance(res.data, dict):
            raise RuntimeError(f"{url} failed: {res.error or f'HTTP {res.status}'}")
        return res.data

    async def _sweep_catalog_sort(
        self,
        session: aiohttp.ClientSession,
        store_id: str | int,
        category_id: str,
        sort: str,
        ids: set[str],
        *,
        request_delay: float,
        page_limit: int | None = None,
        target_total: int | None = None,
        min_coverage: float = CATALOG_MIN_COVERAGE,
        max_stale_pages: int = 5,
    ) -> int:
        total = target_total or 0
        stale_pages = 0
        for page_num, skip in enumerate(range(0, CATALOG_MAX_WINDOW, CATALOG_TAKE), start=1):
            if request_delay and (page_num > 1 or target_total is not None):
                await asyncio.sleep(request_delay)
            data = await self._fetch_catalog_page(session, store_id, category_id, sort, skip)
            total = int(data.get("total") or total)
            items = data.get("items") or []
            before = len(ids)
            for item in items:
                pid = item.get("productId") or item.get("sku")
                if pid is not None:
                    ids.add(str(pid))
            stale_pages = stale_pages + 1 if len(ids) == before else 0
            if (
                page_num == 1
                or page_num % 20 == 0
                or skip + CATALOG_TAKE >= total
                or skip + CATALOG_TAKE >= CATALOG_MAX_WINDOW
            ):
                logger.info(f"Store {store_id} {sort} skip={skip}/{total}: unique={len(ids)}")
            if (
                not items
                or skip + CATALOG_TAKE >= total
                or (page_limit and page_num >= page_limit)
                or (target_total is not None and len(ids) >= total)
                or (
                    target_total is not None
                    and stale_pages >= max_stale_pages
                    and len(ids) >= total * min_coverage
                )
            ):
                break
        return total

    async def fetch_category_ids(
        self,
        session: aiohttp.ClientSession,
        store_id: str | int,
        *,
        category_id: str = "Grocery",
        request_delay: float = 0.5,
        page_limit: int | None = None,
        min_coverage: float = CATALOG_MIN_COVERAGE,
    ) -> set[str]:
        """Collect all product IDs under `category_id` for one store via the gateway search API.

        Uses opposite price sorts when `total > CATALOG_MAX_WINDOW` (10,000) because the gateway
        rejects `skip + take > 10,000`. Does not stop early on a single item's priceNumeric since
        promotional and unit-priced items sort out of order.
        """
        ids: set[str] = set()
        total = await self._sweep_catalog_sort(
            session,
            store_id,
            category_id,
            "price",
            ids,
            request_delay=request_delay,
            page_limit=page_limit,
        )
        if page_limit is not None or total <= CATALOG_MAX_WINDOW:
            return ids

        total = await self._sweep_catalog_sort(
            session,
            store_id,
            category_id,
            "price+desc",
            ids,
            request_delay=request_delay,
            target_total=total,
            min_coverage=min_coverage,
        )
        if total and len(ids) < total * min_coverage:
            raise RuntimeError(
                f"Store {store_id} incomplete coverage: {len(ids)}/{total} "
                f"({len(ids) / total:.1%} < {min_coverage:.0%})"
            )
        return ids
