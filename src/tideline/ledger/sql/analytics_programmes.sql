-- Analytics: top designation programmes by assertion count (feature A3).
-- Returns one row per programme: count, list breakdown, and date range.

SELECT
    programme,
    list_id,
    COUNT(*)                              AS assertion_count,
    MIN(valid_from_ms)                    AS earliest_ms,
    MAX(valid_from_ms)                    AS latest_ms
FROM sanctions_assertions
WHERE programme IS NOT NULL AND programme != ''
GROUP BY programme, list_id
ORDER BY assertion_count DESC
LIMIT ?;
