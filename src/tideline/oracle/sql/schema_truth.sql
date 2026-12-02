-- The truth ledger, as the oracle sees it.
--
-- These six tables plus the `params` view are the *only* input the oracle is allowed
-- (architecture rule 6). Nothing the pipeline produced is loaded here; the observed tables live in
-- schema_observed.sql and are joined in only at the comparison step.
--
-- Columns are declared explicitly rather than inferred, so a ledger row with a NULL in a column
-- that happens to be NULL in every row of one scenario still lands with the right type.

create or replace table truth_params (
    key                 varchar not null,
    value_int           bigint
);

create or replace table truth_sources (
    source              varchar not null,
    registered          boolean not null,
    fidelity            varchar,
    licence             varchar
);

create or replace table truth_vessels (
    vessel_key              varchar not null,
    mmsi                    bigint  not null,
    tenant                  varchar,
    dark_gap_threshold_ms   bigint  not null,
    warmup_facts            integer not null,
    name                    varchar,
    imo                     bigint,
    ship_type               integer
);

create or replace table truth_facts (
    fact_id             varchar not null,
    scenario            varchar not null,
    vessel_key          varchar not null,
    mmsi                bigint  not null,
    tenant              varchar,
    sequence            integer not null,
    event_ts_ms         bigint  not null,
    behaviour           varchar not null,
    event_id            varchar,
    payload_hash        varchar,
    payload_json        varchar,
    lat                 double,
    lon                 double,
    sog                 double,
    cog                 double,
    nav_status          integer,
    draught             double
);

create or replace table truth_deliveries (
    delivery_seq            integer not null,
    fact_id                 varchar not null,
    delivery_id             varchar not null,
    source                  varchar not null,
    receiver                varchar,
    sequence                integer,
    received_ts_ms          bigint  not null,
    copy_index              integer not null,
    mutated                 boolean not null,
    payload_structural      boolean not null,
    faults                  varchar,
    delivered_event_id      varchar,
    delivered_payload_hash  varchar,
    delivered_mmsi          bigint,
    delivered_imo           bigint,
    delivered_nav_status    integer,
    delivered_message_type  integer,
    delivered_event_ts_ms   bigint,
    delivered_lat           double,
    delivered_lon           double,
    delivered_sog           double,
    delivered_cog           double,
    payload_json            varchar
);

create or replace table truth_behaviours (
    behaviour_id        varchar not null,
    scenario            varchar not null,
    vessel_key          varchar not null,
    mmsi                bigint  not null,
    kind                varchar not null,
    from_ts_ms          bigint  not null,
    to_ts_ms            bigint  not null,
    span_ms             bigint  not null,
    expect_finding      boolean not null,
    detail_json         varchar
);

-- The rule constants in force for the run, pivoted into one row so every expectation query can
-- cross join them instead of restating a threshold. Taken from the ledger, never from the code
-- that is under test: a scenario generated under a different allowed lateness must be judged
-- under that lateness.
create or replace view params as
select
    max(case when key = 'lateness_ms'                 then value_int end) as lateness_ms,
    max(case when key = 'hot_threshold_ms'            then value_int end) as hot_threshold_ms,
    max(case when key = 'dedup_window_ms'             then value_int end) as dedup_window_ms,
    max(case when key = 'dedup_capacity'              then value_int end) as dedup_capacity,
    max(case when key = 'rate_cap_per_minute'         then value_int end) as rate_cap_per_minute,
    max(case when key = 'probation_min_separation_ms' then value_int end) as probation_min_separation_ms,
    max(case when key = 'min_reportable_gap_ms'       then value_int end) as min_reportable_gap_ms,
    max(case when key = 'open_sea_gap_ms'             then value_int end) as open_sea_gap_ms,
    max(case when key = 'start_ts_ms'                 then value_int end) as start_ts_ms,
    max(case when key = 'delivery_delay_ms'           then value_int end) as delivery_delay_ms,
    max(case when key = 'batch_size'                  then value_int end) as batch_size,
    max(case when key = 'event_ts_min_ms'             then value_int end) as event_ts_min_ms,
    max(case when key = 'event_ts_max_ms'             then value_int end) as event_ts_max_ms,
    max(case when key = 'mmsi_min'                    then value_int end) as mmsi_min,
    max(case when key = 'mmsi_max'                    then value_int end) as mmsi_max,
    max(case when key = 'lat_abs_max_deg'             then value_int end) as lat_abs_max_deg,
    max(case when key = 'lon_abs_max_deg'             then value_int end) as lon_abs_max_deg,
    max(case when key = 'imo_min'                     then value_int end) as imo_min,
    max(case when key = 'imo_max'                     then value_int end) as imo_max,
    max(case when key = 'nav_status_max'              then value_int end) as nav_status_max,
    max(case when key = 'message_type_min'            then value_int end) as message_type_min,
    max(case when key = 'message_type_max'            then value_int end) as message_type_max,
    max(case when key = 'seed'                        then value_int end) as seed
from truth_params;
