-- Query (b): every belief TIDELINE has ever held about one subject.
--
-- The investigator's view: not "is this entity sanctioned" but "what have we said about it, when
-- did we say it, and what changed". Closed system-time rows are included on purpose - they are
-- the record of what we told a customer before we knew better.
--
-- Parameters, in order:
--   $1  subject_key - the publisher's own key, for example 'ofac:12345'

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
    system_to_ms,
    restates_assertion_id,
    restatement_reason,
    snapshot_hash,
    case when system_to_ms = 253402214400000 then true else false end as is_current_belief,
    case when valid_to_ms  = 253402214400000 then true else false end as is_in_force
from sanctions_assertions
where subject_key = $1
order by system_from_ms, valid_from_ms, programme;
