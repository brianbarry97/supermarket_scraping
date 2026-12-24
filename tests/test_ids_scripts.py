import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from scraper_common import storefront as sf_mod
from scraper_common.storefront import Storefront

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


tesco_ids = _load("tesco_ids", "tesco/tesco_ids.py")


def _make_storefront() -> Storefront:
    return Storefront(
        gateway="https://gateway.example",
        site="https://shop.example",
        user_agents=["ua"],
        store_listing_user_agent="ua",
    )


def test_tesco_parse_graphql_data_handles_ok_and_errors():
    ok = [{"data": {"taxonomy": [{"id": "a"}]}, "status": 200}]
    assert tesco_ids.parse_graphql_data(ok) == {"taxonomy": [{"id": "a"}]}

    with pytest.raises(tesco_ids.Throttled, match="429"):
        tesco_ids.parse_graphql_data([{"errors": [{"message": "Too many requests"}]}])

    with pytest.raises(tesco_ids.Throttled, match="malformed"):
        tesco_ids.parse_graphql_data(["not-a-dict"])

    with pytest.raises(tesco_ids.Throttled, match="missing data"):
        tesco_ids.parse_graphql_data([{"status": 200}])


def test_tesco_fetch_category_ids_recurses_over_cap():
    node = {
        "id": "root",
        "name": "Root",
        "children": [
            {"id": "c1", "name": "C1"},
            {"id": "c2", "name": "C2"},
        ],
    }
    responses = {
        "root": {
            "category": {
                "info": {"total": 10000, "count": 1},
                "results": [{"node": {"tpnc": "111"}}],
            }
        },
        "c1": {
            "category": {
                "info": {"total": 2, "count": 2},
                "results": [{"node": {"tpnc": "111"}}, {"node": {"tpnc": "222"}}],
            }
        },
        "c2": {
            "category": {
                "info": {"total": 1, "count": 1},
                "results": [{"node": {"tpnc": "333"}}, {"node": {}}],
            }
        },
    }

    async def fake_post(_session, _op, _query, variables, _pacer):
        return responses[variables["facet"]]

    with patch.object(tesco_ids, "_post_graphql", side_effect=fake_post):
        ids = asyncio.run(tesco_ids.fetch_category_ids(AsyncMock(), node, AsyncMock()))
    assert ids == {"111", "222", "333"}


def test_storefront_fetch_category_ids_single_pass_under_window(monkeypatch):
    monkeypatch.setattr(sf_mod, "CATALOG_TAKE", 2)
    monkeypatch.setattr(sf_mod, "CATALOG_MAX_WINDOW", 4)
    sf = _make_storefront()
    calls = []

    async def fake_page(_session, _store_id, _cat, sort, skip):
        calls.append((sort, skip))
        if skip == 0:
            return {"total": 3, "items": [{"productId": "1"}, {"sku": "2"}]}
        return {"total": 3, "items": [{"productId": "3"}, {"name": "no-id"}]}

    with patch.object(Storefront, "_fetch_catalog_page", side_effect=fake_page):
        ids = asyncio.run(sf.fetch_category_ids(AsyncMock(), "5550", request_delay=0))
    assert ids == {"1", "2", "3"}
    assert calls == [("price", 0), ("price", 2)]


def test_storefront_fetch_category_ids_sweeps_both_sorts_over_window(monkeypatch):
    monkeypatch.setattr(sf_mod, "CATALOG_TAKE", 2)
    monkeypatch.setattr(sf_mod, "CATALOG_MAX_WINDOW", 4)
    sf = _make_storefront()
    asc_pages = {
        0: {"total": 6, "items": [{"productId": "p1"}, {"productId": "p2"}]},
        2: {"total": 6, "items": [{"productId": "p3"}, {"productId": "p4"}]},
    }
    desc_pages = {
        0: {"total": 6, "items": [{"productId": "p6"}, {"productId": "p5"}]},
        2: {"total": 6, "items": [{"productId": "p4"}, {"productId": "p3"}]},
    }
    calls = []

    async def fake_page(_session, _store_id, _cat, sort, skip):
        calls.append((sort, skip))
        return asc_pages[skip] if sort == "price" else desc_pages[skip]

    with patch.object(Storefront, "_fetch_catalog_page", side_effect=fake_page):
        ids = asyncio.run(sf.fetch_category_ids(AsyncMock(), "412", request_delay=0))
    assert ids == {"p1", "p2", "p3", "p4", "p5", "p6"}
    assert calls == [("price", 0), ("price", 2), ("price+desc", 0)]


def test_storefront_fetch_category_ids_raises_on_incomplete_coverage(monkeypatch):
    monkeypatch.setattr(sf_mod, "CATALOG_TAKE", 2)
    monkeypatch.setattr(sf_mod, "CATALOG_MAX_WINDOW", 2)
    sf = _make_storefront()

    async def fake_page(_session, _store_id, _cat, sort, _skip):
        return {"total": 10, "items": [{"productId": "p1" if sort == "price" else "p9"}]}

    with patch.object(Storefront, "_fetch_catalog_page", side_effect=fake_page):
        with pytest.raises(RuntimeError, match="incomplete coverage"):
            asyncio.run(sf.fetch_category_ids(AsyncMock(), "412", request_delay=0))


