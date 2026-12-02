-- Pillar 3, part three: are the dark windows Gold asserts exactly the ones the data supports?
--
-- Only live findings count. A window that was published and then withdrawn is not a claim any
-- more - it is an audit record of a claim that was corrected, which is precisely what
-- architecture rule 2 asks for - so a retracted window must *not* appear here, and a window the
-- data no longer supports must *not* still be live.
--
-- A false positive and a missed detection are named separately because they are not equally bad
-- for a bank: one costs an analyst an hour, the other is the thing we exist to prevent.

with live as (
    select subject_key, window_start_ms, window_end_ms, gap_ms, confirmed
    from observed_findings
    where not retracted and code = 'DARK_GAP'
)
select
    coalesce(e.vessel_key, o.subject_key)   as vessel_key,
    coalesce(e.window_start_ms, o.window_start_ms) as window_start_ms,
    e.window_end_ms                         as expected_end_ms,
    o.window_end_ms                         as observed_end_ms,
    e.gap_ms                                as expected_gap_ms,
    o.gap_ms                                as observed_gap_ms,
    case
        when e.vessel_key is null  then 'false_positive_window_published'
        when o.subject_key is null then 'expected_window_never_published'
        else 'window_end_differs'
    end as reason
from expected_silence e
full outer join live o
  on o.subject_key = e.vessel_key
 and o.window_start_ms = e.window_start_ms
where e.vessel_key is null
   or o.subject_key is null
   or coalesce(e.window_end_ms, -1) <> coalesce(o.window_end_ms, -1)
order by vessel_key, window_start_ms;
