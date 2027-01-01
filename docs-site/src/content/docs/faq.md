---
title: FAQ
description: Common questions — rebuilds after an upgrade, where stored features live, precision@k against DSSG, unlabeled entities, missing history periods, the latest score, adding an estimator, feature groups, and connecting to the right database.
sidebar:
  order: 2
---

The questions that come up over and over. Every answer traces to a concrete
behaviour, a CLI flag or a config rule.

---

## My first run after upgrading rebuilt every matrix.

That is expected. triage-pg's own version is part of every artifact's identity,
so the first run after an upgrade builds features, matrices and models again.
Later runs reuse them. [Upgrading](/triage-pg/reference/upgrading/) lists what
else each release changes.

---

## Where do my features live now, and when are they reused?

triage-pg computes the features of each `as_of_date` once and stores them as
one Parquet file under `<storage root>/features/`. A matrix that holds that
date reads the file instead of running the feature queries again. That covers
three common cases:

- You change the label query. The matrices are rebuilt, and featurizer does not
  run.
- You change the imputation policy. The same.
- One Experiment has overlapping splits. Each date is computed once, not once
  for every matrix that holds it. On the DirtyDuck tutorial that is 5 date
  computations in place of 14.

A change to the temporal grid builds the cohort and the labels again, which is
cheap SQL, and reuses the stored features of every date the old and the new
grid share. A change to the feature configuration or to the cohort query
computes new features.

The stored features take disk space: roughly as much again as the features
inside the matrices. `triage gc` removes the files no live matrix uses.

Stored features are reused for as long as each source's `version_label` stays
the same. If you correct or backfill a source's data in place, change its
version label (or reset the affected Experiments). Otherwise later runs reuse
the features computed from the old data. A source with no version is never
trusted across runs: its features are reused only within the run that
computed them.

The target history follows the same rules. When `target_history` sets a
`history_query`, triage-pg runs that query once for each `as_of_date` and
stores the result as one Parquet file under `<storage root>/target_history/`.
Every matrix that holds the date reads the file, across splits, Runs and
Experiments, for as long as the history query, the cohort query and the
source versions match. A change to `history_period`, `history_series_width`
or `fill_missing_periods` reuses the stored history, because those settings
only place it on the calendar inside each matrix. `triage gc` removes the
history files no live matrix uses, and the `version_label` rule above applies
to corrected data.

---

## My precision@k does not match DSSG triage's.

Check how many of your test rows have a label. triage-pg computes threshold
metrics the way DSSG triage did: rank every scored row, cut at k, then count
only the labeled rows inside the cut. When labels are selective (an inspection
nobody made), many rows in the cut have no label.

`num_labeled_above_threshold` in `triage.evaluations` is the precision
denominator: how many labels the number rests on. The remaining difference from
DSSG is rounding: percentage thresholds round up (`ceil`) where DSSG truncated,
so `10_pct` can select one more row. See [evaluation](/triage-pg/reference/evaluation/).

---

## Are entities with no label treated as 0?

