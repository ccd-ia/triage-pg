-- Allegheny County food facility inspections: CLEAN layer.
-- raw (all text) -> clean (typed, snake_case). Nulls are preserved: imputation is a modeling
-- decision (ADR-0009). Nothing is filtered here; every raw row has a clean row.
--
-- The inspections and violations dumps repeat the facility's name, address, category,
-- start date and status on every row. Those columns are a join with the 2025 facility
-- snapshot, not the value at the time of the visit: over the 124,674 inspections they match
-- raw.facilities with 0 differences. The clean layer keeps them once, in clean.facilities.

create schema if not exists clean;

-- ----------------------------------------------------------------- clean.facilities
-- The register as it stood in 2025. Columns prefixed `snapshot_` hold the state of the
-- facility on the snapshot date. They are kept for exploration and never reach the ontology.
drop table if exists clean.facilities cascade;
create table clean.facilities as
select
    id::bigint                as facility_id,
    facility_name,
    description               as category,          -- "Restaurant with Liquor", ...
    category_cd::integer      as category_code,
    municipal                 as municipality,
    zip                       as zip_code,
    city,
    address,
    bus_st_date::date         as business_start_date,
    bus_cl_date::date         as business_close_date,
    seat_count::integer       as seat_count,
    sq_feet::numeric          as square_feet,
    x::double precision       as longitude,
    y::double precision       as latitude,
    status::integer           as snapshot_status,   -- 1 = active, 7 = out of business, ...
    placard_st::integer       as snapshot_placard
from raw.facilities;

alter table clean.facilities add primary key (facility_id);

-- ----------------------------------------------------------------- clean.inspections
-- One row per visit. `placard` is the placard this visit ended with (it changes from visit
-- to visit for 1,193 facilities), not the facility's current placard.
drop table if exists clean.inspections cascade;
create table clean.inspections as
select
    encounter::bigint         as encounter,
    id::bigint                as facility_id,
    inspect_dt::date          as inspection_date,
    start_time::time          as start_time,
    end_time::time            as end_time,
    ispt_purpose::integer     as purpose_code,
    purpose,                  -- 37 values; a visit with several purposes lists them
    placard_st::integer       as placard_code,
    placard_desc              as placard,
    reispt_cd::integer        as reinspection_code,
    reispt_dt::date           as reinspection_date
from raw.inspections;

alter table clean.inspections add primary key (encounter);
create index clean_inspections_facility_ix on clean.inspections (facility_id);
create index clean_inspections_date_ix on clean.inspections (inspection_date);

-- ----------------------------------------------------------------- clean.violations
-- One row per violated standard in a visit. The three severity flags are not exclusive
-- (one standard can carry a low and a high finding) and are null on 24% of the rows.
drop table if exists clean.violations cascade;
create table clean.violations as
select
    _id::bigint               as violation_id,
    encounter::bigint         as encounter,
    description_new           as standard,          -- 33 values ("Cold Holding Temperatures", ...)
    rating,
    (low = 'T')               as low,
    (medium = 'T')            as medium,
    (high = 'T')              as high
from raw.violations;

alter table clean.violations add primary key (violation_id);
create index clean_violations_encounter_ix on clean.violations (encounter);
