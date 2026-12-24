{#- Complete daily price facts: when `price_daily_history_glob` is set (Batch Parquet mart runs),
    unions existing historical Parquet partitions with today's `fct_product_price_daily` (replacing
    any `(supermarket, scraped_date)` present in today's run). Otherwise reads `fct_product_price_daily`
    directly (local dev DuckDB and unit tests). -#}
{% macro price_daily_all() %}
{%- set history_glob = var('price_daily_history_glob', none) -%}
{%- if history_glob -%}
SELECT * FROM read_parquet('{{ history_glob }}')
WHERE (supermarket, scraped_date) NOT IN (
    SELECT DISTINCT supermarket, scraped_date FROM {{ ref('fct_product_price_daily') }}
)
UNION ALL BY NAME
SELECT * FROM {{ ref('fct_product_price_daily') }}
{%- else -%}
SELECT * FROM {{ ref('fct_product_price_daily') }}
{%- endif -%}
{% endmacro %}
