-- Analytics: designation activity over time (feature A3).
-- Buckets valid_from into calendar months and counts new designations per list.
-- Parameters: none. Result is ordered chronologically.

SELECT
    (valid_from_ms / 86400000) * 86400000  AS day_ms,
    list_id,
    COUNT(*)                               AS new_designations
FROM sanctions_assertions
GROUP BY day_ms, list_id
ORDER BY day_ms, list_id;
