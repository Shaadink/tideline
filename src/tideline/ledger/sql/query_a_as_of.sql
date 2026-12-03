-- Query (a): what did we know at system time S about valid time T?
--
-- The question a bank's audit asks after a payment it should not have made. Both axes are
-- filtered independently: system time picks the belief we held at S, valid time picks the
-- designations that belief says were in force at T.
--
-- Parameters, in order:
--   $1  system_ts_ms  - the moment we are asking about our own knowledge
--   $2  valid_ts_ms   - the moment in the world we are asking about

select
    assertion_id,
    list_id,
    subject_key,
    subject_type,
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
    source,
    source_fidelity,
    licence
from sanctions_assertions
where system_from_ms <= $1
  and system_to_ms    >  $1
  and valid_from_ms   <= $2
  and valid_to_ms     >  $2
order by list_id, subject_key, programme;
