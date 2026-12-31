# Allegheny County food inspections — DirtyDuck's question in Pittsburgh

> This README is the runbook and the record of the data decisions. For the narrated version, read [the Allegheny tutorial](https://ccd-ia.github.io/triage-pg/tutorials/allegheny/).

A fourth triage-pg tutorial dataset: **which food facilities will have a high-severity
violation in a routine inspection during the next 6 months?** It is the DirtyDuck problem in
another jurisdiction, with inspections from 2014-01-02 to 2025-07-31: 10 yearly temporal
splits, where DirtyDuck's data ends in 2017.

Source: [Allegheny County Restaurant/Food Facility Inspections and Locations](https://data.wprdc.org/dataset/allegheny-county-restaurant-food-facility-inspection-violations),
Western Pennsylvania Regional Data Center, CC0.

## Run it

```bash
just allegheny-up         # build + start the DB (host port $ALLEGHENY_PG_PORT, default 5442)

# point triage at it (baked tutorial credentials; the file is gitignored)
cat > allegheny-database.yaml <<'YAML'
host: 127.0.0.1
user: allegheny_user
pass: some_password
port: 5442   # match ALLEGHENY_PG_PORT if you overrode it
db: allegheny
YAML

# create the triage results schema inside the allegheny DB
uv run triage --dbfile allegheny-database.yaml db upgrade

# what the config will do, with the cohort and label sizes per as_of_date
uv run triage --dbfile allegheny-database.yaml analyze-config \
  example/allegheny/experiment.yaml --estimate

# cohort → labels → featurizer → matrices → train → predict → evaluate
uv run triage --dbfile allegheny-database.yaml run \
  example/allegheny/experiment.yaml --project-path /tmp/allegheny-run
```

`just allegheny-up` returns before PostgreSQL accepts connections: the first start loads
562,393 rows and takes about 5 seconds. The run reports *1 run, 80 models, 675,720
predictions, 480 evaluations* and takes about 2 minutes on a laptop.

```bash
just allegheny-shell      # psql into it
just allegheny-down       # stop
just allegheny-clean      # remove container + image + volume
```

## What's in the image

`just allegheny-up` builds three layers at first start:

1. **`raw.*`** (`01_create_raw.sql`): the three WPRDC tables, every column `text`.
2. **`clean.*`** (`02_create_clean.sql`): typed, nulls preserved, nothing filtered. The
   facility columns that the inspections and violations tables repeat on every row are kept
   once, in `clean.facilities`.
3. **`ontology.*`** (`03_create_ontology.sql`):
   - **`ontology.entities`**: the 16,652 facilities inspected at least once, with an
     `activity_period`. The other 15,593 facilities of the register have no inspection in
     the archive.
   - **`ontology.events`**: the 124,674 inspections, each with its `purpose_group`, its
     violations counted by severity (`n_violations`, `n_high`, `n_medium`, `n_low`) and the
     violations themselves as `jsonb`.

| Table | Rows |
|---|---|
| `raw.inspections` / `clean.inspections` / `ontology.events` | 124,674 |
| `raw.violations` / `clean.violations` | 405,474 |
| `raw.facilities` / `clean.facilities` | 32,245 |
| `ontology.entities` | 16,652 |

These are the counts of issue #126, measured on 2026-12-28; the download of 2026-12-30
gives the same numbers.

## The ML problem

- **Entity**: a food facility. **as_of_date**: 1 January and 1 July of each year.
- **Cohort**: facilities first inspected before the as_of_date and not closed by then
  (6,647 in January 2015, 8,756 in January 2025).
- **Label**: a routine inspection in the next 6 months finds at least one high-severity
  violation. `problem_type: classification`.
- **Framing**: `task_framing: resource_prioritization`, the framing of
  `example/dirtyduck/experiment.yaml`, so that the two can be compared. The label exists
  only for the facilities inspected in the window: 39% of the cohort in the January 2025
  split, 20% in January 2020.
- **Features**: 15 category one-hots, and counts, sums, means and maxima of the inspection
  history over 6 months, 1 year, 3 years and all time (103 columns).
- **Splits**: 10, retrained every year, tested on 1 January of 2016 to 2025.

| Test as_of_date | Cohort | Labeled | Base rate |
|---|---|---|---|
| 2016-01-01 | 8,179 | 4,383 | 0.349 |
| 2017-01-01 | 8,346 | 3,930 | 0.294 |
| 2018-01-01 | 8,449 | 3,942 | 0.292 |
| 2019-01-01 | 8,427 | 3,833 | 0.317 |
| 2020-01-01 | 8,375 | 1,667 | 0.256 |
| 2021-01-01 | 8,436 | 4,140 | 0.226 |
| 2022-01-01 | 8,468 | 1,897 | 0.201 |
| 2023-01-01 | 8,436 | 2,120 | 0.258 |
| 2024-01-01 | 8,593 | 2,292 | 0.305 |
| 2025-01-01 | 8,756 | 3,401 | 0.342 |

Results, averaged over the 10 test splits (`triage.leaderboard`):

| Model | AUC | precision@100 | precision@10% |
|---|---|---|---|
| ScaledLogisticRegression (C=1.0) | 0.758 | 0.695 | 0.658 |
| ScaledLogisticRegression (C=0.01) | 0.755 | 0.733 | 0.645 |
| RandomForestClassifier | 0.741 | 0.718 | 0.627 |
| `BaselineRankMultiFeature` (sort by high-severity violations of the last 3 years) | 0.697 | 0.752 | 0.622 |
| DecisionTreeClassifier (depth 5) | 0.730 | 0.684 | 0.616 |
| DecisionTreeClassifier (depth 3) | 0.721 | 0.670 | 0.610 |
| `SimpleThresholder` (a high-severity violation in the last year) | 0.625 | 0.523 | 0.489 |
| `DummyClassifier` (constant) | 0.500 | 0.304 | 0.292 |

Every model is far above the constant floor. The sort-by-one-column heuristic is the
harder baseline: on the first 100 facilities it has the best average precision (0.752
against 0.733 for the best model), and the logistic regression passes it only on the top
10% of the list (0.658 against 0.622) and on AUC.

The grid against pretrained tabular foundation models ships as
`example/allegheny/experiment-foundation.yaml` (needs `uv sync --extra foundation` and, in
practice, a GPU).

## Data decisions

Issue #126 left five points open. Each decision below has the query result behind it. The
queries run in `just allegheny-shell`.

### 1. The facility table is a 2025 snapshot

The inspections table repeats the facility's category, address, start date and status on
every row. Those values are the 2025 snapshot, not the value on the day of the visit:

```sql
select count(*) as inspections,
       count(*) filter (where i.description is distinct from f.description
                           or i.bus_st_date is distinct from f.bus_st_date
                           or i.status is distinct from f.status
                           or i.zip is distinct from f.zip
                           or i.municipal is distinct from f.municipal) as differ
from raw.inspections as i inner join raw.facilities as f using (id);
--  inspections | differ
--       124674 |      0
```

So every facility attribute in the three tables describes 2025. The ontology treats them
this way:

| Column | Where it stops | Why |
|---|---|---|
| `status`, `placard_st` (facilities) | `clean.facilities`, as `snapshot_status` and `snapshot_placard` | State on the snapshot date. 20,364 facilities are "out of business" (status 7) today; that is the future of every earlier as_of_date. |
| `bus_st_date` | `clean.facilities` | The register rewrites it: 1,522 facilities have an inspection before their own start date. "Age of the business" would use a value written after the visit. |
| `seat_count`, `sq_feet` | `clean.facilities` | Snapshot values, null for half of the facilities. |
| `bus_cl_date` | the end of `ontology.entities.activity_period` | It bounds the cohort and nothing else. 7,658 of the 16,652 entities have one. |
| `status` (inspections) | `raw.inspections` | It is the facility's snapshot status, joined onto every visit. |
| `category`, `municipality`, `zip_code` | `ontology.entities` | See below. |

`category`, `municipality` and `zip_code` are snapshot values too. They are kept because
they say what the facility is and where, and they do not record an outcome. This is an
approximation: a facility that changed category between 2015 and 2025 carries its 2025
category in 2015. The example config uses `category` only.

The activity period starts on the facility's first inspection in the archive, as in
DirtyDuck, and ends on `bus_cl_date`. For the 207 facilities with a visit after their close
date it ends the day after the last visit. 206 inspected facilities are "out of business"
with no close date; they stay in the cohort with no end.

The placard on `ontology.events` is the result of each visit (it changes from visit to
visit for 1,193 facilities). It is in the table and not in the example's features.

### 2. Which inspections make the label

The label counts **routine** inspections only: the purpose contains "Initial" and the
visit does not answer a complaint or a foodborne-illness report.

```sql
select purpose_group, count(*) as visits,
       round(100.0 * avg((n_high > 0)::int), 1) as pct_high
from ontology.events group by purpose_group order by visits desc;
--  purpose_group | visits | pct_high
--  routine       |  73773 |     30.1
--  reinspection  |  18739 |     21.6
--  complaint     |   8680 |     29.5
--  other         |   8595 |      8.8
--  covid         |   8492 |      0.1
--  new_facility  |   6395 |      4.7
```

| Group | In the label | Reason |
|---|---|---|
| routine | yes | The inspection the department schedules; the one a ranked list would reorder. |
| reinspection | no | It follows a failed visit, so its date and its result depend on the outcome being predicted. |
| complaint | no | A complaint chooses the facility, not the department. "Initial, Complaint" visits find a high-severity violation in 55.7% of cases, against 28.8% for plain "Initial". |
| covid | no | "COVID-19 Assessment" (7,302 visits) and "COVID-19" (1,190) check pandemic rules; the 7,302 assessments record no violation at all. |
| new_facility, other | no | Pre-opening visits, consultations, service requests, remodels. |

Every group stays in `ontology.events`, and all of them feed the features.

Against the issue's candidate (purpose starts with "Initial" or "Comprehensive": 74,587
visits, 22,214 with a high-severity violation, 29.8%), which the download reproduces
exactly:

- no purpose contains "Comprehensive" (0 rows); the 74,587 are the five purposes that start
  with "Initial";
- the rule here removes 2,866 of them ("Initial, Complaint", "Initial, Foodborne Illness")
  and adds 2,052 that contain "Initial" later in the text ("COVID-19, Initial Inspection",
  "Fish Fry, Initial Inspection", "Remodel, Initial"): 73,773 routine inspections.

**Severity was not recorded before July 2014.** The archive starts in January 2014, but
the share of "Initial" inspections with a high-severity violation is under 3% in each
month from January to June 2014 and between 26% and 38% in each of the next 12 months;
violations per visit go from 1.3 to 3.9. In `ontology.events` the four violation counts are therefore `NULL`
before 2014-07-01, and the temporal config starts features in July 2014 and labels in
January 2015. From July 2014 on, 21,026 of 69,813 routine inspections (30.1%) have a
high-severity violation.

### 3. 2020 and 2021

The temporal config spans them.

```sql
select extract(year from date)::int as year, count(*) as visits,
       count(*) filter (where purpose_group = 'routine') as routine,
       count(*) filter (where purpose_group = 'covid') as covid
from ontology.events group by 1 order by 1;
--  year | visits | routine | covid
--  2014 |  10729 |    7066 |     0
--  2015 |  12688 |    8355 |     0
--  2016 |  13115 |    8560 |     0
--  2017 |  11853 |    7776 |     0
--  2018 |  12095 |    7627 |     0
--  2019 |  11268 |    7419 |     0
--  2020 |  13031 |    3886 |  6324
--  2021 |  12882 |    6767 |  2166
--  2022 |   6118 |    3543 |     1
--  2023 |   6389 |    3784 |     1
--  2024 |   8265 |    5124 |     0
--  2025 |   6241 |    3866 |     0
```

The total volume of 2020 and 2021 is held up by COVID-19 visits, which are not label
visits. Routine inspections fall by half in 2020 (3,886 against 7,419) but do not stop,
and the low years are 2022 and 2023 as much as 2020: cutting out the pandemic would not
give a stable series, it would remove four of the ten splits. The cost is visible in the
table of splits above: fewer labeled facilities from 2020 to 2023, and a base rate that
falls from 0.32 to 0.20 and returns to 0.34.

### 4. The archive, not the current feed

The dataset has a current table ("Food Facility/Restaurant Inspections", 9,501 rows on
2026-12-30) for inspections after July 2025. Its columns are `inspection_id`,
`facility_name`, `facility_type`, `category`, `inspect_dt`, `inspection_purpose`, ...; it
has no facility `id`, so its visits cannot be attached to an entity. The tutorial uses the
three archive tables, which were last modified in August 2025.

### 5. The whole archive is baked

| Image | Size |
|---|---|
| `postgres:16` (base) | 665 MB |
| `allegheny/db` | 675 MB |
| Chicago 311 (`chicago311/db`) | 679 MB |
| DirtyDuck (`dirtyduck/db`, with PostGIS) | 1.02 GB |

The three CSV files are 157 MB; compressed with `xz` they are 8.2 MB, less than
DirtyDuck's 12 MB file and Chicago 311's 9 MB file. No subset is needed. The loaded
database is 322 MB.

## Rebuilding the data from the source

`allegheny_db/data/` holds the three WPRDC datastore dumps, byte for byte, compressed.
`data/SHA256SUMS` has the checksums of the uncompressed files:

```
450a8788070de14fda4071b4f72b55ff6c335ac0bc0f14923d311eae2d446ef0  facilities.csv
552e3c62d800c82b99fbd918540b049863d5fc165396f3a6b7ab6417153e2c89  inspections.csv
618b5edf90d93f15be0212e531712bb1fc927f34c1accd84fe32b212c505a85d  violations.csv
```

To download them again, check them and recompress them:

```bash
allegheny/allegheny_db/download.sh /tmp/allegheny-raw
```

The script fetches `https://data.wprdc.org/datastore/dump/<resource id>` for the three
resources (the ids are in the script), stops if a checksum differs, and writes the `.xz`
files. Two downloads, on 2026-12-30, gave identical files.

One detail of the dumps: the header line ends with CRLF and the data lines with LF.
`COPY` rejects that mix, so `01_create_raw.sql` skips the header with `tail -n +2` and
leaves the files as downloaded.
