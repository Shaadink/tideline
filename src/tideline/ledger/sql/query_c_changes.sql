-- Query (c): what changed between two system times?
--
-- The daily difference a compliance desk reviews: beliefs that began in the window, classified by
-- what they did. A row that restates another is an amendment; one that ends validity is a
-- delisting; one that restates nothing is new.
--
-- The window is half-open on system time, [from, to), so running it for consecutive days covers
-- every change exactly once and never twice.
--
-- Parameters, in order:
--   $1  system_from_ms - start of the window, inclusive
--   $2  system_to_ms   - end of the window, exclusive

select
    assertion_id,
    list_id,
    subject_key,
    subject_name,
    programme,
    measure,
    valid_from_ms,
    valid_to_ms,
    system_from_ms,
    restates_assertion_id,
    restatement_reason,
    case
        when restates_assertion_id is null then 'NEW'
        when valid_to_ms <> 253402214400000 then 'DELISTED'
        else 'AMENDED'
    end as change_kind
from sanctions_assertions
where system_from_ms >= $1
  and system_from_ms <  $2
order by system_from_ms, list_id, subject_key, programme;
