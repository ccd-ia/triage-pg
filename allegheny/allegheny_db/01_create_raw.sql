-- Allegheny County food facility inspections: RAW layer.
-- Every column is text, so nothing fails at ingestion; types are fixed in the clean layer.
-- The three files are the WPRDC datastore dumps, byte for byte (download.sh records how they
-- were fetched; data/SHA256SUMS holds their checksums). The column lists match the CSV headers.
-- The dumps end the header line with CRLF and every data line with LF. COPY rejects that
-- mix, so the loader skips the header with tail and leaves the files untouched.

create schema if not exists raw;

-- One row per inspection visit ("encounter"), 2014-01-02 to 2025-07-31.
drop table if exists raw.inspections cascade;
create table raw.inspections (
    _id           text,   -- WPRDC datastore row number
    encounter     text,   -- inspection id (YYYYMMDD + sequence)
    id            text,   -- facility id
    placard_st    text,   -- placard the visit ended with (1 = permitted, ...)
    placard_desc  text,
    facility_name text,
    bus_st_date   text,
    category_cd   text,
    description   text,   -- facility category ("Restaurant with Liquor", ...)
    num           text,
    street        text,
    city          text,
    state         text,
    zip           text,
    inspect_dt    text,   -- inspection date
    start_time    text,
    end_time      text,
    municipal     text,
    ispt_purpose  text,   -- purpose code; a visit with several purposes concatenates them
    abrv          text,
    purpose       text,   -- purpose in words ("Initial", "Reinspection", "Complaint | ...")
    reispt_cd     text,
    reispt_dt     text,   -- reinspection date the inspector scheduled
    status        text
);

copy raw.inspections
from program 'xzcat /data/inspections.csv.xz | tail -n +2' with (format csv);

-- One row per violation found in an inspection, with its severity flags.
drop table if exists raw.violations cascade;
create table raw.violations (
    _id             text,
    encounter       text,
    id              text,
    placard_st      text,
    facility_name   text,
    bus_st_date     text,
    description     text,   -- facility category
    description_new text,   -- the violated standard ("Handwashing Facilities", ...)
    num             text,
    street          text,
    city            text,
    state           text,
    zip             text,
    inspect_dt      text,
    start_time      text,
    end_time        text,
    municipal       text,
    rating          text,
    low             text,   -- 'T' / 'F'
    medium          text,   -- 'T' / 'F'
    high            text,   -- 'T' / 'F'
    url             text
);

copy raw.violations
from program 'xzcat /data/violations.csv.xz | tail -n +2' with (format csv);

-- One row per facility: a snapshot of the register taken in 2025. Columns that hold the
-- state of the facility at snapshot time are kept here and dropped in the ontology.
drop table if exists raw.facilities cascade;
create table raw.facilities (
    _id           text,
    id            text,   -- facility id
    facility_name text,
    num           text,
    street        text,
    city          text,
    state         text,
    zip           text,
    municipal     text,
    category_cd   text,
    description   text,
    p_code        text,
    fdo           text,
    bus_st_date   text,   -- business start date
    bus_cl_date   text,   -- business close date (known only after the facility closes)
    seat_count    text,
    noroom        text,
    sq_feet       text,
    status        text,   -- status at snapshot time
    placard_st    text,   -- placard at snapshot time
    x             text,   -- longitude
    y             text,   -- latitude
    address       text
);

copy raw.facilities
from program 'xzcat /data/facilities.csv.xz | tail -n +2' with (format csv);
