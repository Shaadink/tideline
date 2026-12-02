-- The dark windows the platform should be asserting, recomputed in one pass over the ledger.
--
-- The oracle is order-blind on purpose. It sorts the admitted facts by event time and looks for
-- holes, which is what a human analyst with the finished dataset would do. The streaming pipeline
-- cannot work that way - it has to decide before it knows what is still coming - so this query is
-- a genuine second opinion rather than a restatement of the first.
--
-- Two subtleties that are easy to get wrong, and were:
--
--   * a fact the pipeline never received cannot create a gap for it, so the hole is measured
--     between *admitted* facts, not between everything the world contained. A withheld message is
--     exactly how a coverage hole looks, and the finding is correct;
--   * a hull is on MMSI probation until it has reported twice at least thirty seconds apart, so no
--     window can start before its second admitted position. The generator protects each hull's
--     warm-up from faults precisely so this stays a simple rule.
--
-- A window's identity is its start - the last position before the silence. Its end is the next
-- admitted position, or NULL while the hull has not come back.

create or replace table expected_silence as
with admitted as (
    select distinct
        f.vessel_key,
        f.mmsi,
        f.event_ts_ms,
        greatest(v.dark_gap_threshold_ms, p.min_reportable_gap_ms) as threshold_ms
    from truth_facts f
    join truth_vessels v on v.vessel_key = f.vessel_key
    join expected_dispositions e on e.fact_id = f.fact_id
    cross join params p
    where e.expected_disposition in ('ACCEPTED', 'DEFERRED', 'ID_COLLISION')
      and f.lat is not null
      and f.lon is not null
),
ranked as (
    select
        a.*,
        row_number() over (partition by a.vessel_key order by a.event_ts_ms) as rn,
        lead(a.event_ts_ms) over (partition by a.vessel_key order by a.event_ts_ms) as next_ts_ms
    from admitted a
),
trusted as (
    select vessel_key, min(event_ts_ms) as trusted_from_ms
    from ranked
    where rn >= 2
    group by vessel_key
),
final_watermark as (
    select max(a.event_ts_ms) - p.lateness_ms as watermark_ms
    from admitted a
    cross join params p
    group by p.lateness_ms
),
interior as (
    select
        r.vessel_key,
        r.mmsi,
        r.event_ts_ms                   as window_start_ms,
        r.next_ts_ms                    as window_end_ms,
        r.next_ts_ms - r.event_ts_ms    as gap_ms,
        r.threshold_ms,
        true                            as closed
    from ranked r
    join trusted t on t.vessel_key = r.vessel_key
    where r.next_ts_ms is not null
      and r.event_ts_ms >= t.trusted_from_ms
      and r.next_ts_ms - r.event_ts_ms >= r.threshold_ms
),
tail_windows as (
    select
        r.vessel_key,
        r.mmsi,
        r.event_ts_ms                   as window_start_ms,
        cast(null as bigint)            as window_end_ms,
        w.watermark_ms - r.event_ts_ms  as gap_ms,
        r.threshold_ms,
        false                           as closed
    from ranked r
    join trusted t on t.vessel_key = r.vessel_key
    cross join final_watermark w
    where r.next_ts_ms is null
      and r.event_ts_ms >= t.trusted_from_ms
      and w.watermark_ms - r.event_ts_ms >= r.threshold_ms
)
select * from interior
union all
select * from tail_windows;
