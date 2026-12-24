# dbt_ie_supermarket_analytics

Transforms the scraped retailer data in S3 with dbt + DuckDB. 11 models across 3 layers:

- `staging/` `stg_<retailer>`: rename and cast raw records, drop stale IDs, one row per record (views).
- `intermediate/` `int_<retailer>`: business logic on a shared 46-column contract (tables).
- `marts/`: `fct_product_listings` (all retailers + `product_key`, one row per product per run), `fct_product_price_daily` (daily prices), and `fct_price_history` (SCD2 price & promotion versions derived from the daily facts).
- `seeds/`: `brand_aliases`, `own_brand_overrides`, and the SuperValu taxonomy seeds (`supervalu_taxonomy`, `supervalu_category_map`, `supervalu_product_overrides`). `macros/`: shared logic (units, price parsing, promotions, allergens, dietary flags, text cleaning, run_date, `price_daily_all`).

Embeddings (`ml_common/`) and the BM25 search index are strictly downstream of dbt: after dbt publishes partitioned Parquet marts to `s3://ie-supermarket-data/mart/`, `infra/embed/run_embed.py` embeds new/changed `gemma2-text` titles into a compacted `current.parquet` and `infra/embed/build_serving_db.py` publishes a single daily DuckDB 2.0 `s3://ie-supermarket-data/serving/supermarket.duckdb` (products + BM25 index + `bm25_search()` macro + price history + fixed-size `emb_gemma2_text`).

## Running dbt locally (Fusion)

This project runs locally on **dbt Fusion** (`~/.local/bin/dbt`, alias `dbtf`; embeds DuckDB v1.5.5). With the repo venv active, plain `dbt` resolves to `.venv/bin/dbt` (dbt-core shim), which crashes on Python 3.14. Use the Fusion binary explicitly:

```bash
alias dbtf=~/.local/bin/dbt        # already in ~/.zshrc; or call ~/.local/bin/dbt directly
dbtf build --project-dir dbt --vars '{run_date: 2026-12-15}'
dbtf test  --project-dir dbt --select "test_type:unit"
```

`--static-analysis off` is not needed: the default works. `--static-analysis strict` fails because Fusion's analyzer cannot infer schemas from `read_json(...)`/`read_parquet(...)` external-location sources or DuckDB named table-function arguments (`union_by_name=true`).

## Vars

- `run_date` (YYYY-MM-DD): raw partition read (`raw/{retailer}/{run_date}/`) and the `scraped_date` stamped on rows. Defaults to today (UTC) when omitted; always pass it for scheduled, backfill or rerun builds.
- `use_landing` (default false): read the one-file Parquet copy `{landing_prefix}/{retailer}/scraped_date={run_date}/data.parquet` written by `infra/dbt/landing.py`, instead of raw gzipped JSONL. The Batch job sets it; local runs default to raw. `landing_prefix` defaults to `s3://ie-supermarket-data/landing`.
- `retailers` (default all four): retailers built this run. Models and tests that span retailers loop over it; the scheduled job narrows it on a degraded day (and lowers `listing_min_rows`, default 30000).
- `price_daily_history_glob` (default unset): set by the Batch job to `{mart_prefix}/product_price_daily/*/*/data.parquet` so `fct_price_history` and `assert_price_history_consistent` union existing historical Parquet partitions with today's `fct_product_price_daily` before publishing.

## Batch target (Partitioned Parquet marts)

`infra/dbt/profiles.yml` target `batch` (used by AWS Batch, dbt-core 1.10 + DuckDB 2.0) builds into an ephemeral local DuckDB file (`/tmp/dbt_run.duckdb`). Only after `dbt build` passes does `infra/dbt/mart.py::publish` export zstd Parquet to `s3://ie-supermarket-data/mart/`:

```
mart/product_listings/supermarket=<r>/data.parquet                     latest listings per retailer
mart/product_price_daily/supermarket=<r>/scraped_date=<d>/data.parquet append-only daily price facts
mart/price_history/data.parquet                                        SCD2 price & promotion versions
```

