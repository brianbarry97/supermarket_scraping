"""Build the single daily read-only `serving/supermarket.duckdb` for the shopping agent and notebooks.

Combines the partitioned Parquet marts (`mart/product_listings/*/data.parquet`,
`mart/price_history/data.parquet`) with the compacted fixed-size embedding tables
(`ml/embeddings/<spec_id>/current.parquet`), builds the DuckDB 2.0 BM25 full-text index and
`bm25_search(query_text)` macro on `fct_product_listings`, verifies the index and tables, then
uploads the vacuumed file atomically to `output_uri` (S3 or local path).

    python infra/embed/build_serving_db.py \
        --mart-prefix s3://ie-supermarket-data/mart \
        --store s3://ie-supermarket-data/ml \
        --output s3://ie-supermarket-data/serving/supermarket.duckdb
"""

import argparse
import os
import shutil
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import boto3
import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # repo root: ml_common, scraper_common

from ml_common.specs import EmbeddingSpec, get_spec  # noqa: E402
from ml_common.table import CURRENT  # noqa: E402
from scraper_common.config import BUCKET, REGION  # noqa: E402

DEFAULT_MART_PREFIX = f"s3://{BUCKET}/mart"
DEFAULT_STORE = f"s3://{BUCKET}/ml"
DEFAULT_OUTPUT = f"s3://{BUCKET}/serving/supermarket.duckdb"
DEFAULT_SPECS = ("gemma2-text",)


def _table_name(spec: EmbeddingSpec) -> str:
    return "emb_" + spec.name.replace("-", "_")


def _configure_s3(con: duckdb.DuckDBPyConnection, uris: list[str]) -> None:
    if any(u.startswith("s3://") for u in uris):
        con.execute("INSTALL httpfs; LOAD httpfs")
        con.execute(f"CREATE SECRET (TYPE s3, PROVIDER credential_chain, REGION '{REGION}')")


