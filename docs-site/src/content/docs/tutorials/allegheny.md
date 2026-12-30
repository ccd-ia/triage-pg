---
title: "Allegheny County — DirtyDuck's question, eleven years of it"
description: Food facility inspections in Pittsburgh. The same resource-prioritization problem as DirtyDuck, on a second jurisdiction and ten temporal splits that cross 2020.
sidebar:
  order: 5
  label: Allegheny (second jurisdiction)
---

[DirtyDuck](/triage-pg/tutorials/dirtyduck/) asks which Chicago food facilities
will fail an inspection. This tutorial asks the same question of Allegheny
County, Pennsylvania, with data from 2014 to 2025. It is short, because the
method is DirtyDuck's. What changes is the data: a second jurisdiction, ten
temporal splits, and a pandemic in the middle of them.

Prerequisites: the [smoke test](/triage-pg/tutorials/dirtyduckling/) passes and
you have read DirtyDuck.

## The case

The Allegheny County Health Department inspects food facilities: about 8,400
are in the cohort at a typical date. Each inspection records the violations
it finds, and marks each one low, medium or high severity. The standards most
often marked high are cold holding temperatures, cleaning and sanitization,
and pest management.

**The question**: *which facilities will have a high-severity violation in a
routine inspection during the next 6 months?*

## The data and the stack

```bash
just allegheny-up

cat > allegheny-database.yaml <<'YAML'
host: 127.0.0.1
user: allegheny_user
pass: some_password
port: 5442
db: allegheny
YAML

uv run triage --dbfile allegheny-database.yaml db upgrade
```

The image holds the whole 2014-2025 archive that the Western Pennsylvania
Regional Data Center publishes under CC0: 124,674 inspections, 405,474
violations and 32,245 facilities. It has the three layers of every triage-pg
project. `ontology.entities` has the 16,652 facilities inspected at least once;
`ontology.events` has the 124,674 inspections, each with its violations counted
by severity.

## Three things the data makes you decide

