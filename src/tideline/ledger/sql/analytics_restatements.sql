-- Analytics: restatement activity — assertions with more than one system version (feature A3).
-- A restatement is when a designation's system_to_ms is not the sentinel, meaning it was
-- superseded by a corrected version.

SELECT
    subject_key,
    subject_name,
    list_id,
    COUNT(*)                              AS version_count,
    MIN(system_from_ms)                   AS first_believed_ms,
    MAX(system_from_ms)                   AS last_believed_ms
FROM sanctions_assertions
WHERE system_to_ms != 253402214400000
GROUP BY subject_key, subject_name, list_id
HAVING COUNT(*) > 1
ORDER BY version_count DESC
LIMIT ?;
