-- The facts that should have reached Bronze, and how many rows each identity should hold.
--
-- Multiplicity matters. An ID collision is admitted (`produces_fact` covers it) because both
-- payloads are evidence and resolving the clash by discarding one would destroy it - so an
-- identity involved in a collision is expected to hold more than one Bronze row. Comparing sets
-- alone would hide exactly that.

create or replace table expected_admitted as
select
    e.delivered_event_id            as event_id,
    count(*)                        as rows_expected,
    min(f.mmsi)                     as mmsi,
    min(f.event_ts_ms)              as event_ts_ms,
    count(distinct e.fact_id)       as facts
from expected_dispositions e
join truth_facts f on f.fact_id = e.fact_id
where e.expected_disposition in ('ACCEPTED', 'DEFERRED', 'ID_COLLISION')
group by e.delivered_event_id;
