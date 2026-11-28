---
title: FAQ
description: The questions users actually hit — 0-entity matrices, precision@k against DSSG, missing history periods, unlabeled entities, stale scores, adding an estimator, ignored feature groups, and the editable-install estimator error.
sidebar:
  order: 2
---

The questions that come up over and over, and where each answer lives in the
design. Every answer here traces to a concrete behaviour — an ADR, a CLI flag,
or a config rule — not folklore.

---

## Why did my run produce 0-entity (empty) matrices?

Almost always a **cache-identity leak**: the cohort and labels artifacts must
include the `as_of_dates` they were built for in their identity. If those dates
don't enter the hash, a later run over a *different* temporal grid can silently
cache-hit a cohort/labels artifact that was populated at other dates. The matrix
then inner-joins your entities against a cohort that is empty *for the dates you
asked about* — and you get zero rows.

This is exactly why forward scoring and retraining fold the single scoring date
back into the cohort/label config before building (see
`triage.adapters.forward.dated_config`): the experiment path pins its dates
upstream in the temporal config and deliberately excludes them from cohort/label
identity, but a one-off date is *not* derivable from the config, so it must enter
identity or the inner join comes back empty. If you're assembling artifacts
outside the normal `run` path, make sure the dates are part of what you hash.

See [identity and caching](/triage-pg/concepts/identity-and-caching/) and
[point-in-time correctness](/triage-pg/concepts/point-in-time-correctness/).

---

## My precision@k does not match DSSG triage's, or changed after upgrading to v1.3.0.

Check how many of your test rows have a label. Since v1.3.0 triage-pg computes
threshold metrics the way DSSG triage did: rank
every scored row, cut at k, then count only the labeled rows inside the cut.
Before v1.3.0 it dropped the unlabeled rows first, so `precision@100_abs` meant
"the top 100 among labeled entities". When every test row is labeled the two
agree. When labels are selective (an inspection nobody made), they do not, and
`triage db upgrade` recomputes the stored values.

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
entities that have the most, and builds nothing. A config written for v1.5.0
with a `history_query` also needs the new `history_period` key (for example
`'1 month'`); without it the config is refused at the start of the run. Make it
the label's window (`'6 month'` for a six-month label) and sum what the label
sums, or the raw-series baselines forecast another quantity than the label. The
numbers of the time-series baselines change where an entity had gaps, and the
matrices are rebuilt, not reused.

---

## My first run after upgrading to stored feature slices rebuilt every matrix.

From this release, triage-pg stores each date's features once and every matrix
that holds that date reads them. The matrix's identity now names those stored
features, and triage-pg's own version is part of every artifact's identity, so
the first run after the upgrade builds features, matrices and models again.
Later runs reuse them. No feature changes name or value. The rows of a matrix
are now sorted by `as_of_date` and `entity_id`.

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

---

## My first run after upgrading to v1.6.5 rebuilt every matrix.

triage-pg v1.6.5 runs on featurizer v1.6.0. The engine version is part of every
artifact's identity, so the first run after the upgrade builds features,
matrices and models again instead of reusing them. Later runs reuse them as
before.

No feature changes name or value. featurizer v1.6.0 changes only how it reads
the feature query: it runs the query once instead of twice, and it decodes the
result in bounded batches. Before, featurizer held the whole decoded result in
memory at once, so its peak memory grew with rows × columns. A matrix of
millions of rows and hundreds of columns could exhaust the machine's memory.
On the DirtyDuck tutorial, the eight matrices and every evaluation came out
identical on both versions, and featurizer took 1.9 s in place of 3.5 s.

---

## My features changed after upgrading to v1.5.0.

triage-pg v1.5.0 runs on featurizer v1.5.0, which changes the values of some
columns and keeps every column name. Three groups of columns move:

- **The sequence primitives** (`sequence_entropy`, `markov_conditional_entropy`,
  `max_transition_prob`, `state_volatility`, `transition_matrix_summary`,
  `rework_count`, `ngram_2_freq`, `ngram_3_freq`, `time_in_current_state`). A
  NULL category now counts as a state, so a step into or out of a NULL is a
  transition. `ngram_3_freq` on a series of two rows is now NULL.
- **The interval columns of `skewness`, `kurtosis`, `harmonic_mean` and
  `geometric_mean`.** Before, each `|interval=…` column repeated the
  whole-history value. Now each one reads only its window.
- **Interval columns with a `timestamp` as-of date, or an interval with a time
  part** such as `PT12H`. A window now ends at the as-of instant. With a `date`
  as-of date and intervals of whole days, weeks, months or years, nothing moves.

One change is triage-pg's own. The target's identifier columns other than its
id are no longer features: the key of a relationship the target is a parent of
(a `site_id` on a `person` target), an `index` variable, and its spatial index.
They were reaching the matrix as numbers, so a model could read a surrogate key
as an ordinal. A matrix of such a target now has those columns fewer, and its
width equals the feature count that `triage analyze-config` prints. To
keep one as a feature, declare it under the target's `variables:`.

The engine version is part of every artifact's identity, so the first run after
upgrading rebuilds features, matrices and models on its own. Compare the new
models with the old ones before you replace a model in production.