def test_storefront_fetch_category_ids_stops_desc_after_stale_pages_above_min_coverage(monkeypatch):
    monkeypatch.setattr(sf_mod, "CATALOG_TAKE", 2)
    monkeypatch.setattr(sf_mod, "CATALOG_MAX_WINDOW", 20)
    sf = _make_storefront()
    calls = []

    async def fake_page(_session, _store_id, _cat, sort, skip):
        calls.append((sort, skip))
        if sort == "price":
            return {"total": 100, "items": [{"productId": f"a{skip}"}, {"productId": f"b{skip}"}]}
        # Repeated IDs from here; already >= 98% if min_coverage=0.1
        return {"total": 100, "items": [{"productId": "a0"}, {"productId": "b0"}]}

    with patch.object(Storefront, "_fetch_catalog_page", side_effect=fake_page):
        ids = asyncio.run(
            sf.fetch_category_ids(AsyncMock(), "5550", request_delay=0, min_coverage=0.1)
        )
    assert len(ids) == 20
    desc_calls = [c for c in calls if c[0] == "price+desc"]
    assert len(desc_calls) == 5


def test_read_id_hints_with_and_without_store_id(tmp_path, monkeypatch):
    import polars as pl

    from scraper_common.ids import read_id_hints
    from scraper_common.storage import Storage

    with_hints = tmp_path / "with_hints.parquet"
    pl.DataFrame({"product_id": ["b", "a", "c"], "store_id": ["5550", "1708", None]}).write_parquet(
        with_hints
    )
    monkeypatch.setenv("IDS_FILE", str(with_hints))
    ids, hints = read_id_hints(Storage(tmp_path), "demo")
    assert ids == ["a", "b", "c"]
    assert hints == {"a": "1708", "b": "5550"}

    without_hints = tmp_path / "without_hints.parquet"
    pl.DataFrame({"product_id": ["2", "1"]}).write_parquet(without_hints)
    monkeypatch.setenv("IDS_FILE", str(without_hints))
    ids, hints = read_id_hints(Storage(tmp_path), "demo")
    assert ids == ["1", "2"]
    assert hints == {}


def test_storefront_make_fetch_one_tries_hint_first_and_falls_back():
    from scraper_common.http import Response

    sf = _make_storefront()
    seen = []
    stats: dict[str, int] = {}

    async def fake_get(_session, url):
        seen.append(url)
        if "/stores/5550/products/p1" in url:
            return Response(200, data={"name": "Milk"})
        if "/stores/1708/products/p2" in url:
            return Response(404, error="HTTP 404")
        if "/stores/260/products/p2" in url:
            return Response(200, data={"name": "Bread"})
        return Response(404, error="HTTP 404")

    with patch.object(Storefront, "_get", side_effect=fake_get):
        fetch_one = sf.make_fetch_one(
            AsyncMock(),
            ["260", "5550"],
            store_hints={"p1": "5550", "p2": "1708"},
            stats=stats,
        )
        r1 = asyncio.run(fetch_one("p1"))
        r2 = asyncio.run(fetch_one("p2"))

    assert r1["store_id"] == "5550" and r1["error"] is None
    assert r2["store_id"] == "260" and r2["error"] is None
    assert len(seen) == 3
    assert seen[0].endswith("/stores/5550/products/p1")
    assert seen[1].endswith("/stores/1708/products/p2")
    assert seen[2].endswith("/stores/260/products/p2")
    assert stats == {"requests": 3, "hint_hits": 1}


def test_storefront_make_fetch_one_tracks_429_and_pauses(monkeypatch):
    from scraper_common.http import Response

    sf = _make_storefront()
    sleeps = []
    stats: dict[str, int] = {}
    calls = 0

    async def fake_sleep(s):
        sleeps.append(s)

    async def fake_get(_session, _url):
        nonlocal calls
        calls += 1
        if calls == 1:
            return Response(429, error="HTTP 429", retry_after=7.0)
        return Response(200, data={"name": "OK"})

    monkeypatch.setattr("scraper_common.storefront.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("scraper_common.http.backoff_delay", lambda *a: 0)
    with patch.object(Storefront, "_get", side_effect=fake_get):
        fetch_one = sf.make_fetch_one(AsyncMock(), ["5550"], stats=stats)
        rec = asyncio.run(fetch_one("p1"))

    assert rec["data"] == {"name": "OK"}
    assert stats == {"requests": 2, "http_429": 1}
    assert any(s > 0 for s in sleeps)


def test_dunnes_and_supervalu_send_promotion_headers():
    for rel_path, site in (
        ("dunnes/dunnes_api.py", "https://www.dunnesstoresgrocery.com"),
        ("supervalu/supervalu_api.py", "https://shop.supervalu.ie"),
    ):
        mod = _load(rel_path.replace("/", "_").replace(".py", ""), rel_path)
        headers = mod.STOREFRONT.product_headers()
        assert headers["x-site-host"] == site
        assert headers["x-site-location"] == "HeadersBuilderInterceptor"
        assert headers["x-shopping-mode"] == "11111111-1111-1111-1111-111111111111"


def test_storefront_make_fetch_one_paces_fallback_store_requests(monkeypatch):
    from scraper_common.http import Response

    sf = _make_storefront()
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)

    async def fake_get(_session, url):
        if "/stores/260/" in url:
            return Response(200, data={"name": "Bread"})
        return Response(404, error="HTTP 404")

    monkeypatch.setattr("scraper_common.storefront.asyncio.sleep", fake_sleep)
    with patch.object(Storefront, "_get", side_effect=fake_get):
        fetch_one = sf.make_fetch_one(AsyncMock(), ["5550", "1708", "260"], request_delay=1.0)
        rec = asyncio.run(fetch_one("p1"))

    assert rec["store_id"] == "260" and rec["error"] is None
    # 3 HTTP requests -> 2 pacing sleeps between fallback store probes.
    assert len(sleeps) == 2 and all(s > 0 for s in sleeps)