No. A cohort row the label query returns nothing for keeps a NULL label.
Training skips it and evaluation leaves it out of every denominator. To train on
those rows as 0 (or 1), set `label_config.include_missing_labels_in_train_as`.
It is DSSG's key with DSSG's meaning, and it never touches the test labels. Any
other unknown key in `label_config` or `cohort_config` is an error. See
[configuration](/triage-pg/reference/configuration/#entities-with-no-label-include_missing_labels_in_train_as).

---

## Can I use a target with more than two categories?

Not in one experiment. `problem_type: classification` scores one positive class,
and the run stops when the labels are built if `outcome` has more than two
distinct values. Write a 0/1 label for the category you want to rank by, and run
one experiment per category. A two-valued label must also be coded 0 and 1: a
label coded 1/2, 0/2 or -1/1 is refused, because the metrics count `outcome > 0`
as the positive and take the base rate as the mean of `outcome`. See
[configuration](/triage-pg/reference/configuration/#label_config).

A multi-class problem type is out of scope
([`.out-of-scope/multi-class.md`](https://github.com/ccd-ia/triage-pg/blob/main/.out-of-scope/multi-class.md)).
If you already have a multi-class model trained elsewhere, you can still evaluate
it here: run one binary experiment per category, then import the model's
probability of that category as its score, one
[`triage import-predictions`](/triage-pg/reference/cli/#import-a-model-trained-elsewhere)
per category.

---

## My run fails with missing history periods.

The message starts `HistoryGapsError: N of M target-history series have missing
periods inside their history`. Since v1.6.0 the raw series of a
`history_query` is placed on the calendar: each period sits in the slot
`k × history_period` before the as_of_date, and a period the query does not
return is a gap. Seasonal naive, ETS, Holt–Winters, Croston and Croston-SBA
need every period to forecast from the right months, so with one of them in the
grid the run stops while the first matrix is built, before any model is
fitted.

The usual cause is a `group by` over events: a month with no event returns no
row. Fix it one of two ways:

- **Return every period.** Build a calendar with `generate_series` and
  left-join the counts to it, so a month with no event is a 0. The DirtyDuck
  regression example does this; its query is on
  [target history](/triage-pg/concepts/target-history/).
- **Say how to fill.** `fill_missing_periods: zero` treats a missing period as
  0, inside each series only. `fill_missing_periods: null` keeps the gaps, and
  those five baselines make no prediction for a row with one (the
  [coverage](/triage-pg/reference/evaluation/) of their model group shows how
  many).

`triage check history experiment.yaml` lists the gaps before a run, with the
entities that have the most, and builds nothing. Set `history_period` to
the label's window (`'6 month'` for a six-month label) and sum what the label
sums, or the raw-series baselines forecast another quantity than the label.

---

## Why isn't my latest score the latest?

Because predictions are **append-only**. Every scoring run *inserts*
rows carrying a `scored_at` wall-clock timestamp; nothing is ever overwritten,
and the table is time-partitioned. Re-scoring the same model at the same
`as_of_date` doesn't replace the old row — it adds a new one. So `(model,
entity, as_of_date)` is **not** unique, and a naive read gives you whichever row
the planner returned, not the newest.

To read "current", pick the maximum `scored_at` per key. Keep `split_kind` in
the key, so a `triage score` row (`production`) at a test date stays apart from
that date's test row.

```sql
select distinct on (model_id, entity_id, as_of_date, split_kind)
       model_id, entity_id, as_of_date, split_kind, score, scored_at
from triage.predictions
order by model_id, entity_id, as_of_date, split_kind, scored_at desc
```

`triage.latest_predictions` is this query (since v1.3.1).

This is a concept to teach, not a bug: "a score is not the latest score." The
payoff is that prediction history, drift, and trajectories are already recorded
and become a `GROUP BY` later, with no migration. See
[the data model](/triage-pg/concepts/the-data-model/).

---

## I ran an Experiment again. Which models does audition read?

The latest Run's. A model group is the estimator, its hyperparameters and its
feature list. A second Run with the same features and grid fits a new model in
each group, on the same splits, whenever something else changed: the triage-pg
version, a `history_query`, an imputation strategy, the data. The group then
has two models per split.

Audition, the leaderboard, the coverage and common-rows commands,
`triage postmodel` on a group and the dashboard's group pages read one model
per group and split: the one from the latest Run that built or reused it. A
Run that completed outranks one that is still running or failed, so a long
re-run does not replace the previous attempt until it finishes.

The earlier models and their predictions stay in the database, and the
commands that take a model id still read them. The view `triage.current_models` lists the models the group
commands read.

---

## How do I add an estimator?

Put its **dotted `class_path`** under `grid_config`, with each hyperparameter as a
list — the run sweeps the cartesian product. Any `sklearn.*` estimator class
works directly, and triage-pg ships
`triage.component.catwalk.estimators.classifiers.ScaledLogisticRegression` (a
minmax-scaler + logistic regression, so the persisted coefficients sit on
comparable [0, 1]-scaled features):

```yaml
grid_config:
  'sklearn.ensemble.RandomForestClassifier':
    n_estimators: [10, 100]
    max_depth: [3, 5]
  'triage.component.catwalk.estimators.classifiers.ScaledLogisticRegression':
    C: [0.01, 1.0]
    penalty: ['l2']
    max_iter: [1000]
```

Any importable class with a scikit-learn-style `fit`/`predict` interface is fair
game — the class path is resolved at train time. See the
[configuration reference](/triage-pg/reference/configuration/).

---

## Can triage-pg evaluate a model it did not train?

Yes, if the model gives one score per `(entity_id, as_of_date)`. Run the
Experiment once with any grid (a baseline is enough), so that its Cohort,
labels and splits exist. Then import the external model's test scores:

```console
$ triage import-predictions scores.parquet --experiment <hash> --model-group MyNetwork
```

The scores become a model group named `external.MyNetwork`, evaluated in
PostgreSQL on the Experiment's labels, rows and cuts. The leaderboard, audition,
the bias metrics and the diagnostics that read scores and labels then compare
it with the models triage-pg trained. Every imported row must belong to the
Experiment's Cohort at a test date.

triage-pg cannot check how the scores were made. Whether the model used only
data knowable before each `as_of_date` is for you to guarantee. The commands
that need the fitted estimator, such as `triage score` and
`triage postmodel structure`, refuse an imported model. See the
[CLI tour](/triage-pg/reference/cli/#import-a-model-trained-elsewhere).

---

## I get `ValueError: Cannot resolve a distribution for estimator module …`

The estimator library's version is part of a model's identity, so triage-pg
looks up the installed distribution that provides the estimator's module. This
error means it found none: the project that provides the module is not
installed in the environment that runs triage. Install it (`uv sync`,
`pip install -e .`) rather than adding it to `PYTHONPATH`. The message names
where the module was found. See
[identity and caching](/triage-pg/concepts/identity-and-caching/).

---

## My feature group is being ignored.

`feature_groups` must be **nested under `feature_config`**. A
top-level `feature_groups:` key at the root of the experiment config is not read
by the adapter — it's silently ignored, so you get today's default behaviour (one
implicit group, one Run) with no error. The config check warns about a
top-level `feature_groups` and the run goes on without it. Move it inside
`feature_config`:

```yaml
feature_config:
  # … your feature definitions …
  feature_groups:
    group_by: source_entity
    strategies: [all, leave-one-out, leave-one-in]
```

The adapter strips `feature_groups` back out before featurizer (or the
`feature_group` node identity) ever sees it: featurizer knows nothing of
groups, which are a triage-pg concern over featurizer's columns. See the
[configuration reference](/triage-pg/reference/configuration/).

---

## My feature group glob matches no column ending in `~<hash>`.

The message reads *"feature column `…frecuen~1c0ca6e8` matches no
`feature_groups.definitions` glob"*, and its advice — add a glob or widen one —
looks impossible to follow. It is: that suffix is a content hash you cannot
predict or type.

What happened is that the generated feature name was longer than PostgreSQL's
63-byte identifier limit, so featurizer hash-truncated it **from the tail**. A
glob aimed at a fragment that sits past the cut (`"*frecuencia_cardiaca*"`) still
describes the feature correctly, but no longer appears in the physical column
name.

You do not need to work around it. Globs are matched against each column's full,
untruncated **label** as well as its physical name, so write the glob against the
label and it will match. To confirm before running anything:

```console
$ triage analyze-config experiment.yaml --features '*frecuencia_cardiaca*'
```

That prints exactly the columns partitioning would group (same matching rule),
showing truncated ones as `label → column`. `--features '*'` lists every column.
Neither needs a database.

Two related notes. `group_by: source_entity` — the default — is never affected:
truncation keeps the head of the name, so the leading `<alias>.` token always
survives. And a glob you previously hand-wrote against a truncated name still
works; matching the label is additional, not a replacement.

---

## The tutorial fails at `db upgrade` / can't connect.

Two usual causes:

1. **No connection file.** The CLI needs to know how to reach the tutorial DB.
   Create the git-ignored `dirtyduck-database.yaml` and pass it with `--dbfile`
   (the [Dirty Duckling tutorial](/triage-pg/tutorials/dirtyduckling/) has the
   exact contents). Without it, the CLI falls back to your ambient `PG*` env and
   connects to the wrong place — or nowhere.

2. **The DB is still loading.** The tutorial container does a first-boot data
   load that takes a few minutes; connecting before it finishes fails. Wait until
   Postgres is actually accepting connections:

   ```bash
   pg_isready -h 127.0.0.1 -p 5440
   # 127.0.0.1:5440 - accepting connections
   ```

   Only then run `uv run triage --dbfile dirtyduck-database.yaml db upgrade`. If
   port 5440 is taken, pick another and adjust `dirtyduck-database.yaml` to match.

---

## Can triage-pg share a database with a project that already has schemas?

Yes. Everything it creates lives in the `triage` schema: the tables, the views,
the enums, the metric functions and alembic's stamp table,
`triage.results_schema_versions`. Nothing is written to `public`, and nothing is
written to your schemas. Drop the schema and triage-pg is gone. The registry
control-plane database works the same way in its own schema
(`registry.registry_schema_versions`).

Releases before v1.1.2 created the stamp table through the connecting role's
`search_path`, so it could land in one of your schemas. `triage db upgrade`
moves an old stamp into `triage` before running anything.

---

## Why did my command connect to the tutorial database instead of my own?

Because a `database.yaml` in the current directory outranks `PG*` and
`DATABASE_URL` ([documented precedence](/triage-pg/reference/cli/)). The
tutorials have you create connection files such as `dirtyduck-database.yaml`
in the repository root, so a command run from there can pick one up even with
another environment loaded. When a `database.yaml` is picked up while the
environment names a different database, the CLI logs a warning naming both.
To use the environment, run from a directory without a `database.yaml`, or name
the file you mean with `--dbfile`, which is always honoured.
