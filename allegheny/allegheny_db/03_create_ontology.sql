-- Allegheny County food facility inspections: ONTOLOGY layer (entities + events).
--
-- entity = a food FACILITY that was inspected at least once in the archive.
-- event  = an INSPECTION visit, with its violations summarized by severity.
--
-- The cardinal rule is point-in-time correctness. The facility table is a snapshot taken in
-- 2025, so the entity table keeps only what does not describe the facility's later state:
--   * dropped: snapshot_status, snapshot_placard (state on the snapshot date);
--   * dropped: business_start_date. The register rewrites it: 1,522 facilities have an
--     inspection before their own start date, so "age of the business" would use a value
--     written after the visit it describes;
--   * dropped: seat_count, square_feet (snapshot values, null for half of the facilities);
--   * business_close_date is used once, as the end of activity_period. It bounds the cohort
--     and is not a column of this table.
-- category, municipality and zip_code are also snapshot values. They are kept because they
-- say what the facility is and where, and the cohort needs them to be read; the README
-- states this as an accepted approximation.

create schema if not exists ontology;

-- ----------------------------------------------------------------- ontology.entities
drop table if exists ontology.entities cascade;
create table ontology.entities as
with visits as (
    -- first and last visit of each facility inside the archive
    select
        facility_id,
        min(inspection_date) as first_inspection,
        max(inspection_date) as last_inspection
    from clean.inspections
    group by facility_id
),

activity as (
    select
        f.facility_id,
        f.facility_name,
        f.category,
        f.municipality,
        f.zip_code,
        f.longitude,
        f.latitude,
        -- The facility enters the data on its first inspection: that is when this archive
        -- first knows it exists (DirtyDuck uses the same rule).
        v.first_inspection as start_time,
        -- The close date ends the activity period. 207 facilities have a visit after their
        -- close date; for them the period ends the day after the last visit, so that every
        -- event falls inside its entity's period and the range is never empty.
        case
            when f.business_close_date is not null
                then greatest(f.business_close_date, v.last_inspection + 1)
        end as end_time
    from clean.facilities as f
    inner join visits as v
        on f.facility_id = v.facility_id
)

select
    row_number() over (order by start_time, facility_id) as entity_id,
    facility_id,
    facility_name,
    category,
    municipality,
    zip_code,
    longitude,
    latitude,
    start_time,
    end_time,
    daterange(start_time, end_time) as activity_period
from activity;

alter table ontology.entities add primary key (entity_id);
create unique index entities_facility_uix on ontology.entities (facility_id);
create index entities_category_ix on ontology.entities (category);
-- backs the cohort query (activity_period @> as_of_date)
create index entities_activity_gix on ontology.entities using gist (activity_period);

-- ----------------------------------------------------------------- ontology.events
-- One row per visit. `date` is the inspection date: the day the result became known.
--
-- purpose_group reduces the 37 purposes to 6, by precedence:
--   complaint     the visit answers a complaint or a foodborne-illness report, alone or
--                 combined with another purpose ("Initial, Complaint");
--   reinspection  the visit follows up an earlier one;
--   routine       an "Initial" inspection the department scheduled. THE LABEL VISIT;
--   covid         "COVID-19 Assessment" and "COVID-19": a check of pandemic rules, which
--                 records no food-safety violation;
--   new_facility  the pre-opening visit;
--   other         service request, consultation, remodel, administrative action, ...
--
-- Severity was not recorded before July 2014: from January to June 2014 fewer than 3% of
-- "Initial" inspections carry a high-severity violation, against 26% to 38% in each of
-- the next 12 months, and the violations per visit go from 1.3 to 3.9. The four counts are therefore NULL
-- (unknown) before 2014-07-01, not zero.
drop table if exists ontology.events cascade;
create table ontology.events as
with severity as (
    -- violations of each visit, counted by severity; a null flag counts as "not flagged"
    select
        encounter,
        count(*)                                  as n_violations,
        count(*) filter (where high)              as n_high,
        count(*) filter (where medium)            as n_medium,
        count(*) filter (where low)               as n_low,
        jsonb_agg(
            jsonb_build_object(
                'standard', standard,
                'rating', rating,
                'low', low,
                'medium', medium,
                'high', high
            )
            order by violation_id
        )                                         as violations
    from clean.violations
    group by encounter
),

visits as (
    select
        i.encounter,
        i.facility_id,
        i.inspection_date,
        i.purpose,
        case
            when i.purpose ~ 'Complaint|Foodborne Illness' then 'complaint'
            when i.purpose ~* 'reinspection' then 'reinspection'
            when i.purpose ~ 'Initial' then 'routine'
            when i.purpose in ('COVID-19 Assessment', 'COVID-19') then 'covid'
            when i.purpose = 'New Facility' then 'new_facility'
            else 'other'
        end                                       as purpose_group,
        i.placard,
        (i.inspection_date >= date '2014-07-01')  as severity_recorded
    from clean.inspections as i
)

select
    v.encounter                                   as event_id,
    e.entity_id,
    v.inspection_date                             as date,
    v.purpose,
    v.purpose_group,
    -- 0/1 flags, so that a SUM over a window counts the visits of each kind
    (v.purpose_group = 'routine')::integer        as is_routine,
    (v.purpose_group = 'reinspection')::integer   as is_reinspection,
    (v.purpose_group = 'complaint')::integer      as is_complaint,
    v.placard,
    -- a visit without violation rows has zero violations, once severity is recorded
    case when v.severity_recorded then coalesce(s.n_violations, 0) end as n_violations,
    case when v.severity_recorded then coalesce(s.n_high, 0) end       as n_high,
    case when v.severity_recorded then coalesce(s.n_medium, 0) end     as n_medium,
    case when v.severity_recorded then coalesce(s.n_low, 0) end        as n_low,
    coalesce(s.violations, '[]'::jsonb)           as violations
from visits as v
inner join ontology.entities as e
    on v.facility_id = e.facility_id
left join severity as s
    on v.encounter = s.encounter;

alter table ontology.events add primary key (event_id);
create index events_entity_date_ix on ontology.events (entity_id, date);
create index events_date_ix on ontology.events (date);
create index events_purpose_group_ix on ontology.events (purpose_group);
