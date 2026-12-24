WITH source AS (
    SELECT * FROM {{ source('external_source', 'tesco') }}
    -- Discontinued products come back as a GraphQL `product-not-found` error with no data. Filter the
    -- specific errors, not `error IS NOT NULL`, so real failures (429, transport) stay visible to
    -- assert_scrape_error_rate and the null-row tests.
    WHERE NOT coalesce({{ is_stale_id_error('error') }}, false)
)

SELECT
    tpnc AS id,
    'tesco' AS supermarket,
    data.title AS title,
    data.brandName AS brand,
    CAST(data.details.packSize[1].value AS FLOAT) AS quantity,
    -- Tesco's API occasionally mislabels g/ml pack sizes as 'MG' even though unitOfMeasure is kg/l
    -- (e.g. Violife 200g, Obento 250Ml, Dove 35ml). Correct those here so unit_normalisation treats
    -- genuine mg (e.g. nasal inhalers) as 'each'.
    CASE
        WHEN LOWER(data.details.packSize[1].units) = 'mg'
             AND LOWER(data.price.unitOfMeasure) IN ('kg', 'l', 'ltr')
        THEN CASE WHEN regexp_matches(data.title, '(?i)\b\d+\s*ml\b') THEN 'ml' ELSE 'g' END
        ELSE LOWER(data.details.packSize[1].units)
    END AS unit,
    data.price.unitPrice AS unit_price,
    LOWER(data.price.unitOfMeasure) AS unit_of_measure,
    data.price.actual AS price,
    data.promotions[1].metaData.seo.afterDiscountPrice AS promotion_price,
    data.promotions[1].price.beforeDiscount AS price_before_discount,
    data.promotions[1].price.afterDiscount AS price_after_discount,
    {{ utc_to_local_date('data.promotions[1].startDate') }} AS promotion_start_date,
    {{ utc_to_local_date('data.promotions[1].endDate') }} AS promotion_end_date,
    data.promotions[1].description AS promotion_description,
    data.promotions[1].attributes[1] AS promotion_type,
    data.superDepartmentName AS category_1,
    data.departmentName AS category_2,
    data.aisleName AS category_3,
    data.shelfName AS category_4,
    data.description AS item_description,
    data.details.ingredients AS ingredients,
    data.details.allergenInfo AS allergen_info,
    data.foodIcons AS dietary_flags,
    -- Superset of foodIcons: also carries organic certification marks that foodIcons misses
    list_transform(data.icons, lambda x: x.caption) AS certification_flags,
    data.details.nutritionalClaims AS nutritional_claims,
    -- Tesco's own labels that do not say "Tesco" in the brand (Go Cook, Fred & Flo, ...) name Tesco as
    -- returns or manufacturer address; int_tesco turns this into is_own_brand per brand
    regexp_matches(
        coalesce(to_json(data.returnTo)::VARCHAR, '') || ' '
            || coalesce(array_to_string(data.manufacturer.addresses, ' '), ''),
        '(?i)tesco (stores|ireland)'
    ) AS has_tesco_address,
    data.media.defaultImage.url AS image_url,
    data.isForSale AS is_product_available,
    -- price_cut: straight per-unit discount; multibuy: 3-for-2, 2-for-EUR5, meal deals
    COALESCE(list_contains(data.promotions[1].qualities, 'price_cut'), FALSE) AS is_discount,
    COALESCE(list_contains(data.promotions[1].qualities, 'multibuy'), FALSE) AS is_promotion,
    {{ run_date_sql() }} AS scraped_date
FROM source
