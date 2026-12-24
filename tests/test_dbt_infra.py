import gzip
import json
import sys
from datetime import date
from pathlib import Path

import duckdb
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "dbt"))

import compact_raw  # noqa: E402
import landing  # noqa: E402
import mart  # noqa: E402
import migrate_lake_to_parquet  # noqa: E402
import precheck  # noqa: E402
from common import connect  # noqa: E402

from scraper_common.storage import Storage  # noqa: E402

PREFIX = "raw/demo/2026-01-01/"


def write_batches(storage: Storage, prefix: str, sizes: list[int]) -> int:
    n = 0
    for i, size in enumerate(sizes):
        records = [
            {"product_id": f"{i}-{j}", "data": {"price": j}, "error": None} for j in range(size)
        ]
        storage.put_jsonl_gz(f"{prefix}demo_raw_chunk0_batch{i:04d}.jsonl.gz", records)
        n += size
    storage.put_json(f"{prefix}_run_summary_chunk0.json", {"status": "ok"})
    storage.put_json(f"{prefix}checkpoints/chunk_0.json", {"done": n})
    return n


def test_put_if_absent_is_a_lock(tmp_path):
    s = Storage(tmp_path)
    assert s.put_if_absent("dbt/LOCK", b"a") is True
    assert s.put_if_absent("dbt/LOCK", b"b") is False
    assert s.get_bytes("dbt/LOCK") == b"a"


def test_list_keys_and_delete_many(tmp_path):
    s = Storage(tmp_path)
    write_batches(s, PREFIX, [2, 3])
    keys = dict(s.list_keys(PREFIX))
    assert f"{PREFIX}checkpoints/chunk_0.json" in keys and len(keys) == 4
    assert s.list_keys("raw/other/") == []
    s.delete_many([k for k in keys if k.endswith(".jsonl.gz")])
    assert [k for k, _ in s.list_keys(PREFIX) if k.endswith(".jsonl.gz")] == []


def test_compact_merges_and_keeps_summaries(tmp_path):
    s = Storage(tmp_path)
    total = write_batches(s, PREFIX, [2, 3, 4])
    assert compact_raw.compact_partition(s, PREFIX).startswith("compacted")
    keys = [k for k, _ in s.list_keys(PREFIX)]
    assert f"{PREFIX}compacted.jsonl.gz" in keys
    assert not [k for k in keys if "batch" in k]
    assert (
        f"{PREFIX}_run_summary_chunk0.json" in keys and f"{PREFIX}checkpoints/chunk_0.json" in keys
    )
    assert compact_raw.count_rows(s.get_bytes(f"{PREFIX}compacted.jsonl.gz")) == total
    rows = connect().execute(
        f"SELECT count(*) FROM read_json('{tmp_path}/{PREFIX}*.jsonl.gz', union_by_name=true)"
    )
    assert rows.fetchone()[0] == total
    assert compact_raw.compact_partition(s, PREFIX) == "nothing to do"


def test_compact_never_remerges_an_existing_compacted_object(tmp_path):
    s = Storage(tmp_path)
    total = write_batches(s, PREFIX, [2, 3])
    batches = [k for k, _ in s.list_keys(PREFIX) if k.endswith(".jsonl.gz")]
    s.put_bytes(f"{PREFIX}compacted.jsonl.gz", b"".join(s.get_bytes(k) for k in sorted(batches)))
    assert compact_raw.compact_partition(s, PREFIX).startswith("finished deletion")
    assert compact_raw.count_rows(s.get_bytes(f"{PREFIX}compacted.jsonl.gz")) == total


def test_compact_refuses_to_delete_when_counts_disagree(tmp_path):
    s = Storage(tmp_path)
    write_batches(s, PREFIX, [2, 3])
    s.put_bytes(f"{PREFIX}compacted.jsonl.gz", gzip.compress(b'{"a": 1}\n'))
    with pytest.raises(RuntimeError, match="rows vs"):
        compact_raw.compact_partition(s, PREFIX)
    assert len([k for k, _ in s.list_keys(PREFIX) if "batch" in k]) == 2


def test_compact_dry_run_changes_nothing(tmp_path):
    s = Storage(tmp_path)
    write_batches(s, PREFIX, [2, 3])
    before = s.list_keys(PREFIX)
    assert compact_raw.compact_partition(s, PREFIX, dry_run=True).startswith("would merge 2")
    assert s.list_keys(PREFIX) == before


