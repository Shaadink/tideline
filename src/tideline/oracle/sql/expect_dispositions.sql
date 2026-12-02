-- Expected disposition for every delivery, derived from the truth ledger alone.
--
-- This is the oracle's independent re-derivation of architecture rules 3 and 4. It reads the
-- delivered bytes - the payload fields as they actually arrived - and applies the published rules
-- in the published order:
--
--   1. a feed with no licence registration is POLICY_REJECTED, whatever its payload says, because
--      a row with no provenance cannot be exported safely (rule 10);
--   2. a payload outside the contract's ranges is QUARANTINED;
--   3. otherwise, the first delivery of an identity is admitted, to the HOT lane when its delay is
--      within `L - 2*trigger` and to the DEFERRED lane when it is not;
--   4. a later delivery of an identity already admitted is a DUPLICATE when its payload hashes the
--      same and an ID_COLLISION when it does not (rule 4).
--
-- Rule 3 is ranked purely by arrival order. That is exact only while every repeat arrives before
-- its original could have been evicted from the dedup ring, which `check_preconditions.sql`
-- verifies on the ledger: if a scenario breaks that assumption the oracle refuses to judge it
-- rather than quietly guessing.
--
-- The field ranges come from `params`, which the generator fills from the AIS contract
-- (contracts/ais_position.v1.yaml) - so the bound lives in one place and a contract change cannot
-- leave the oracle judging by an older one.
--
-- Speed, course, heading, rate of turn and draught are deliberately *not* validity criteria. AIS
-- encodes "not available" in those fields as an out-of-band value - 1023 tenths of a knot, 3600
-- tenths of a degree, 511, -128, 0 - and the envelope normalises anything at or beyond the
-- sentinel to null rather than rejecting the row. A vessel reporting 500 knots is reporting that
-- it has no speed fix, not sending an invalid message. The oracle modelling those as range
-- violations was its first real disagreement with the pipeline, and the pipeline was right.

create or replace table expected_dispositions as
with scoped as (
    select
        d.delivery_seq,
        d.delivery_id,
        d.fact_id,
        d.delivered_event_id,
        d.delivered_payload_hash,
        d.received_ts_ms - d.delivered_event_ts_ms as delay_ms,
        exists (
            select 1 from truth_sources s where s.source = d.source and s.registered
        ) as source_registered,
        (
            d.payload_structural
            and d.delivered_mmsi is not null
            and d.delivered_mmsi between p.mmsi_min and p.mmsi_max
            and d.delivered_event_ts_ms is not null
            and d.delivered_event_ts_ms between p.event_ts_min_ms and p.event_ts_max_ms
            and (d.delivered_lat is null) = (d.delivered_lon is null)
            and (d.delivered_lat is null or abs(d.delivered_lat) <= p.lat_abs_max_deg)
            and (d.delivered_lon is null or abs(d.delivered_lon) <= p.lon_abs_max_deg)
            and (d.delivered_imo is null or d.delivered_imo between p.imo_min and p.imo_max)
            and (d.delivered_nav_status is null
                 or d.delivered_nav_status between 0 and p.nav_status_max)
            and (d.delivered_message_type is null
                 or d.delivered_message_type between p.message_type_min and p.message_type_max)
        ) as payload_valid
    from truth_deliveries d
    cross join params p
),
eligible as (
    select * from scoped where source_registered and payload_valid
),
ranked as (
    select
        e.*,
        row_number() over (
            partition by e.delivered_event_id order by e.delivery_seq
        ) as rank_in_identity,
        first_value(e.delivered_payload_hash) over (
            partition by e.delivered_event_id order by e.delivery_seq
        ) as first_payload_hash
    from eligible e
)
select
    r.delivery_seq,
    r.delivery_id,
    r.fact_id,
    r.delivered_event_id,
    r.delay_ms,
    case
        when r.rank_in_identity > 1 and r.delivered_payload_hash = r.first_payload_hash
            then 'DUPLICATE'
        when r.rank_in_identity > 1
            then 'ID_COLLISION'
        when r.delay_ms <= p.hot_threshold_ms
            then 'ACCEPTED'
        else 'DEFERRED'
    end as expected_disposition
from ranked r
cross join params p
union all
select
    s.delivery_seq,
    s.delivery_id,
    s.fact_id,
    s.delivered_event_id,
    s.delay_ms,
    case when not s.source_registered then 'POLICY_REJECTED' else 'QUARANTINED' end
        as expected_disposition
from scoped s
where not (s.source_registered and s.payload_valid);
