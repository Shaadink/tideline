-- What the pipeline actually did.
--
-- Loaded separately from the truth tables and never referenced by an expectation query: the
-- oracle computes what *should* have happened from the ledger alone, and only then joins these in
-- to find disagreements. `BatchOracle` enforces that split by refusing to run an expectation file
-- that mentions these tables.

create or replace table observed_dispositions (
    delivery_id         varchar not null,
    disposition         varchar not null,
    lane                varchar,
    event_id            varchar,
    payload_hash        varchar,
    event_ts_ms         bigint,
    received_ts_ms      bigint,
    source              varchar
);

create or replace table observed_bronze (
    event_id            varchar not null,
    mmsi                bigint,
    event_ts_ms         bigint,
    lane                varchar,
    arrival             varchar
);

create or replace table observed_findings (
    effect_id           varchar not null,
    code                varchar not null,
    subject_key         varchar not null,
    mmsi                bigint,
    window_start_ms     bigint  not null,
    window_end_ms       bigint,
    gap_ms              bigint,
    threshold_ms        bigint,
    confirmed           boolean,
    retracted           boolean not null
);