def test_compact_only_old_dates_and_skips_ids_dirs(tmp_path):
    s = Storage(tmp_path)
    write_batches(s, "raw/demo/2026-01-01/", [2])
    write_batches(s, "raw/demo/2026-01-09/", [2])
    s.put_bytes("raw/demo/ids/latest/demo_product_ids.parquet", b"x")
    out = compact_raw.compact(s, ["demo"], date(2026, 1, 8))
    assert list(out) == ["raw/demo/2026-01-01/"]
    assert any("batch" in k for k, _ in s.list_keys("raw/demo/2026-01-09/"))
    assert s.get_bytes("raw/demo/ids/latest/demo_product_ids.parquet") == b"x"


def test_landing_writes_one_parquet_partition_per_retailer_day(tmp_path):
    s = Storage(tmp_path / "raw_root")
    total = write_batches(s, "raw/demo/2026-01-01/", [2, 3])
    s.put_bytes(
        "raw/demo/2026-01-01/extra.jsonl.gz",
        gzip.compress((json.dumps({"product_id": "x", "data": {"newKey": 1}}) + "\n").encode()),
    )
    con = connect()
    rows = landing.land(
        con, "demo", "2026-01-01", str(tmp_path / "raw_root" / "raw"), str(tmp_path / "landing")
    )
    assert rows == total + 1
    parquet = tmp_path / "landing" / "demo" / "scraped_date=2026-01-01" / "data.parquet"
    assert parquet.exists()


def test_landing_fails_loudly_when_the_partition_is_missing(tmp_path):
    with pytest.raises(FileNotFoundError, match="no raw batches"):
        landing.land(connect(), "demo", "2026-01-01", str(tmp_path / "raw"), str(tmp_path / "out"))


def make_summary(storage, retailer, day, chunk, total, status="ok"):
    storage.put_json(
        f"raw/{retailer}/{day}/_run_summary_chunk{chunk}.json",
        {"chunk_id": chunk, "total_chunks": total, "status": status, "failures": []},
    )


def test_precheck_classifies_each_retailer_independently(tmp_path):
    s = Storage(tmp_path)
    for chunk in range(2):
        make_summary(s, "a", "2026-01-01", chunk, 2)
    make_summary(s, "b", "2026-01-01", 0, 2)
    make_summary(s, "c", "2026-01-01", 0, 1, status="failed")
    got = precheck.classify(s, "2026-01-01", ["a", "b", "c", "d"])
    assert got["a"] == (precheck.READY, "ok")
    assert got["b"] == (precheck.NOT_READY, "chunks [1] not finished")
    assert got["c"][0] == precheck.FAILED and "scrape gate failed" in got["c"][1]
    assert got["d"] == (precheck.NOT_READY, "no chunk summaries yet")


def _make_built_db(path: Path, day: str, retailers: list[str], price: float = 1.5) -> None:
    con = duckdb.connect(str(path))
    rows_sql = " UNION ALL ".join(
        f"SELECT '{r}:{r}1' AS product_key, '{r}' AS supermarket, '{r}1' AS id, "
        f"DATE '{day}' AS scraped_date, '{r} milk' AS title, '{r} milk' AS title_cleaned, "
        f"{price}::DOUBLE AS price"
        for r in retailers
    )
    con.execute(f"CREATE TABLE fct_product_listings AS {rows_sql}")
    con.execute(
        f"CREATE TABLE fct_product_price_daily AS "
        f"SELECT supermarket, id, scraped_date, title, price FROM ({rows_sql})"
    )
    con.execute(
        f"CREATE TABLE fct_price_history AS "
        f"SELECT supermarket, id, price, scraped_date AS valid_from FROM ({rows_sql})"
    )
    con.close()


