"""Partitioned Parquet mart publisher for the dbt Batch job (replaces DuckLake).

Layout under MART_PREFIX (default `s3://ie-supermarket-data/mart`):
  product_listings/supermarket=<r>/data.parquet                       latest listings per retailer
  product_price_daily/supermarket=<r>/scraped_date=<d>/data.parquet   append-only daily price facts
  price_history/data.parquet                                          SCD2 price & promo versions

Publishing runs only after `dbt build` passes in an ephemeral local DuckDB file: failed builds
never touch MART_PREFIX. Degraded days publish only the ready retailers' partitions, so missing
retailers keep their previous `product_listings` file intact instead of disappearing. Historical
backfills overwrite only the backfilled `product_price_daily` partition and `price_history` without
clobbering newer `product_listings`.
"""

import os
from pathlib import Path

from common import MART_PREFIX, connect

from scraper_common.storage import Storage

STATE_PREFIX = os.environ.get("STATE_PREFIX", "dbt/state")


def built_key(run_date: str, retailer: str) -> str:
    """Marker written once a retailer-day has been built and published."""
    return f"{STATE_PREFIX}/built/{run_date}/{retailer}"


def _has_parquet(prefix: str) -> bool:
    if prefix.startswith("s3://"):
        bucket, _, base = prefix[len("s3://") :].partition("/")
        keys = Storage(bucket=bucket).list_keys(base.rstrip("/") + "/")
        return any(k.endswith(".parquet") for k, _ in keys)
    root = Path(prefix)
    return root.exists() and any(root.rglob("*.parquet"))


def history_glob(mart_prefix: str = MART_PREFIX) -> str | None:
    """Glob for existing daily price Parquet partitions, or None on a fresh mart."""
    daily_root = f"{mart_prefix.rstrip('/')}/product_price_daily"
    if not _has_parquet(daily_root):
        return None
    return f"{daily_root}/*/*/data.parquet"


def latest_listing_date(con, mart_prefix: str, retailer: str) -> str | None:
    """Max scraped_date currently stored in product_listings for `retailer`, or None."""
    dst = f"{mart_prefix.rstrip('/')}/product_listings/supermarket={retailer}/data.parquet"
    if dst.startswith("s3://"):
        bucket, _, key = dst[len("s3://") :].partition("/")
        if Storage(bucket=bucket).get_bytes(key) is None:
            return None
    elif not Path(dst).exists():
        return None
    row = con.execute(f"SELECT max(scraped_date)::VARCHAR FROM read_parquet('{dst}')").fetchone()
    return row[0] if row else None


def _ensure_parent(dst: str) -> None:
    if not dst.startswith("s3://"):
        Path(dst).parent.mkdir(parents=True, exist_ok=True)


def publish(
    db_path: Path,
    run_date: str,
    ready: list[str],
    mart_prefix: str = MART_PREFIX,
    *,
    force_listings: bool = False,
) -> dict[str, int]:
    """Export validated mart tables from `db_path` to partitioned zstd Parquet under `mart_prefix`."""
    root = mart_prefix.rstrip("/")
    con = connect()
    try:
        con.execute(f"ATTACH '{db_path}' AS built (READ_ONLY)")
        counts = {"listings": 0, "price_daily": 0, "price_history": 0}
        for retailer in ready:
            daily_dst = f"{root}/product_price_daily/supermarket={retailer}/scraped_date={run_date}/data.parquet"
            _ensure_parent(daily_dst)
            con.execute(
                f"COPY (SELECT * FROM built.main.fct_product_price_daily "
                f"WHERE supermarket = '{retailer}' ORDER BY id) "
                f"TO '{daily_dst}' (FORMAT parquet, COMPRESSION zstd)"
            )
            counts["price_daily"] += con.execute(
                "SELECT count(*) FROM built.main.fct_product_price_daily WHERE supermarket = ?",
                [retailer],
            ).fetchone()[0]

            existing_date = latest_listing_date(con, root, retailer)
            if force_listings or existing_date is None or run_date >= existing_date:
                list_dst = f"{root}/product_listings/supermarket={retailer}/data.parquet"
                _ensure_parent(list_dst)
                con.execute(
                    f"COPY (SELECT * FROM built.main.fct_product_listings "
                    f"WHERE supermarket = '{retailer}' ORDER BY id) "
                    f"TO '{list_dst}' (FORMAT parquet, COMPRESSION zstd)"
                )
                counts["listings"] += con.execute(
                    "SELECT count(*) FROM built.main.fct_product_listings WHERE supermarket = ?",
                    [retailer],
                ).fetchone()[0]

        hist_dst = f"{root}/price_history/data.parquet"
        _ensure_parent(hist_dst)
        con.execute(
            f"COPY (SELECT * FROM built.main.fct_price_history "
            f"ORDER BY supermarket, id, valid_from) "
            f"TO '{hist_dst}' (FORMAT parquet, COMPRESSION zstd)"
        )
        counts["price_history"] = con.execute(
            "SELECT count(*) FROM built.main.fct_price_history"
        ).fetchone()[0]
        return counts
    finally:
        con.close()
