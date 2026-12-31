# triage-pg

**A PostgreSQL-native, deliberately simplified fork of [`triage`](https://github.com/dssg/triage) for temporal machine learning on tabular public-policy data.**

[![ci](https://github.com/ccd-ia/triage-pg/actions/workflows/ci.yml/badge.svg)](https://github.com/ccd-ia/triage-pg/actions/workflows/ci.yml)
[![release](https://img.shields.io/github/v/release/ccd-ia/triage-pg?include_prereleases&label=release)](https://github.com/ccd-ia/triage-pg/releases)
[![ghcr](https://img.shields.io/badge/ghcr.io-triage--pg-blue?logo=docker&logoColor=white)](https://github.com/orgs/ccd-ia/packages/container/package/triage-pg)
[![DOI](https://zenodo.org/badge/DOI/10.5281/zenodo.22292553.svg)](https://doi.org/10.5281/zenodo.22292553)
[![license](https://img.shields.io/badge/license-MIT-green)](LICENSE)

triage-pg builds end-to-end early-warning and resource-prioritization models — cohort selection, temporally-correct feature generation, training, prediction, and in-database evaluation — with PostgreSQL as the single substrate, aimed at teaching, consulting, and production monitoring.

> **Status: `v1.6.8` released.** The full pipeline runs end-to-end on three real tutorial datasets across all four problem types (including survival) — each with baseline floors — plus in-PG evaluation, fairness auditing, audition, postmodeling diagnostics, a read dashboard + write webapp, and production monitoring. The cloud profile (RDS + S3 + AWS Batch) is live-validated: a full Batch E2E gated the `v1.0.0` release. The accepted architecture decisions are audited against the code in [`docs/adr-conformance.md`](docs/adr-conformance.md).

**New here?** Start at the [docs site](https://ccd-ia.github.io/triage-pg/) — or jump straight to the [onboarding one-pager](https://ccd-ia.github.io/triage-pg/onboarding/) · **Coming from DSSG triage?** The [honest side-by-side](https://ccd-ia.github.io/triage-pg/triage-pg-vs-dssg-triage.html). (Sources live in the repo under [`docs/`](docs/).)

## The pipeline

```mermaid
flowchart LR
    S[(ontology.*\nyour tables)] --> C[cohort]
    C --> L[labels]
    S --> F[featurizer\nDFS, as-of joins]
    C --> F
    F --> M[matrices\nParquet]
    L --> M
    M --> T[train\ngrid × splits]
    T --> P[(predictions\nappend-only)]
    P --> E[in-PG evaluation\nmetrics · bias · audition]
    E --> D[dashboard + CLI]
    P --> MO[monitoring\ndrift · volume · outcomes]
```

Every artifact along the way (cohort, labels, matrices, models) is content-addressed over its **complete input closure** — caching, provenance, and GC come from one derivation DAG ([`docs/derivation-dag.md`](docs/derivation-dag.md)).

## The database schema

triage-pg is **two-tier**: a small **registry** control-plane database (projects, users, submissions) routes to **one project database per Project**, each holding a `triage` schema. Only predictions and evaluation live in Postgres — matrices are Parquet on local FS / S3. Every built artifact (cohort, labels, matrices, models) is a **content-addressed node** in the derivation DAG, so caching, provenance, and garbage collection all fall out of the schema below (this is the per-project `triage` backbone; the derivation/GC and importance edges are elided — see the full ERD).

```mermaid
erDiagram
    experiments ||--o{ runs : "attempts"
    runs ||--o{ artifacts : "builds"
    sources ||--o{ source_versions : "pinned per run"
    artifacts ||--o{ cohorts : ""
    artifacts ||--o{ labels : ""
    artifacts ||--o{ matrices : ""
    artifacts ||--|| models : ""
    matrices ||--o{ models : "trains"
    models ||--o{ predictions : "append-only"
    models ||--o{ evaluations : "in-PG metrics"
    models ||--o{ bias_metrics : "fairness"
```

| Cluster | Tables |
|---|---|
| Lineage / run metadata | `experiments`, `runs`, `model_groups` |
| Artifact derivation DAG | `artifacts`, `artifact_inputs`, `run_artifacts` |
| Source registry & pinning | `sources`, `source_versions`, `run_source_pins` |
| Cohorts & labels | `cohorts`, `labels`, `protected_groups` |
| Matrices & models | `matrices`, `models` |
| Predictions | `predictions` — append-only, range-partitioned on `scored_at` |
| Evaluation & bias | `evaluations`, `bias_metrics`, `subsets` / `subset_members` |
| Postmodeling & importances | `feature_importances`, `individual_importances`, crosstabs / error-tree tables, `prototypes`, `survival_diagnostics` |

`problem_type` (`classification` · `regression_ranking` · `regression` · `survival`) and `artifact_kind` (`cohort` · `labels` · `feature_group` · `matrix` · `model`) are Postgres enums. The full ERD — every foreign-key edge with its `ON DELETE` behavior (CASCADE / RESTRICT to enforce append-only history / SET NULL) — is in [`docs/erd.md`](docs/erd.md); the design rationale (registry + per-project split, resolved decisions) is in [`docs/schema-design.md`](docs/schema-design.md).

## Core contracts

A handful of rules make triage-pg's numbers trustworthy — internalize them before your first run. The [Concepts](https://ccd-ia.github.io/triage-pg/concepts/) pages explain the *why*; the short version:

- **Point-in-time correctness is the cardinal rule.** Features for an `as_of_date` may use only data knowable *strictly before* it — and a feature's knowledge date is when the data *became known*, not when the event occurred. Leakage silently inflates offline metrics and then fails in production.
- **The imputation split is a leakage boundary.** Fit-free imputation (zero/constant + an `*_imp` missing-flag) runs in featurizer; fit-based imputation (mean/median/mode) is fitted on the *training split only*, in the triage-pg adapter. Never fit a statistic over the full matrix.
- **A score is not the latest score.** Predictions are append-only — stamped with `scored_at`, never overwritten; a read that wants "current" must pick the latest `scored_at`.
- **Matrices are Parquet, not Postgres.** Only predictions and evaluations live in the project database; matrices and serialized models live on local FS / S3.
- **Label columns follow `problem_type`.** `outcome` for classification/regression; `duration, event_observed` for the survival path.

Full detail: the [Configuration reference](https://ccd-ia.github.io/triage-pg/reference/configuration/) documents every `experiment.yaml` key, and the [FAQ](https://ccd-ia.github.io/triage-pg/faq/) covers the errors people actually hit.

## What you get

| Capability | The triage-pg shape |
|---|---|
| **Problem types** | classification · regression-as-ranking · regression · **survival** (scikit-survival + an in-PG C-index matching `concordance_index_censored` to 1e-9) — one `problem_type` switch |
| **Features** | [`featurizer`](https://github.com/ccd-ia/featurizer): PostgreSQL-native Deep Feature Synthesis, point-in-time-correct via as-of joins |
| **Evaluation** | PL/pgSQL over the predictions table — precision@k/recall@k/AUC/AP, Brier/log loss/ECE, RMSE/MAE/R²/WAPE, pinball@τ for quantile forecasts, lift@k/captured@k/NDCG@k/AUCC/Spearman for regression-as-ranking, C-index; per-date rows + windowed rollups; **subset evaluations** on named cohort slices. A top-k cut ranks every scored row and the metric counts the labeled ones, as DSSG did — so selective-labels problems (inspections) read correctly; `triage check metrics` recomputes every stored value with scikit-learn and numpy |
| **Fairness** | SQL group-bys over `protected_groups`: 8 per-group metrics with disparity + τ verdicts, config-driven ingestion, and the Aequitas **fairness tree** as a guidance wizard ([`docs/fairness.md`](docs/fairness.md)) |
| **Model selection** | in-PG audition: distance-from-best, max regret, regret-next-time, all 8 DSSG selection rules — dashboard tab + `triage audition` |
| **External models** | `triage import-predictions`: the test scores of a model trained elsewhere, checked against an Experiment's Cohort and splits and evaluated by the same SQL as the trained models; no estimator is stored |
| **Postmodeling** | crosstabs, error trees ("where does it fail?"), calibration with tied scores kept in one decile, list overlap, per-entity contributions, and a set per problem type — near-miss bands and prototypes for classification; residuals, bias by history band and wins against a baseline for regression; lift and cumulative gains for regression-as-ranking; Kaplan-Meier by risk decile, Uno's C and Brier(t) for survival — with model groups compared on the rows all of them scored (`postmodel compare-rows`, `audition --common-rows`). CLI computes, PG persists, dashboard reads ([`docs/postmodeling.md`](docs/postmodeling.md)); `triage plot` draws 21 figures from your own project database as SVG, PNG or PDF |
| **Monitoring** | scheduled `triage score` + drift (PSI/KS at scipy parity), volume, calibration, realized-outcome tracking — SQL over append-only predictions, no daemon ([`docs/monitoring.md`](docs/monitoring.md)) |
| **Pre-flight** | `triage analyze-config`: matrices, model groups and models-to-be-trained before anything runs, the feature-group fan-out expanded, and a refusal when a name-pinned baseline cannot survive it — all config-only; `--estimate` adds cohort/label counts and base rates; `triage check leakage` tests whether the cohort, label and feature queries read data from after the as-of date; target history is placed on the calendar, and `triage check history` lists the missing periods of a `history_query` that would stop a run |
| **Multi-tenancy** | one database per project + a registry control plane; project switcher in the dashboard; `triage project create/drop`; `triage reset` clears a project's results after a data reload and keeps its source registry, also when the `triage` schema lives inside a host database |
| **UIs** | read dashboard (experiments ▸ model groups ▸ models) + write webapp (validated submissions) + OIDC auth, and `triage tui` — a terminal cockpit over the same views, on the [lynkeus](https://github.com/nanounanue/lynkeus) shell, with a headless twin per screen (`--json`) for agents, and `triage.el`, an Emacs front end that draws the CLI's JSON — all business-logic-free |
| **Deployment** | `local` (standalone PostgreSQL) and `cloud` (RDS IAM + S3 + AWS Batch; Terraform in [`infra/terraform/`](infra/terraform/)) behind one profile seam |

| ![Experiment overview — model groups × splits heatmap](docs/images/experiment-overview.png) | ![Model card — curves, calibration, diagnostics](docs/images/model-sheet.png) | ![Production monitoring — drift, volume, outcomes](docs/images/monitoring-view.png) |
|---|---|---|
| the experiment overview | one model's card | production monitoring |

The same diagnostics as files, drawn by `triage plot` from the DirtyDuck
tutorial's regression and survival Experiments; the
[regression](https://ccd-ia.github.io/triage-pg/guides/reading-regression-diagnostics/)
and [survival](https://ccd-ia.github.io/triage-pg/guides/reading-survival-diagnostics/)
guides read them:

| ![Forecast against outcome for a random forest that forecasts violation counts: the forecasts fall in a few columns while the outcomes spread from 1 to 42](docs/images/regression-diagnostics.png) | ![Model group against its baseline group, MAE per segment: the model wins in eight of nine segments, by most in the high-history band, and the baseline wins in one](docs/images/regression-segments.png) | ![Kaplan-Meier survival of three risk tertiles, and the probability of a failed inspection within 90 days per risk decile](docs/images/survival-km.png) |
|---|---|---|
| `triage plot forecast-actual 526` | `triage plot segments 71` | `triage plot km 413 --horizon 90` |

The same project from the terminal — `triage tui`, no browser and no port to
forward. Eight tabs, every number a `SELECT` over the views above; the
[tour](https://ccd-ia.github.io/triage-pg/reference/tui/) walks through them:

| ![Status tab — database facts, row gauges, the last runs, pending work](docs/images/tui-status.png) | ![Runs tab — the run list, its artifact stages and its live log](docs/images/tui-runs.png) | ![Leaderboard tab — one row per model group, sparkline over the test as-of dates](docs/images/tui-leaderboard.png) |
|---|---|---|
| status and pending work | a run, stage by stage | the leaderboard matview |

The same project from Emacs — `M-x triage-status` opens a Magit-style buffer
with the Experiments matched to their config files; `RET` shows an
Experiment's plan and history, and `?` opens a menu for every CLI action. The
[Emacs page](https://ccd-ia.github.io/triage-pg/reference/emacs/) covers
installation and keys:

| ![Status buffer — the database header, Experiments matched to their config files, recent runs](docs/images/emacs-status.png) | ![Experiment view — identity, validation, the plan the config implies, the history in the database](docs/images/emacs-experiment.png) | ![Dispatch menu — run, check, analyze, results, score, plot, postmodel, maintain, serve](docs/images/emacs-dispatch.png) |
|---|---|---|
| the status buffer | one Experiment: plan and history | a menu for every CLI action |

## Five minutes to a running experiment

```bash
uv sync --extra dev --extra dashboard
just chi311-up                                   # real Chicago 311 data in a docker Postgres
# …point triage at it and run (full steps: docs/quickstart.md)
uv run triage --dbfile chicago311-database.yaml analyze-config \
  example/chicago311/experiment.yaml            # what it will do, before it does it
uv run triage --dbfile chicago311-database.yaml run \
  example/chicago311/experiment.yaml --project-path /tmp/chi311-run
uv run triage leaderboard <experiment-hash>      # or `just serve` for the dashboard
just tui                                         # the terminal cockpit: status · runs · leaderboard · audition
```

`analyze-config` is the dry run: it reports the matrices, model groups and
**models to be trained** the config implies — derived from the config alone, no
database — so you know the size of the job before starting it. Add `--estimate`
and it also counts the cohort and label rows behind those models.

Prefer to be taught rather than shown commands? The **[tutorials](https://ccd-ia.github.io/triage-pg/tutorials/)** are DSSG-style case studies: the [Dirty Duckling smoke test](https://ccd-ia.github.io/triage-pg/tutorials/dirtyduckling/), the full [DirtyDuck case study](https://ccd-ia.github.io/triage-pg/tutorials/dirtyduck/) (both problem framings), [Chicago 311](https://ccd-ia.github.io/triage-pg/tutorials/chicago311/) (fairness · monitoring · survival), [DonorsChoose](https://ccd-ia.github.io/triage-pg/tutorials/donorschoose/) (deep feature synthesis), and [Allegheny County](https://ccd-ia.github.io/triage-pg/tutorials/allegheny/) (DirtyDuck's question in a second jurisdiction, ten splits). The command-reference walkthrough — your-own-data projects, the multi-project dashboard, webapp submissions — is [`docs/quickstart.md`](docs/quickstart.md). Four tutorial datasets ship as self-contained dockers: **DirtyDuck** food inspections ([`dirtyduck/`](dirtyduck/README.md)), **DonorsChoose** KDD Cup 2014 ([`donorschoose/`](donorschoose/README.md)), **Chicago 311** ([`chicago311/`](chicago311/README.md)), and **Allegheny County** food inspections ([`allegheny/`](allegheny/README.md)).

Installation reality: not on PyPI — clone and `uv sync`. Needs PostgreSQL 11+ (plain, no extensions). Optional extras: `dashboard` (FastAPI + SPA), `survival` (scikit-survival), `oidc` (real webapp auth).

The dashboard's SPA is built into the wheel when Node is available at build time, so `uv add "triage @ git+https://github.com/ccd-ia/triage-pg.git@v1.6.8"` gives you a working dashboard. Built without Node, the package still installs and the dashboard serves a page telling you to run `cd frontend && npm ci && npm run build` and point `TRIAGE_DASHBOARD_STATIC` at `frontend/dist` — which is what `just serve` does from a checkout. The container image always carries the bundle.

No local Python at all: every release ships a public container — `docker pull ghcr.io/ccd-ia/triage-pg:v1.6.8` gives you the `triage` CLI (and a `dashboard` image stage) against any PostgreSQL you point it at.

## Acknowledgment — built on DSSG's triage

triage-pg is a fork of **[triage](https://github.com/dssg/triage)**, created by the **Center for Data Science and Public Policy (DSaPP) at the University of Chicago** and maintained at **Carnegie Mellon University**. The hard, valuable ideas at the heart of this project are theirs: temporal cross-validation (`timechop`), leakage-safe feature engineering, reproducible model governance and hashing, bias auditing, and the whole "operational design questions → modeling choices" framing. The feature engine triage-pg adopts, [`featurizer`](https://github.com/ccd-ia/featurizer), is likewise a DSSG-lineage Deep Feature Synthesis project.

triage-pg stands on that work, **preserves its MIT license and copyright**, and keeps the full git history for attribution. Thank you to the triage authors and community.

If you want the original, full-featured, battle-tested toolkit, use **[dssg/triage](https://github.com/dssg/triage)** — it is actively maintained and supports a great deal that triage-pg deliberately drops. The dimension-by-dimension comparison lives at [triage-pg vs DSSG triage](https://ccd-ia.github.io/triage-pg/triage-pg-vs-dssg-triage.html) (source: `docs/triage-pg-vs-dssg-triage.html`).

## Why a separate project?

An effort to modernize triage *in place* (PR #994 on dssg/triage) accumulated too much friction against the existing test suite, dependency surface, and backward-compatibility constraints to be worth continuing. Rather than keep fighting that, triage-pg starts from triage's modernized core and takes a different, **opinionated and intentionally breaking** direction — one that does not belong upstream because it removes and reshapes things the original supports:

- **PostgreSQL as the whole substrate.** Evaluation, leaderboards, audition, and bias metrics run *in the database* (PL/pgSQL over a predictions table), not in pandas. No Aequitas dependency — fairness metrics are SQL group-bys, guided by the Aequitas fairness tree.
- **A modern feature engine.** Feature generation moves from Collate to [`featurizer`](https://github.com/ccd-ia/featurizer), a PostgreSQL-native Deep Feature Synthesis engine that is point-in-time-correct via as-of joins.
- **More problem types.** Beyond binary classification: regression-as-ranking, pure regression, and fully runnable survival analysis, selected by a `problem_type` switch.
- **Append-only, monitoring-ready predictions** — timestamped and partitioned, so prediction history is captured from day one; production monitoring is a config block and a cron line, not a service.
- **Guix-style artifact derivation DAG.** Every built artifact (cohort, labels, feature groups, matrices, models) is identified by a hash over its *complete input closure*, with explicit dependency edges recorded in the project database. Caching is by derivation (no manual `replace=True` vigilance), provenance is queryable in SQL, and garbage collection works by reachability from live roots. See [`docs/derivation-dag.md`](docs/derivation-dag.md) and ADRs 0013–0017.
- **Multi-tenant by database.** One PostgreSQL database per project plus a registry control plane, with two deployment profiles: a **local** profile (standalone PostgreSQL — laptops, teaching, tests) and a **cloud** profile (RDS/Aurora + IAM auth + S3 + AWS Batch).
- **Smaller surface.** No standalone postmodeling module (it dissolved into persisted diagnostics + SQL views + dashboard panels); `rq` and multicore orchestration removed; modern tooling throughout (uv, ruff, loguru, typer, psycopg3, Python 3.12).

The full rationale — decision by decision — lives in the Architecture Decision Records under [`docs/adr/`](docs/adr/), with the domain glossary in [`CONTEXT.md`](CONTEXT.md) and the results-database design in [`docs/schema-design.md`](docs/schema-design.md).

## Development

triage-pg uses the Astral toolchain:

```bash
uv sync --extra dev          # create / sync the environment
just --list                  # list available recipes
just test                    # run the test suite
just alembic upgrade head    # apply the results-schema migration (needs a PostgreSQL)
```

Database connection comes from `DATABASE_URL` or the standard `PG*` environment variables (e.g. loaded via direnv) — there are no hardcoded credentials. Tests spin up their own throwaway PostgreSQL via `pytest-postgresql`.

`main` is protected — every change lands through a pull request with green CI, this repository's own sessions included — so a change coming from another session starts at ["Changing triage-pg from another session"](CONTRIBUTING.md#changing-triage-pg-from-another-session) in `CONTRIBUTING.md`, which says what is an issue, what may be a pull request, and how the branch is made.

## License

MIT — see [`LICENSE`](LICENSE). triage-pg is a derivative work of triage (© 2019 Data Science and Public Policy, University of Chicago); the original copyright notice and MIT terms are preserved.
