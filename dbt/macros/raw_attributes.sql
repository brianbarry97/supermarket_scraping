{#- Read one key of a free-form attributes JSON value (pre-serialised once with to_json(data.attributes)
    in the staging source CTE). The raw object's keys differ by product, day and era: a struct column
    breaks the whole query when a key is missing from the data being read, so go through JSON, where
    an absent key is just NULL. type is a DuckDB type (e.g. BOOLEAN, VARCHAR[]); VARCHAR returns the
    string unquoted (keeps JSON-encoded strings as text). -#}
{% macro raw_attr(attrs_json, key, type) %}
{%- if type == 'VARCHAR' -%}
json_extract_string({{ attrs_json }}, '$."{{ key }}"')
{%- elif type == 'JSON' -%}
json_extract({{ attrs_json }}, '$."{{ key }}"')
{%- else -%}
CAST(json_extract({{ attrs_json }}, '$."{{ key }}"') AS {{ type }})
{%- endif -%}
{% endmacro %}