def test_mart_publish_preserves_missing_retailer_and_protects_listings_on_backfill(tmp_path):
    mart_root = str(tmp_path / "mart")
    assert mart.history_glob(mart_root) is None

    # Day 2: both tesco and aldi published
    db_d2 = tmp_path / "d2.duckdb"
    _make_built_db(db_d2, "2026-01-02", ["tesco", "aldi"], price=2.0)
    counts = mart.publish(db_d2, "2026-01-02", ["tesco", "aldi"], mart_root)
    assert counts == {"listings": 2, "price_daily": 2, "price_history": 2}
    assert mart.history_glob(mart_root) == f"{mart_root}/product_price_daily/*/*/data.parquet"

    # Day 3 degraded: only aldi ready -> tesco's Day 2 listings stay untouched!
    db_d3 = tmp_path / "d3.duckdb"
    _make_built_db(db_d3, "2026-01-03", ["aldi"], price=2.5)
    mart.publish(db_d3, "2026-01-03", ["aldi"], mart_root)
    con = duckdb.connect()
    listings = con.execute(
        f"SELECT supermarket, scraped_date::VARCHAR, price "
        f"FROM read_parquet('{mart_root}/product_listings/*/data.parquet') ORDER BY 1"
    ).fetchall()
    assert listings == [("aldi", "2026-01-03", 2.5), ("tesco", "2026-01-02", 2.0)]

    # Backfill Day 1: writes Day 1 daily partition without overwriting newer Day 2/3 listings!
    db_d1 = tmp_path / "d1.duckdb"
    _make_built_db(db_d1, "2026-01-01", ["tesco"], price=1.0)
    backfill_counts = mart.publish(db_d1, "2026-01-01", ["tesco"], mart_root)
    assert backfill_counts["listings"] == 0 and backfill_counts["price_daily"] == 1
    tesco_listing = con.execute(
        f"SELECT scraped_date::VARCHAR, price "
        f"FROM read_parquet('{mart_root}/product_listings/supermarket=tesco/data.parquet')"
    ).fetchone()
    assert tesco_listing == ("2026-01-02", 2.0)
    all_daily = con.execute(
        f"SELECT supermarket, scraped_date::VARCHAR, price "
        f"FROM read_parquet('{mart_root}/product_price_daily/*/*/data.parquet') ORDER BY 1, 2"
    ).fetchall()
    assert all_daily == [
        ("aldi", "2026-01-02", 2.0),
        ("aldi", "2026-01-03", 2.5),
        ("tesco", "2026-01-01", 1.0),
        ("tesco", "2026-01-02", 2.0),
    ]


def test_migrate_lake_to_parquet_exports_partitions_from_local_db(tmp_path):
    db = tmp_path / "local.db"
    c = duckdb.connect(str(db))
    c.execute(
        "CREATE TABLE fct_product_price_daily AS "
        "SELECT 'tesco' supermarket, 'p1' id, DATE '2026-01-01' scraped_date, 1.5 price "
        "UNION ALL SELECT 'aldi', 'a1', DATE '2026-01-02', 2.0"
    )
    c.close()
    mart_root = str(tmp_path / "mart")
    assert migrate_lake_to_parquet.migrate(mart_root, local_db=db) == 2
    rows = (
        duckdb.connect()
        .execute(
            f"SELECT supermarket, id, scraped_date::VARCHAR, price "
            f"FROM read_parquet('{mart_root}/product_price_daily/*/*/data.parquet') ORDER BY 1"
        )
        .fetchall()
    )
    assert rows == [("aldi", "a1", "2026-01-02", 2.0), ("tesco", "p1", "2026-01-01", 1.5)]


def test_compact_only_date(tmp_path):
    s = Storage(tmp_path)
    write_batches(s, "raw/demo/2026-01-01/", [2])
    write_batches(s, "raw/demo/2026-01-02/", [2])
    out = compact_raw.compact(s, ["demo"], date(2026, 1, 8), only_date="2026-01-02")
    assert list(out) == ["raw/demo/2026-01-02/"]
    assert any("batch" in k for k, _ in s.list_keys("raw/demo/2026-01-01/"))


def test_final_slot_from_scheduled_hour(monkeypatch):
    import run_dbt

    monkeypatch.delenv("FINAL_ATTEMPT", raising=False)
    monkeypatch.setenv("SCHEDULED_TIME", "2026-01-01T13:30:00Z")
    assert run_dbt.is_final_slot() is False
    monkeypatch.setenv("SCHEDULED_TIME", "2026-01-01T14:30:00Z")
    assert run_dbt.is_final_slot() is True
    monkeypatch.delenv("SCHEDULED_TIME")
    assert run_dbt.is_final_slot() is False
    monkeypatch.setenv("FINAL_ATTEMPT", "1")
    assert run_dbt.is_final_slot() is True
    assert run_dbt.resolve_run_date.__name__


def test_compact_floor_bounds_the_window(tmp_path):
    s = Storage(tmp_path)
    for day in ("2026-01-01", "2026-01-05"):
        write_batches(s, f"raw/demo/{day}/", [2])
    out = compact_raw.compact(s, ["demo"], date(2026, 1, 8), floor=date(2026, 1, 4))
    assert list(out) == ["raw/demo/2026-01-05/"]
    assert any("batch" in k for k, _ in s.list_keys("raw/demo/2026-01-01/"))