- **Degraded days**: only ready retailers' `product_listings` and `product_price_daily` partitions are written; missing retailers keep their previous `product_listings` file intact.
- **Backfills**: replaying an older `RUN_DATE` overwrites that date's `product_price_daily` partition and rebuilds `price_history` without overwriting newer `product_listings`.
- **Downstream embed + serving DB**: when `EMBED_JOB_DEFINITION` and `JOB_QUEUE` are set, `run_dbt.py` submits the embed + `serving/supermarket.duckdb` Batch job only when a build actually published new data.
- **Migration from DuckLake**: `infra/dbt/migrate_lake_to_parquet.py` exports `fct_product_price_daily` from an existing DuckLake catalog or local DuckDB into `mart/product_price_daily/`.

## Own-brand flag (`is_own_brand`)

Dunnes and SuperValu expose it in the raw payload (`OwnBrand` / `own brand`). Tesco and Aldi do not, so `macros/own_brand.sql` derives it, and the `own_brand_overrides` seed (`supermarket, brand, is_own_brand, source`) overrides the Tesco and Aldi rules:

- **Tesco** (`tesco_is_own_brand`): brand is `tesco...` or `fandf...`, or a Tesco-exclusive label (≥50% of the brand's products and ≥3 products name Tesco Stores/Ireland in `returnTo` or `manufacturer.addresses`). Brandless rows evaluate to `NULL`.
- **Aldi** (`aldi_is_own_brand`): every product is own unless the seed lists its brand as third party (`is_own_brand = false`); a product with no brand is own.

## Brand cleaning and `brand_key`

`brand` is each retailer's own spelling, normalised and whitespace-collapsed (`macros/brand.sql::normalize_brand`). `brand_key` removes all spaces and maps through `seeds/brand_aliases` (`alias_key` → `canonical_key`, one level only, enforced by `assert_brand_aliases_not_chained`). Equal `brand_key` means the same brand; a product with no brand has a `NULL` `brand_key`.

## Raw source reads & availability

Sources use `read_json(..., union_by_name=true)` (`models/staging/raw_s3.yml`) when reading raw JSONL, or `read_parquet` when `use_landing: true`. Stale IDs (`Not found in any store`, `HTTP 404`, `No product returned`, or Tesco GraphQL `product-not-found`) are dropped in staging via `is_stale_id_error`.

Tesco (`data.isForSale`), SuperValu (`data.available`), and Dunnes (`data.available`) keep out-of-stock products with `is_product_available = FALSE` (they retain full prices and categories). Aldi's unavailable rows are delisted stubs with 100% NULL price and category, so `int_aldi` drops them (`WHERE is_product_available IS TRUE`).

## Unit prices

`unit_qty_normalised` turns pack sizes into `kg` / `l` / `m` (including `cm` → `m`). Genuine `mg` (e.g. nasal inhalers) falls through to `1.0` / `each`; Tesco's API quirk that mislabels `g`/`ml` as `'MG'` when `unitOfMeasure` is `kg`/`l` is corrected in `stg_tesco.sql`. For counted items (blank unit, Tesco `sht`/`sngl`/`prs`, Aldi `each`/`pack`/...) it is the item count (`price_per_unit_normalised` to 4 dp), falling back to `1.0` when the title states a conflicting pack count.

## Price history

`fct_product_price_daily` holds one row per product per scrape date (priced rows only). `fct_price_history` derives SCD2 versions from it in a single pass, so load order does not matter.

- A new version starts whenever `price`, `was_price`, `unit_price`, or `is_promotion` changes.
- `is_current`: latest version of the product. `is_active`: `last_seen_date` is within the retailer's `active_grace_days` (`tesco: 2, aldi: 2, dunnes: 8, supervalu: 8`) of that retailer's latest loaded day.
- Current prices of live products: `SELECT * FROM fct_price_history WHERE is_current AND is_active`.
