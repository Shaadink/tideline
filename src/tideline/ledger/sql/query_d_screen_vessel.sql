-- Query (d): was this hull designated when the event happened, as we knew it then?
--
-- The screening question, and the only one that answers "would we have flagged this at the time".
-- It is asked twice with different system times: once as of the event, once as of now. When the
-- two answers differ, the difference is the finding - we know something today that we did not
-- know when the payment cleared.
--
-- The join is on identifiers only. A name is never a join key here: fuzzy name matching belongs
-- to the screening layer (feature M5), where a match carries a score and a human decides.
--
-- Parameters, in order:
--   $1  imo          - the hull's IMO number, or NULL
--   $2  mmsi         - the hull's MMSI, or NULL
--   $3  valid_ts_ms  - when the event happened
--   $4  system_ts_ms - whose knowledge to use

select
    assertion_id,
    list_id,
    subject_key,
    subject_name,
    programme,
    measure,
    imo,
    mmsi,
    flag,
    valid_from_ms,
    valid_to_ms,
    system_from_ms,
    system_to_ms,
    snapshot_hash,
    case when imo is not null and imo = $1 then 'IMO' else 'MMSI' end as matched_on
from sanctions_assertions
where system_from_ms <= $4
  and system_to_ms    >  $4
  and valid_from_ms   <= $3
  and valid_to_ms     >  $3
  and (
        ($1 is not null and imo  = $1)
     or ($2 is not null and mmsi = $2)
  )
order by list_id, subject_key, programme;