def run_main(monkeypatch, tmp_path, ready=("tesco", "aldi", "dunnes", "supervalu")):
    """Run main() with dbt/landing/publish faked; `ready` retailers get ok summaries for 2026-01-01."""
    import run_dbt

    store = Storage(tmp_path / "store")
    for retailer in ready:
        make_summary(store, retailer, "2026-01-01", 0, 1)
    local_db = tmp_path / "dbt_run.duckdb"
    calls, published, submitted = [], [], []

    def fake_dbt(run_date, retailers, hist_glob=None):
        calls.append(list(retailers))
        local_db.write_bytes(b"built")
        return 0

    def fake_publish(db_path, run_date, retailers, mart_prefix):
        published.append(list(retailers))
        return {"listings": len(retailers), "price_daily": len(retailers), "price_history": 1}

    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "store"))
    monkeypatch.setenv("RUN_DATE", "2026-01-01")
    monkeypatch.delenv("FINAL_ATTEMPT", raising=False)
    monkeypatch.delenv("SCHEDULED_TIME", raising=False)
    monkeypatch.setattr(run_dbt, "LOCAL_DB", local_db)
    monkeypatch.setattr(run_dbt, "MART_PREFIX", str(tmp_path / "mart"))
    monkeypatch.setattr(run_dbt, "run_dbt", fake_dbt)
    monkeypatch.setattr(run_dbt, "publish", fake_publish)
    monkeypatch.setattr(
        run_dbt, "submit_embed_job", lambda run_date: submitted.append(run_date) or "job-123"
    )
    monkeypatch.setattr(run_dbt, "land_all", lambda run_date, retailers: {})
    monkeypatch.setattr(run_dbt, "warnings", lambda path: [])
    alerts = []
    monkeypatch.setattr(run_dbt, "alert", lambda subject, body: alerts.append((subject, body)))
    return run_dbt, store, calls, published, submitted, alerts


def test_main_builds_publishes_submits_embed_and_is_idempotent(monkeypatch, tmp_path):
    run_dbt, store, calls, published, submitted, alerts = run_main(monkeypatch, tmp_path)
    assert run_dbt.main() == 0
    assert calls == [["tesco", "aldi", "dunnes", "supervalu"]]
    assert published == [["tesco", "aldi", "dunnes", "supervalu"]]
    assert submitted == ["2026-01-01"]
    for retailer in run_dbt.RETAILERS:
        assert store.get_bytes(mart.built_key("2026-01-01", retailer)) == b""
    assert alerts[0][0] == "dbt OK for 2026-01-01"
    assert run_dbt.main() == 0 and len(calls) == 1 and len(submitted) == 1  # nothing new: quiet


def test_main_does_not_publish_or_submit_when_dbt_fails(monkeypatch, tmp_path):
    run_dbt, store, _, published, submitted, _ = run_main(monkeypatch, tmp_path)
    monkeypatch.setattr(run_dbt, "run_dbt", lambda run_date, retailers, hist_glob=None: 1)
    assert run_dbt.main() == 1
    assert published == [] and submitted == []
    assert store.get_bytes(mart.built_key("2026-01-01", "tesco")) is None


def test_main_waits_quietly_until_the_final_slot_when_nothing_is_ready(monkeypatch, tmp_path):
    run_dbt, _, calls, published, submitted, alerts = run_main(monkeypatch, tmp_path, ready=())
    assert (
        run_dbt.main() == 0 and calls == [] and published == [] and submitted == [] and alerts == []
    )
    monkeypatch.setenv("FINAL_ATTEMPT", "1")
    assert run_dbt.main() == 1 and calls == [] and "no retailer ready" in alerts[0][0]


def test_main_publishes_ready_retailers_then_adds_the_late_one(monkeypatch, tmp_path):
    run_dbt, store, calls, published, submitted, alerts = run_main(
        monkeypatch, tmp_path, ready=("aldi", "dunnes")
    )
    assert run_dbt.main() == 0
    assert calls == [["aldi", "dunnes"]] and published == [["aldi", "dunnes"]]
    assert submitted == ["2026-01-01"]
    assert "DEGRADED" in alerts[0][0] and "tesco: no chunk summaries yet" in alerts[0][1]
    assert store.get_bytes(mart.built_key("2026-01-01", "tesco")) is None
    assert run_dbt.main() == 0 and len(calls) == 1  # nothing new, not final: quiet
    for retailer in ("tesco", "supervalu"):  # late scrapes finish
        make_summary(store, retailer, "2026-01-01", 0, 1)
    assert run_dbt.main() == 0
    assert calls[1] == ["tesco", "aldi", "dunnes", "supervalu"]
    assert len(submitted) == 2
    assert alerts[-1][0] == "dbt OK for 2026-01-01"