The [dataset README](https://github.com/ccd-ia/triage-pg/blob/main/allegheny/README.md)
records each decision with the query behind it. Three of them are worth
reading before the config.

**The facility table describes 2025.** It is a snapshot of the register, and
the inspections table repeats its columns on every row: over the 124,674
inspections, the facility columns match the snapshot with 0 differences. So
`status` ("out of business") and the current placard are the future of every
earlier `as_of_date`, and they never reach the ontology. The start date is
dropped too: 1,522 facilities have an inspection before their own start date,
which means the register rewrote it later. The close date is used once, to end
a facility's activity period in the cohort. See
[point-in-time correctness](/triage-pg/concepts/point-in-time-correctness/).

**Not every inspection is an outcome.** The 37 inspection purposes reduce to
six groups:

| Group | Visits | With a high-severity violation |
| --- | --- | --- |
| routine | 73,773 | 30.1% |
| reinspection | 18,739 | 21.6% |
| complaint | 8,680 | 29.5% |
| other | 8,595 | 8.8% |
| covid | 8,492 | 0.1% |
| new_facility | 6,395 | 4.7% |

Only routine inspections make the label. A reinspection follows a failed visit,
a complaint chooses the facility for the department, and a COVID-19 assessment
checks pandemic rules. All of them stay in the data as history, and feed the
features.

**Severity starts in July 2014.** From January to June 2014 fewer than 3% of
"Initial" inspections carry a high-severity violation; from July on the share
is near 30%. The department did not become stricter in one month: the field was
not recorded before. The ontology stores those early counts as `NULL`, not
zero, and the config starts its features in July 2014.

## Formulation

From [`example/allegheny/experiment.yaml`](https://github.com/ccd-ia/triage-pg/blob/main/example/allegheny/experiment.yaml):

```yaml
problem_type: classification
task_framing: resource_prioritization
```

```sql
select
  entity_id,
  bool_or(n_high > 0)::integer as outcome
from ontology.events
where purpose_group = 'routine'
  and {as_of_date}::date <= date
  and date < {as_of_date}::date + {label_timespan}
group by entity_id
```

This is the framing of DirtyDuck's main config: the label exists only for the
facilities that were inspected in the window. Ask the config what it implies
before running it:

```bash
uv run triage --dbfile allegheny-database.yaml analyze-config \
  example/allegheny/experiment.yaml --estimate
```

```
  Config Version                               v8
  Problem type                     classification
  Feature columns                             103
  Cohorts                                       1
  Temporal splits                              10
  Distinct as_of dates                         21
  Label timespans                        6 months
  Matrices to build      20  (10 train + 10 test)
  Model grid size                               8
  Model groups                                  8
  Feature-group runs                            1
  Models to be trained                         80
```

The estimate lists the cohort and the labels of each `as_of_date`. These are
the ten test dates:

| Test as_of_date | Cohort | Labeled | Base rate |
| --- | --- | --- | --- |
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

Read the two right-hand columns down. In the first half of 2020 the department
gave a routine inspection to 1,667 facilities of the cohort, against 3,833 a
year earlier, and
the base rate fell from 0.32 to 0.20 by 2022 before it returned to 0.34. The
config spans those years on purpose. Routine inspections fell by half and did
not stop, and a model in production would have lived through them.

## Run it

```bash
uv run triage --dbfile allegheny-database.yaml run \
  example/allegheny/experiment.yaml --project-path /tmp/allegheny-run
```

```
Experiment 518d0ed6f906… completed: 1 run(s), 80 model(s), 675720 prediction(s),
480 evaluation(s).
```

The run takes about 2 minutes on a laptop. Average each model group over the
ten splits:

```bash
uv run triage --dbfile allegheny-database.yaml query "
select
  split_part(model_type, '.', -1) as model,
  count(distinct as_of_date) as splits,
  round(avg(value) filter (where metric = 'auc_roc')::numeric, 3) as auc_roc,
  round(avg(value) filter (where metric = 'precision@' and parameter = '100_abs')::numeric, 3) as p_at_100,
  round(avg(value) filter (where metric = 'precision@' and parameter = '10_pct')::numeric, 3) as p_at_10pct
from triage.leaderboard
where experiment_hash like '518d0ed6%'
group by model_group_id, model_type
order by p_at_10pct desc"
```

```
┏━━━━━━━━━━━━━━━━━━━━━━━━━━┳━━━━━━━━┳━━━━━━━━━┳━━━━━━━━━━┳━━━━━━━━━━━━┓
┃ model                    ┃ splits ┃ auc_roc ┃ p_at_100 ┃ p_at_10pct ┃
┡━━━━━━━━━━━━━━━━━━━━━━━━━━╇━━━━━━━━╇━━━━━━━━━╇━━━━━━━━━━╇━━━━━━━━━━━━┩
│ ScaledLogisticRegression │ 10     │ 0.758   │ 0.695    │ 0.658      │
│ ScaledLogisticRegression │ 10     │ 0.755   │ 0.733    │ 0.645      │
│ RandomForestClassifier   │ 10     │ 0.741   │ 0.718    │ 0.627      │
│ BaselineRankMultiFeature │ 10     │ 0.697   │ 0.752    │ 0.622      │
│ DecisionTreeClassifier   │ 10     │ 0.730   │ 0.684    │ 0.616      │
│ DecisionTreeClassifier   │ 10     │ 0.721   │ 0.670    │ 0.610      │
│ SimpleThresholder        │ 10     │ 0.625   │ 0.523    │ 0.489      │
│ DummyClassifier          │ 10     │ 0.500   │ 0.304    │ 0.292      │
└──────────────────────────┴────────┴─────────┴──────────┴────────────┘
```

## What the baselines say

The grid has three [baselines](/triage-pg/reference/baselines/), and they give
three different answers.

The constant floor (`DummyClassifier`) has a precision of 0.304 on the first
100 facilities: the base rate. Every model is far above it.

`BaselineRankMultiFeature` sorts the facilities by one column, the number of
high-severity violations of the last 3 years. On the first 100 facilities it
has the best average precision of the table, 0.752, against 0.733 for the best
model. A department that can visit 100 more facilities per semester gets as
good a list from one `order by` as from the grid.

The models pass the heuristic further down the list. On the top 10% of the
cohort the logistic regression has a precision of 0.658 against 0.622, and its
AUC is 0.758 against 0.697. This is DirtyDuck's result in a second
jurisdiction: the obvious column is hard to beat at the very top, and a model
earns its place when the list is long.

## Where next

- Change `model_update_frequency` to `6month` in the config: `analyze-config`
  then reports 20 splits and 160 models.
- [**Chicago 311**](/triage-pg/tutorials/chicago311/) carries a model into
  fairness auditing, subsets and monitoring.
- `just allegheny-down` when done.
