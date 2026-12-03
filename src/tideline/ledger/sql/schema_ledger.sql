-- The bitemporal sanctions ledger, as DuckDB holds it.
--
-- One table. Every row is an assertion: what a list said, about whom, under which programme,
-- true over [valid_from_ms, valid_to_ms), believed over [system_from_ms, system_to_ms). Both
-- intervals are half-open, both end at the sentinel 253402214400000 (9999-12-31) while open.
--
-- Columns are declared explicitly rather than inferred: a snapshot in which every row happens to
-- have a NULL imo must still land with a BIGINT column, or the screening join silently changes
-- type between one publication and the next.
--
-- Aliases and linked entities are stored as JSON text rather than as lists. The ledger is read by
-- DuckDB here, by Delta on Databricks and by Postgres in the product, and a JSON string is the
-- one representation all three read identically.

create or replace table sanctions_assertions (
    assertion_id            varchar not null,
    list_id                 varchar not null,
    snapshot_hash           varchar not null,
    snapshot_published_ms   bigint,
    subject_key             varchar not null,
    subject_type            varchar not null,
    subject_name            varchar not null,
    subject_aliases         varchar,
    imo                     bigint,
    mmsi                    bigint,
    call_sign               varchar,
    flag                    varchar,
    country                 varchar,
    date_of_birth           varchar,
    linked_entities         varchar,
    programme               varchar not null,
    measure                 varchar not null,
    legal_basis             varchar,
    remarks                 varchar,
    valid_from_ms           bigint not null,
    valid_to_ms             bigint not null,
    system_from_ms          bigint not null,
    system_to_ms            bigint not null,
    restates_assertion_id   varchar,
    restatement_reason      varchar,
    source                  varchar not null,
    source_fidelity         varchar not null,
    licence                 varchar not null
);