---

## My feature count dropped after upgrading to v1.3.1.

featurizer v1.3.1 stops emitting window features on an entity without a
`temporal_ix`: `cum_sum`, `cum_mean`, `cum_max`, `cum_min`, `cum_count`,
`first`, `last`, `previous`, `cdf`, `percent_rank` and `ntile`. Two cases lose
columns:

- **An undated target.** The target holds one row per id under each as-of date,
  so `CUM_SUM(<target>.X)` equalled `X`. The dropped columns were copies, and no
  remaining column changes value. DirtyDuck goes from 147 to 107 columns, all 40
  of them `CUM_SUM(facilities.…)`.
- **An undated child whose `id` several rows share.** `last`, `first`, `previous`
  and `ntile` depended on the order PostgreSQL read the rows in. Retrain a model
  that used one of them.

The engine version is part of every artifact's identity, so the first run after
upgrading rebuilds features, matrices and models on its own. To keep a window
feature, give the entity a `temporal_ix`.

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

## I get `ValueError: Cannot resolve a distribution for estimator module 'triage'`

The estimator library's version enters **model identity**, so
`engine_versions_for('model', …)` has to reverse-map the estimator's import
package to its installed distribution. It does that via
`importlib.metadata.packages_distributions()`, which reads `top_level.txt` /
`RECORD` — and a PEP 660 **editable install** (a plain `uv sync` of this project,
as in CI) frequently omits those, so triage-pg's own `triage.*` estimators
resolve to nothing even though the distribution *is* installed.

Current triage-pg handles this in two more steps. When the reverse-map is empty
it **falls back to the module name** as the distribution name (which holds for
`triage`, `sklearn`, `sksurv`, …). When that fails too, it looks for the
editable install whose project directory holds the module, through the install's
`direct_url.json` or `.pth` file. So an estimator from your own project resolves
even when the distribution is named differently from its packages (distribution
`med-supply`, package `forecasting`).

If you still hit this error, the message names where the module was found. The
project that provides it is not installed in the environment that runs triage:
install it (`uv sync`, `pip install -e .`) rather than adding it to
`PYTHONPATH`. See
[identity and caching](/triage-pg/concepts/identity-and-caching/).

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

## My feature group is being ignored.

`feature_groups` must be **nested under `feature_config`**. A
top-level `feature_groups:` key at the root of the experiment config is not read
by the adapter — it's silently ignored, so you get today's default behaviour (one
implicit group, one Run) with no error. The config validator now emits a warning
when it sees a stray top-level `feature_groups`, but the fix is to move it inside
`feature_config`:

```yaml
feature_config:
  # … your feature definitions …
  feature_groups:
    group_by: source_entity
    strategies: [all, leave-one-out, leave-one-in]
```

The adapter strips `feature_groups` back out before featurizer (or the
`feature_group` node identity) ever sees it — featurizer stays group-agnostic
; grouping is a triage-pg concern over featurizer's columns. See the
[configuration reference](/triage-pg/reference/configuration/).

---

## My run aborts on a feature column ending in `~1c0ca6e8`.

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

## `triage score` scattered Parquet files into my cron directory.

Fixed. `--project-path` (the matrix output root) now **defaults to the model's
own artifact root** — the parent of its recorded `artifact_uri` — so a bare
scheduled line like `triage score --model-id 42 --as-of-date 2026-07-01` writes
its production matrix beside the model's existing artifacts, not into whatever
CWD the scheduler happened to hand it. The same default applies to
`retrainpredict`, so retrained artifacts land next to the originals.

Pass `--project-path` only when you actually want to redirect output somewhere
else. If you're seeing Parquets in your cron directory, you're on an older build
where the default was the CWD — update.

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

Yes. Everything it creates lives in the `triage` schema — the 41 tables, the
views, the enums, the metric functions — **including alembic's stamp table**,
`triage.results_schema_versions`. Nothing is written to `public`, and nothing is
written to your schemas. Drop the schema and triage-pg is gone.

That last part was not true before **v1.1.2**: the stamp table was created
unqualified, so PostgreSQL resolved it through the connecting role's
`search_path` and it landed in whatever schema came first there. On a role
carrying `search_path = raw, clean, ontology, …` that meant a `raw`-schema table
triage-pg had no business creating. Upgrading is automatic — `triage db upgrade`
moves an old stamp into `triage` before running anything, so a database already
at head stays at head and no migration replays. The manual equivalent, if you
would rather do it yourself first:

```sql
alter table public.results_schema_versions set schema triage;
```

The registry control-plane database gets the same treatment in its own schema
(`registry.registry_schema_versions`).

---

## Why did my command connect to the tutorial database instead of my own?

Because a `database.yaml` in the current directory outranks `PG*` /
`DATABASE_URL` — [documented precedence](/triage-pg/reference/cli/), and the repo
root ships example connection files. Run a command from there with a production
environment loaded and the file still wins.

Since v1.1.2 that is at least loud: when a `database.yaml` is picked up while the
environment names a *different* database, the CLI logs a warning naming both. To
use the environment, run from a directory without a `database.yaml` — or name the
file you mean with `--dbfile`, which is always honoured without complaint.