def test_main_reports_a_failed_retailer_once_at_the_final_slot(monkeypatch, tmp_path):
    run_dbt, store, calls, _, _, alerts = run_main(
        monkeypatch, tmp_path, ready=("aldi", "dunnes", "supervalu")
    )
    make_summary(store, "tesco", "2026-01-01", 0, 1, status="failed")
    assert run_dbt.main() == 0 and calls == [["aldi", "dunnes", "supervalu"]]
    assert "scrape gate failed" in alerts[0][1]
    monkeypatch.setenv("FINAL_ATTEMPT", "1")
    assert run_dbt.main() == 0 and len(calls) == 1  # no rebuild
    assert "dbt DEGRADED" in alerts[-1][0]


def test_plan_decisions():
    import run_dbt

    ok, wait, bad = (precheck.READY, "ok"), (precheck.NOT_READY, "x"), (precheck.FAILED, "x")
    names = run_dbt.RETAILERS
    all_ok = dict.fromkeys(names, ok)
    assert run_dbt.plan(all_ok, [], False) == "build"
    assert run_dbt.plan(all_ok, list(names), False) == "done"
    assert run_dbt.plan(dict.fromkeys(names, wait), [], False) == "wait"
    assert run_dbt.plan(dict.fromkeys(names, wait), [], True) == "fail"
    assert run_dbt.plan(dict.fromkeys(names, bad), [], False) == "fail"
    assert run_dbt.plan({**all_ok, "tesco": bad}, [], False) == "build"
    assert run_dbt.plan({**all_ok, "tesco": bad}, ["aldi", "dunnes", "supervalu"], False) == "done"


def test_dbt_command_skips_absent_retailers_and_passes_history_glob(monkeypatch):
    import run_dbt

    seen = {}
    monkeypatch.setattr(run_dbt.subprocess, "call", lambda cmd, env: seen.update(cmd=cmd) or 0)
    run_dbt.run_dbt(
        "2026-01-01", ["aldi", "dunnes"], "s3://b/mart/product_price_daily/*/*/data.parquet"
    )
    cmd = seen["cmd"]
    exclude = cmd[cmd.index("--exclude") + 1 : cmd.index("--vars")]
    assert (
        "source:external_source.tesco+" in exclude and "source:external_source.aldi+" not in exclude
    )
    assert "test_type:unit" in exclude
    dbt_vars = json.loads(cmd[cmd.index("--vars") + 1])
    assert dbt_vars["retailers"] == ["aldi", "dunnes"] and dbt_vars["listing_min_rows"] == 4500
    assert (
        dbt_vars["price_daily_history_glob"] == "s3://b/mart/product_price_daily/*/*/data.parquet"
    )

    run_dbt.run_dbt("2026-01-01", list(run_dbt.RETAILERS))
    dbt_vars_full = json.loads(seen["cmd"][seen["cmd"].index("--vars") + 1])
    assert "listing_min_rows" not in dbt_vars_full
    assert "price_daily_history_glob" not in dbt_vars_full


def test_read_json_union_by_name_survives_new_attribute_keys(tmp_path):
    """Files whose free-form data.attributes object introduces new keys must merge cleanly."""
    (tmp_path / "a.jsonl").write_text(
        json.dumps(
            {
                "product_id": "1",
                "data": {
                    "name": "A",
                    "attributes": {
                        "vegan": True,
                        "IrishMade": {"displayName": "IrishMade", "value": False},
                    },
                },
                "error": None,
            }
        )
        + "\n"
    )
    (tmp_path / "b.jsonl").write_text(
        json.dumps(
            {
                "product_id": "2",
                "data": {
                    "name": "B",
                    "attributes": {
                        "vegan": False,
                        "back To School": {"displayName": "back To School", "value": True},
                    },
                },
                "error": None,
            }
        )
        + "\n"
    )
    con = duckdb.connect()
    rows = con.execute(
        f"""
        SELECT
            product_id,
            data.attributes.vegan AS vegan,
            data.attributes.IrishMade.value AS irish_made,
            data.attributes['back To School'].value AS back_to_school
        FROM read_json('{tmp_path}/*.jsonl', union_by_name=true)
        ORDER BY product_id
        """
    ).fetchall()
    assert rows == [("1", True, False, None), ("2", False, None, True)]
