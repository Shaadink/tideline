-- Pillar 3, part two: does Bronze hold exactly the rows the ledger says it should?
--
-- Compared by identity *and* row count, because the two failure modes are different: a missing
-- identity is a lost fact, and a doubled one is a duplicated fact - the thing architecture rule 5
-- exists to prevent.

with observed as (
    select event_id, count(*) as rows_observed
    from observed_bronze
    group by event_id
)
select
    coalesce(e.event_id, o.event_id)    as event_id,
    coalesce(e.rows_expected, 0)        as rows_expected,
    coalesce(o.rows_observed, 0)        as rows_observed,
    case
        when e.event_id is null then 'bronze_row_with_no_expectation'
        when o.event_id is null then 'expected_fact_missing_from_bronze'
        when o.rows_observed > e.rows_expected then 'bronze_holds_too_many_rows'
        else 'bronze_holds_too_few_rows'
    end as reason
from expected_admitted e
full outer join observed o on o.event_id = e.event_id
where coalesce(e.rows_expected, 0) <> coalesce(o.rows_observed, 0)
order by event_id;
