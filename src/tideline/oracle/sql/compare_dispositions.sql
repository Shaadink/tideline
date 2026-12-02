-- Pillar 3, part one: does the pipeline agree with the oracle about every single delivery?
--
-- A full outer join, so the three ways to disagree are all caught: a delivery the oracle expected
-- and the pipeline never dispositioned, one the pipeline dispositioned that the ledger has no
-- record of, and one where both acted but on different verdicts. Counting by disposition would
-- hide two offsetting errors; this does not.

select
    coalesce(e.delivery_id, o.delivery_id)  as delivery_id,
    e.delivery_seq,
    e.expected_disposition,
    o.disposition                           as observed_disposition,
    e.delay_ms,
    case
        when e.delivery_id is null then 'observed_without_expectation'
        when o.delivery_id is null then 'expected_without_observation'
        else 'disposition_differs'
    end as reason
from expected_dispositions e
full outer join observed_dispositions o on o.delivery_id = e.delivery_id
where e.delivery_id is null
   or o.delivery_id is null
   or e.expected_disposition <> o.disposition
order by delivery_id;
