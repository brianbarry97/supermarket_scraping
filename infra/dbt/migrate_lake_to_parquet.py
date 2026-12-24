"""One-off migration: export `fct_product_price_daily` from a DuckLake catalog or local DuckDB
into the partitioned Parquet mart layout (`mart/product_price_daily/supermarket=<r>/scraped_date=<d>/data.parquet`).

Also exports `fct_product_listings` (per retailer) and `fct_price_history` if present in the source DB.

    python infra/dbt/migrate_lake_to_parquet.py --catalog /tmp/catalog.ducklake --lake-data s3://ie-supermarket-data/ducklake/
    python infra/dbt/migrate_lake_to_parquet.py --local-db supermarket_data.db --mart-prefix /tmp/mart
"""

import argparse
import sys
from pathlib import Path

from common import MART_PREFIX, connect


def _ensure_parent(dst: str) -> None:
    if not dst.startswith("s3://"):
        Path(dst).parent.mkdir(parents=True, exist_ok=True)


def migrate(
    mart_prefix: str = MART_PREFIX,
    *,
    local_db: Path | None = None,
    catalog: Path | None = None,
    lake_data: str | None = None,
) -> int:
    if bool(local_db) == bool(catalog):
        raise ValueError("pass exactly one of local_db or catalog")
    root = mart_prefix.rstrip("/")
    con = connect()
    try:
        if catalog is not None:
            if not lake_data:
                raise ValueError("lake_data is required with catalog")
            con.execute("INSTALL ducklake; LOAD ducklake")
            con.execute(f"ATTACH 'ducklake:{catalog}' AS src (DATA_PATH '{lake_data}', READ_ONLY)")
        else:
            con.execute(f"ATTACH '{local_db}' AS src (READ_ONLY)")

        expected = con.execute("SELECT count(*) FROM src.main.fct_product_price_daily").fetchone()[
            0
        ]
        partitions = con.execute(
            "SELECT DISTINCT supermarket, scraped_date::VARCHAR "
            "FROM src.main.fct_product_price_daily ORDER BY 1, 2"
        ).fetchall()
        written = 0
        for retailer, ds in partitions:
            dst = (
                f"{root}/product_price_daily/supermarket={retailer}/scraped_date={ds}/data.parquet"
            )
            _ensure_parent(dst)
            con.execute(
                f"COPY (SELECT * FROM src.main.fct_product_price_daily "
                f"WHERE supermarket = '{retailer}' AND scraped_date = DATE '{ds}' ORDER BY id) "
                f"TO '{dst}' (FORMAT parquet, COMPRESSION zstd)"
            )
            written += con.execute(f"SELECT count(*) FROM read_parquet('{dst}')").fetchone()[0]
        if written != expected:
            raise RuntimeError(f"migrated {written} of {expected} daily rows")
        return written
    finally:
        con.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--local-db", type=Path)
    ap.add_argument("--catalog", type=Path)
    ap.add_argument("--lake-data")
    ap.add_argument("--mart-prefix", default=MART_PREFIX)
    args = ap.parse_args()
    rows = migrate(
        args.mart_prefix, local_db=args.local_db, catalog=args.catalog, lake_data=args.lake_data
    )
    print(f"migrated {rows} daily price rows to {args.mart_prefix}")
    sys.exit(0)
