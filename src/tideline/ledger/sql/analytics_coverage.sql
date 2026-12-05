-- Analytics: designation coverage by sanctions list (feature A3).
-- Returns one row per list_id: total assertions, active count, and
-- the earliest and latest valid_from timestamps.

SELECT
    list_id,
    COUNT(*)                              AS total_assertions,
    COUNT(*) FILTER (WHERE valid_to_ms = 253402214400000)  AS active_count,
    MIN(valid_from_ms)                    AS earliest_valid_from_ms,
    MAX(valid_from_ms)                    AS latest_valid_from_ms
FROM sanctions_assertions
GROUP BY list_id
ORDER BY total_assertions DESC;
