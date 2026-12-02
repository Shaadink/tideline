-- Conditions a scenario must satisfy before the oracle will judge it.
--
-- The oracle models the pipeline's rules, not its implementation, and three of those rules have a
-- range of validity. Rather than quietly producing a wrong expectation outside it, the oracle
-- states the limits and refuses scenarios that exceed them. Every row this query returns is a
-- scenario defect, not a pipeline defect.
--
--   * dedup window: expectations rank repeats purely by arrival order, which is exact only while a
--     repeat arrives before its original could have fallen out of the 45-minute ring;
--   * rate cap: Silver suppresses positions past forty per hull per event-minute, and a suppressed
--     position moves no state, so a scenario that trips the cap cannot be judged by a query that
--     ignores it;
--   * reportable gap: a threshold below the minimum reportable gap would never produce a finding
--     at all, so the silence expectation would be vacuous;
--   * warm-up: a hull needs at least two admitted positions before anything about it can be
--     detected.

with ordered as (
    select
        d.delivery_seq,
        d.delivered_event_id,
        d.delivered_event_ts_ms,
        max(d.delivered_event_ts_ms) over (
            order by d.delivery_seq rows between unbounded preceding and current row
        ) as high_ms
    from truth_deliveries d
    where d.delivered_event_id is not null and d.delivered_event_id <> ''
),
firsts as (
    select
        delivered_event_id,
        min(delivery_seq) as first_seq,
        min(delivered_event_ts_ms) as first_ts_ms
    from ordered
    group by delivered_event_id
),
stale_repeats as (
    select o.delivery_seq, o.delivered_event_id, o.high_ms - f.first_ts_ms as age_ms
    from ordered o
    join firsts f
      on f.delivered_event_id = o.delivered_event_id
     and o.delivery_seq > f.first_seq
    cross join params p
    where o.high_ms - f.first_ts_ms > p.dedup_window_ms
),
minute_load as (
    -- Only admitted deliveries reach Silver, so only they count against the cap. Counting every
    -- delivery would refuse a duplicate-storm scenario that the pipeline handles perfectly well:
    -- repeats are settled at the ingest boundary and never reach the rate limiter.
    select
        d.delivered_mmsi as mmsi,
        d.delivered_event_ts_ms // 60000 as minute_bucket,
        count(*) as deliveries
    from truth_deliveries d
    join expected_dispositions e on e.delivery_id = d.delivery_id
    where d.delivered_mmsi is not null
      and d.delivered_event_ts_ms is not null
      and e.expected_disposition in ('ACCEPTED', 'DEFERRED', 'ID_COLLISION')
    group by 1, 2
),
admitted_counts as (
    select f.vessel_key, count(distinct f.fact_id) as admitted_facts
    from truth_facts f
    join expected_dispositions e on e.fact_id = f.fact_id
    where e.expected_disposition in ('ACCEPTED', 'DEFERRED', 'ID_COLLISION')
    group by f.vessel_key
)
select 'duplicate_outside_dedup_window' as check_name,
       'delivery ' || cast(delivery_seq as varchar) || ' repeats an identity that could already '
           || 'have been evicted (' || cast(age_ms as varchar) || ' ms old)' as detail
from stale_repeats
union all
select 'rate_cap_exceeded',
       'mmsi ' || cast(mmsi as varchar) || ' has ' || cast(deliveries as varchar)
           || ' deliveries in one event-minute'
from minute_load, params p
where deliveries > p.rate_cap_per_minute
union all
select 'threshold_below_reportable_gap',
       'hull ' || v.vessel_key || ' declares a ' || cast(v.dark_gap_threshold_ms as varchar)
           || ' ms threshold, under the minimum reportable gap'
from truth_vessels v, params p
where v.dark_gap_threshold_ms < p.min_reportable_gap_ms
union all
select 'too_few_admitted_warmup_facts',
       'hull ' || v.vessel_key || ' has ' || cast(coalesce(a.admitted_facts, 0) as varchar)
           || ' admitted facts, fewer than its declared warm-up of '
           || cast(v.warmup_facts as varchar)
from truth_vessels v
left join admitted_counts a on a.vessel_key = v.vessel_key
where coalesce(a.admitted_facts, 0) < v.warmup_facts;
