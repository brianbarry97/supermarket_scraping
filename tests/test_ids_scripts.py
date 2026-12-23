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