def build_serving_db(
    mart_prefix: str,
    store_uri: str,
    specs: list[EmbeddingSpec],
    output_uri: str,
) -> dict[str, int]:
    """Build a fresh, indexed serving DuckDB file and upload/copy it to `output_uri`."""
    mart_root = mart_prefix.rstrip("/")
    store_root = store_uri.rstrip("/")
    listings_glob = f"{mart_root}/product_listings/*/data.parquet"
    history_path = f"{mart_root}/price_history/data.parquet"

    with tempfile.TemporaryDirectory() as tmp:
        local_db = Path(tmp) / "supermarket.duckdb"
        con = duckdb.connect(str(local_db))
        try:
            _configure_s3(con, [mart_root, store_root])
            con.execute(f"SET memory_limit='{os.environ.get('DUCKDB_MEMORY_LIMIT', '4GB')}'")

            con.execute(
                f"CREATE TABLE fct_product_listings AS "
                f"SELECT * FROM read_parquet('{listings_glob}') ORDER BY supermarket, id"
            )
            con.execute(
                f"CREATE TABLE fct_price_history AS "
                f"SELECT * FROM read_parquet('{history_path}') ORDER BY supermarket, id, valid_from"
            )

            # Build BM25 full-text index on the same DuckDB 2.0 version that ml/agents.py runs
            con.execute("INSTALL fts; LOAD fts")
            con.execute(
                "PRAGMA create_fts_index("
                "'fct_product_listings', 'product_key', "
                "'title_cleaned', 'brand', 'category_1', 'category_2', 'category_3', 'category_4', "
                "overwrite = 1)"
            )
            con.execute(
                "CREATE OR REPLACE MACRO bm25_search(query_text) AS TABLE "
                "SELECT product_key, score FROM ("
                "  SELECT product_key, "
                "         fts_main_fct_product_listings.match_bm25(product_key, query_text) AS score "
                "  FROM fct_product_listings"
                ") WHERE score IS NOT NULL"
            )

            con.execute(
                "CREATE TABLE dim_embedding_specs ("
                "  spec_id VARCHAR, name VARCHAR, model_id VARCHAR, model_revision VARCHAR, "
                "  modality VARCHAR, prefix VARCHAR, dim INTEGER, image_tokens INTEGER, "
                "  n_items BIGINT, n_vectors BIGINT, embedded_from TIMESTAMP, embedded_to TIMESTAMP"
                ")"
            )

            counts: dict[str, int] = {}
            for spec in specs:
                tbl = _table_name(spec)
                parquet_uri = f"{store_root}/{spec.table_prefix}/{CURRENT}"
                dim = con.execute(
                    f"SELECT max(len(embedding)) FROM read_parquet('{parquet_uri}')"
                ).fetchone()[0]
                if not dim:
                    raise RuntimeError(f"no embeddings found in {parquet_uri}")
                con.execute(
                    f"CREATE TABLE {tbl} AS "
                    f"SELECT supermarket::VARCHAR AS supermarket, id::VARCHAR AS id, "
                    f"       coalesce(vector_index, 0)::INTEGER AS vector_index, "
                    f"       embedding::FLOAT[{int(dim)}] AS embedding, "
                    f"       content_key::VARCHAR AS content_key, "
                    f"       embedded_at::TIMESTAMP AS embedded_at "
                    f"FROM read_parquet('{parquet_uri}') "
                    f"WHERE status = 'ok' "
                    f"ORDER BY supermarket, id, vector_index"
                )
                n_items, n_vectors, emb_from, emb_to = con.execute(
                    f"SELECT count(DISTINCT (supermarket, id)), count(*), "
                    f"       min(embedded_at), max(embedded_at) FROM {tbl}"
                ).fetchone()
                con.execute(
                    "INSERT INTO dim_embedding_specs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        spec.spec_id,
                        spec.name,
                        spec.model_id,
                        spec.revision,
                        spec.modality,
                        spec.prefix,
                        int(dim),
                        spec.image_tokens,
                        n_items,
                        n_vectors,
                        emb_from,
                        emb_to,
                    ],
                )
                counts[tbl] = n_vectors

            # Sanity checks before publishing
            n_listings = con.execute("SELECT count(*) FROM fct_product_listings").fetchone()[0]
            n_docs = con.execute(
                "SELECT count(*) FROM fts_main_fct_product_listings.docs"
            ).fetchone()[0]
            if n_listings == 0 or n_docs != n_listings:
                raise RuntimeError(
                    f"FTS index mismatch: {n_docs} indexed docs vs {n_listings} listings"
                )
            con.execute("SELECT count(*) FROM bm25_search('milk')").fetchone()
            counts["fct_product_listings"] = n_listings
            counts["fct_price_history"] = con.execute(
                "SELECT count(*) FROM fct_price_history"
            ).fetchone()[0]
            con.execute("CHECKPOINT")
        finally:
            con.close()

        if output_uri.startswith("s3://"):
            parsed = urlparse(output_uri)
            boto3.client("s3").upload_file(str(local_db), parsed.netloc, parsed.path.lstrip("/"))
        else:
            dst = Path(output_uri)
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(local_db, dst)
        return counts


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--mart-prefix", default=os.environ.get("MART_PREFIX", DEFAULT_MART_PREFIX))
    ap.add_argument("--store", default=os.environ.get("EMBEDDINGS_STORE", DEFAULT_STORE))
    ap.add_argument("--output", default=os.environ.get("SERVING_DB_URI", DEFAULT_OUTPUT))
    ap.add_argument(
        "--specs",
        default=os.environ.get("EMBED_SPECS", ",".join(DEFAULT_SPECS)),
        help="comma-separated spec names",
    )
    args = ap.parse_args()
    specs = [get_spec(s.strip()) for s in args.specs.split(",") if s.strip()]
    counts = build_serving_db(args.mart_prefix, args.store, specs, args.output)
    print(f"built {args.output}: {counts}")
