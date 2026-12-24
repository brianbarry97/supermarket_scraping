{#- Slowly-changing price history derived from the complete set of daily facts, so it is correct
    whatever order days were loaded in. A new version starts on the first scrape date where
    price, was_price, unit_price or is_promotion differs from the previous scrape date.
    unit_normalised and price_per_unit_normalised are attributes of a version, not part of the
    change predicate: they derive from price and the unit logic, and replaying old days with newer
    unit logic must not invent versions. valid_to is the date the
    next version starts (exclusive); NULL for the latest version (is_current).

    last_seen_date is the product's latest scrape date (the same on every version row). is_active
    compares it with the latest scrape date loaded for the SAME retailer, so one retailer's missed
    run does not mark the others inactive. active_grace_days (dict var, per retailer) tolerates that many
    missed days: a failed fetch or a store/ID-list shift leaves no daily row, so a product can vanish
    for a few days and come back.
    Live prices: WHERE is_current AND is_active. -#}
WITH all_daily AS (
    {{ price_daily_all() }}
),

daily AS (
    SELECT
        *,
        LAG(price) OVER w AS prev_price,
        LAG(was_price) OVER w AS prev_was_price,
        LAG(unit_price) OVER w AS prev_unit_price,
        LAG(is_promotion) OVER w AS prev_is_promotion,
        LAG(scraped_date) OVER w AS prev_date,
        MAX(scraped_date) OVER (PARTITION BY supermarket, id) AS last_seen_date,
        MAX(scraped_date) OVER (PARTITION BY supermarket) AS latest_scraped_date
    FROM all_daily
    WINDOW w AS (PARTITION BY supermarket, id ORDER BY scraped_date)
),

versions AS (
    SELECT
        *,
        LEAD(scraped_date) OVER (PARTITION BY supermarket, id ORDER BY scraped_date) AS valid_to
    FROM daily
    WHERE prev_date IS NULL
       OR price IS DISTINCT FROM prev_price
       OR was_price IS DISTINCT FROM prev_was_price
       OR unit_price IS DISTINCT FROM prev_unit_price
       OR is_promotion IS DISTINCT FROM prev_is_promotion
)

SELECT
    supermarket::VARCHAR AS supermarket,
    id::VARCHAR AS id,
    title::VARCHAR AS title,
    brand::VARCHAR AS brand,
    price::DOUBLE AS price,
    was_price::DOUBLE AS was_price,
    unit_price::DOUBLE AS unit_price,
    unit_normalised::VARCHAR AS unit_normalised,
    price_per_unit_normalised::DOUBLE AS price_per_unit_normalised,
    is_discount::BOOLEAN AS is_discount,
    is_promotion::BOOLEAN AS is_promotion,
    scraped_date::DATE AS valid_from,
    valid_to::DATE AS valid_to,
    (valid_to IS NULL)::BOOLEAN AS is_current,
    last_seen_date::DATE AS last_seen_date,
    (last_seen_date >= latest_scraped_date - ({{ active_grace_days('supermarket') }}) * INTERVAL 1 DAY)::BOOLEAN AS is_active
FROM versions
