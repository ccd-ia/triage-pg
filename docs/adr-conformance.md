# ADR conformance audit

- Date: 2026-07-03
- Updated: 2026-08-07 — extended through ADR-0031 (post-v1.1.0 close-out plan,
  Phases 3 and 6). ADRs 0026–0028 were only *planned* at the original audit (their
  criteria pre-check is Flag #4 below); all three have since been accepted and
  implemented, so they get table rows now, alongside the ADRs written after
  the audit (0029 cloud-validation target, 0030 target-history path, 0031 SHAP
  scope — written and audited the same day).
- Updated: 2026-10-23 — extended through ADR-0033: 0032 (forward-scoring cohort,
  v1.2.0) and 0033 (threshold metrics over the full population, v1.3.0). The 0031
  gate was re-checked and still holds.
- Updated: 2026-10-28 — extended through ADR-0034 (the leakage check,
  `triage check leakage`), audited on its branch before merge.
- Updated: 2026-11-14 — extended through ADR-0036 (target history on the calendar),
  with update notes on 0007, 0011 and 0030 from the calendar-target-history plan
  (v1.6.0). Verified against `381e860e` on branch `adolfo/docs-parity`, and live on
  the DirtyDuck tutorial database after `triage db upgrade` to
  `0037_near_miss_and_prototypes`.
- Auditor: claude-fable-5 (Claude Code), per `specs/triage-pg-v1-completion.html` Phase 1
- Method: every ADR re-read against the tree at `76eb46fc`; evidence spot-verified by
  running the cited greps/tests, not by trusting status lines. The full suite was run
  green at the end of the audit (see Verification at the bottom). The 2026-08-07 rows
  were verified the same way against the tree at `81d17111`, the 2026-10-23 rows
  against `d159037f` (v1.3.0), and the 2026-10-28 row against `d64b96f4` (branch
  `adolfo/model-validity-guides`).

Verdicts: **fulfilled** (implemented + evidence verified) · **partial** (a named gap
remains) · **holding** (a deliberate deferral that still holds) · **code-complete,
unexercised** (built + mock-tested, never run against the real environment).

| ADR | Decision (short) | Verdict | Evidence |
|------|-----------------|---------|----------|
| 0001 | Clean fork, fresh repo, greenfield schema | fulfilled | `git remote -v`: origin=`ccd-ia/triage-pg`, dssg push-disabled; greenfield baseline `results_schema/alembic/versions/0001_initial_triage_schema.py` |
| 0002 | DB-per-project + registry control plane | fulfilled (closed 2026-07-03) | Registry schema: `registry_schema/alembic/versions/0001_initial_registry_schema.py`; routing: `dashboard/project_routing.py` + `dashboard_tests/test_project_routing.py` (ADR-0025). The lifecycle gap found by this audit was closed the same day (plan Phase 2): `triage project create/drop/list`, `src/triage/project_lifecycle.py`, registry migration 0002, `src/tests/test_project_lifecycle.py` |
| 0003 | Plain PG, two profiles behind three adapters | fulfilled | `triage/profiles/{__init__,protocols,auth,storage,execution}.py`, fail-fast `load_profile`; `src/tests/test_profiles.py` (mocked AWS); spec `docs/cloud-profile-spec.md` |
| 0004 | Cloud auth = RDS IAM tokens | **code-complete, unexercised** | `profiles/auth.py` `CloudAuth` (`generate_db_auth_token`, per-connection token, `verify-full`); moto/stub-tested only — never run against live RDS → plan Phase 5 (gated) |
| 0005 | Execution = one AWS Batch job per experiment | **code-complete, unexercised** | `profiles/execution.py` `BatchExecution`; rq/multicore removed (grep: no `multiprocessing` under `adapters/`); no live Batch run, no `describe_jobs` status poll → plan Phase 5 (gated) |
| 0006 | Append-only, timestamped, partitioned predictions | fulfilled | Migration 0001: `partition by range (scored_at)` (line 230, quarterly); append-only asserted by `adapter_tests/test_run_orchestration.py:353`. Monitoring *features* still deferred → plan Phase 6 |
| 0007 | Evaluation + leaderboards + bias in PostgreSQL | fulfilled (with recorded waiver) | Migration 0002 PL/pgSQL metrics validated vs sklearn (`catwalk_tests/test_in_pg_metrics.py`); bias group-bys + disparity vs reference validated on hand-computed fixtures matching Aequitas' definitions (`test_bias_metrics_group_by_and_disparity`, `test_bias_metrics_explicit_reference_group`). Direct Aequitas-output parity **waived** — Aequitas is pandas-2-incompatible and cannot run to produce references (the very reason it was dropped); waiver recorded on the ADR. Flag #1 (audition dual surface) closed 2026-07-05: `component/audition` retired, SQL+CLI parity via migration 0013 (see Flags). Update 2026-07-06 (v1-release plan P2–P5): the bias metric set is COMPLETE (fnr/for/npv + τ verdicts, migration 0014; `bias_config` ingestion end-to-end) and subset evaluation FILTERS (migration 0015 — the schema-design §8.6 recorded-only deferral is resolved; the subset is the population, `test_subsets.py` hand-computed parity) Update 2026-11-14 (v1.6.0): `wape` and the quantile-aware `pinball@τ` (migration 0030; a model that forecasts no τ stores NULL), coverage and common-rows Subsets (0031), the average-precision tie rule (0032) and `lift@`/`captured@`/`aucc`/`spearman` (0035) are all PL/pgSQL. The survival set (Uno's C, AUC(t), Brier(t), calibration) is a persisted diagnostic in `triage.survival_diagnostics` (0036), not an evaluation; audition keeps Harrell's C. `triage check metrics --experiment` on the DirtyDuck classification (`0494a5078c4a`, 6,912 values), regression_ranking (`396938287f6d`, 360) and survival (`35158ddb6d56`, 24) Experiments: exit 0 each, largest gap 2.21e-14 (`test_metric_audit.py`) |
| 0008 | featurizer replaces Collate | fulfilled | Pin `pyproject.toml:33` = `featurizer[parquet] @ …@v1.6.0` (stability release line, API frozen; 1.0.1 = the empty-primitive-list fix triage-pg surfaced 2026-08-07; 1.1.0 = the queryable feature manifest, additive; 1.3.0 = the correctness release — leak and row-order fixes, unread config keys become errors; 1.3.1 = window transformers emit nothing on an entity without a `temporal_ix`; 1.4.0 = `last_known` and parent ENUM vocabularies, additive; 1.5.0 = values move, names do not: a NULL category is a state in the sequence primitives, an interval window cuts at the as-of instant, and four aggregations now filter their interval columns; 1.6.0 = the Arrow path decodes COPY in bounded batches and runs the feature query once, output unchanged); `component/collate` gone; scale validated (`docs/featurizer-scale.md`), re-validated v0.4.1/v0.8.0; v0.9.x additive families reachable via passthrough (`docs/featurizer-passthrough-features.md`) |
| 0009 | Imputation split: fit-free vs fit-based (train-only) | fulfilled | `adapters/imputation.py` (+ `adapter_tests/test_imputation.py`); train-only stats persisted to `matrices.metadata`, reused by test via the train-matrix parent edge (`adapter_tests/test_matrix_assembler.py` property tests); categorical-encoding extension implemented (`cat_encodings`) |
| 0010 | problem_type ranking spine; survival-ready labels | **partial (by design)** | Discriminator + spine implemented; `labels.duration`/`event_observed` in migration 0001 (lines 203–204). **Gaps:** no survival train/eval path, no `c_index` anywhere (grep-verified); `metric_config` reaches `in_pg_evaluation.py` (incl. an unused `DEFAULT_REGRESSION_CONFIG`) but is not selectable from the experiment YAML → plan Phase 3 |
| 0011 | No standalone postmodeling module | fulfilled | Module removed (only a stale gitignored `component/postmodeling/__pycache__/` remains on disk — harmless debris, flagged for manual cleanup); importances persisted at train (`adapters/model.py`; β/odds via migration 0009) Update 2026-11-14 (v1.6.0): the deferred prototype identification is delivered (`triage postmodel prototypes` → `triage.prototypes`, migration 0037), with near-miss bands (`near_miss()`), the regression set (residuals, baseline wins, structure, abs-error and beats-baseline trees; 0033/0034), the allocation set (0035) and the survival set (0036). Every command reads `problem_type` through `src/triage/problem_types.py` and exits 2 on a type it does not read. Tests: `test_regression_diagnostics.py` 14, `test_baseline_compare.py` 11, `test_structure.py` 12, `test_allocation_metrics.py` 26, `test_survival_diagnostics.py` 15, `test_near_miss_prototypes.py` 20. Live on DirtyDuck: `postmodel residuals` (model 382), `baseline` (group 49), `survival --horizon 90` (model 413), `near-miss` and `prototypes` (model 285) exit 0, and each exits 2 on a model of the wrong type |
| 0012 | Headless-complete core; thin UIs later | fulfilled | CLI + SQL views complete; read dashboard (`dashboard/` + `frontend/`); write webapp shipped (ADR-0024). ADR status line was stale ("in progress") — corrected 2026-07-03 |
| 0013 | Artifact identity = derivation hash over the closure | fulfilled | `triage/derivation.py` (dual Merkle, `as_uuid`); `artifacts`/`artifact_inputs`/`run_artifacts` schema; `src/tests/test_derivation.py`, `test_artifacts.py` |
| 0014 | Source pins enter identity | fulfilled | `triage/sources.py` + `triage source` CLI; `run_source_pins`; unpinned-source volatile path; `src/tests/test_sources.py` |
| 0015 | DAG node granularity; stops at models | fulfilled | Cohort and labels: one artifact over the union of split dates in `adapters/{cohort,labels}.py` (the 2026-07-03 note). Features: one stored slice per (featurizer config, cohort query, as_of_date) in `adapters/feature_slices.py` (#105, 2026-11-28), with `adapter_tests/test_feature_slices.py`, `test_feature_slice_reuse.py`, `test_feature_slice_efficiency.py` and `test_feature_slice_legacy.py`. Target history: one stored slice per (history query, cohort query, as_of_date) in `adapters/history_slices.py` on the same core (#111, 2026-12-02), with `adapter_tests/test_history_slices.py`, the history case of `test_feature_slice_legacy.py` and the two-kind GC and reset cases in `test_gc.py` and `test_reset.py`; test matrix takes train matrix as parent; cross-run cache reuse in `adapter_tests/test_run_orchestration.py` |
| 0016 | Engine versions in identity; logical fallback | fulfilled | `derivation.engine_versions_for()`; `logical_id` + ENGINE-DRIFT warning; featurizer release version hashed into feature_group identity |
| 0017 | GC collects outputs, not history | fulfilled | `triage gc`/`triage archive` CLI; `artifacts.collect()` → storage-adapter deletion; RESTRICT FK hardening in migration 0001; `src/tests/test_gc.py` |
| 0018 | Retrain provenance on `runs` | fulfilled | Migration 0003 (`runs.purpose`, `runs.prediction_date`); `adapters/{retrain,forward}.py`; `adapter_tests/{test_retrain,test_forward}.py` |
| 0019 | psycopg3-native app code; SQLAlchemy only behind alembic | fulfilled | grep `sqlalchemy` under `src/triage` (excl. alembic zones): the only hits were two stale *docstrings* in `in_pg_evaluation.py` (`db_engine (sqlalchemy.engine.Engine)` on a function that takes a `ConnectionPool`) — corrected in this audit; no imports |
| 0020 | Grid×split loop stays serial | holding | No `multiprocessing` under `adapters/` (grep-verified). Re-confirmed against the upcoming monitoring workload: scheduled forward scores are single-model invocations, inherently serial — the deferral still holds |
| 0021 | Live progress: pg_notify → SSE + REST poll | fulfilled | `artifacts._notify_run_progress` emitted at artifact/run/eval transitions (`adapters/run.py:364,386,474`, `in_pg_evaluation.py`); SSE `dashboard/routes.py` `/api/runs/{id}/stream`; `runs.plan` (migration 0004) |
| 0022 | Experiment = the problem; runs are attempts | fulfilled | `adapters/run.py:168` `_problem_identity` / `:178` `experiment_hash_for` (hashes cohort+label+temporal+problem_type only); `adapter_tests/test_experiment_identity.py`; food DB re-seeded to one experiment (2026-06-26) |
| 0023 | Feature groups + four strategies | fulfilled | `adapters/feature_groups.py` (partition + all/leave-one-out/leave-one-in/all-combinations, capped); `adapter_tests/test_feature_groups.py`; fan-out into Runs under one Experiment |
| 0024 | Write webapp: registry POSTs + user-auth seam | fulfilled | `triage/registry.py`, `dashboard/auth.py` (`Principal`/`AuthBackend`/`TrustedHeaderAuth`), `dashboard/write_routes.py`; `dashboard_tests/test_write_api.py`; commits `b657b17f` (backend) / `e9310683` (frontend). Status line added 2026-07-03 |
| 0025 | Per-project DB routing — project switcher | fulfilled | `dashboard/project_routing.py` (`resolve_active_pool`/`pool_for_slug`/`project_dburl`); `dashboard_tests/test_project_routing.py`; live-proven across the 3 tutorial DBs (commit `76eb46fc`). Status line added 2026-07-03. Open refinement: full reload on switch (deep-link fix → plan Phase 2) |
| 0026 | Survival estimators + in-PG C-index | fulfilled (2026-08-07) | `catwalk/estimators/survival.py` (sksurv wrappers, `survival` extra); migration `0011_survival_c_index.py` — `triage.c_index` matches `concordance_index_censored` to 1e-9 on live chi311 data (C-index up to 0.79); survival baselines (KaplanMeier/NelsonAalen/MarginalHazard/SingleFeatureCox) added in v1.1.0 |
| 0027 | Monitoring: scheduled `triage score` + SQL views, no daemon | fulfilled (2026-08-07) | Migration `0012_monitoring_views.py` (`monitoring_score_drift` PSI+KS at scipy parity 1e-9, `monitoring_volume`, `monitoring_calibration`, `monitoring_outcome_tracking`); `triage score` CLI; EventBridge template; dashboard MonitoringView; live-smoked on chi311. Subset-guard + twin-model dedupe fixes in migration 0018 (2026-07-10) |
| 0028 | OIDC behind the AuthBackend seam | fulfilled (2026-08-07) | `dashboard/oidc.py` (`TRIAGE_AUTH=oidc`, 401-with-login_url for the SPA, logout); `dashboard_tests/test_oidc.py` — 9 stub-IdP tests, re-run green for this audit |
| 0029 | Cloud validation on triage-pg's own RDS + IAM, not shared egobytp | fulfilled (2026-08-07) | Self-contained footprint: `infra/terraform/{rds,iam,batch,ecr,endpoints,s3}.tf`; `token_provider` seam in `profiles/auth.py` (ADR-0004) unchanged, as the ADR requires. The validation it records ran 2026-07-19: live Batch E2E succeeded (20 models / 268,860 predictions / 120 evaluations into the `cloudtest` RDS), then the footprint was torn down (23 triage-only resources; no tfstate/tfplan tracked in git). The standing-posture question (shared RDS + SET ROLE) remains deliberately deferred per the ADR's own Consequences — that is conformance, not a gap |
| 0030 | Target-history path: two shapes, one leakage boundary | fulfilled (2026-08-07) | `adapters/target_history.py` (windowed-label lags `t + w ≤ as_of_date` + optional `history_query` raw series `knowledge_date < as_of_date`); reserved `_target_lag_*`/`_hist_*` columns excluded from features, encoding, and both imputation passes (`adapters/matrix.py`, `adapters/model.py`); consumed by `catwalk/baselines/timeseries.py`; leak boundaries tested in `adapter_tests/test_target_history.py` (7 tests) + `test_target_history_seam.py` (4) Amended by 0036 (2026-11-14): both shapes are placed by calendar offset; see the 0036 row |
| 0031 | SHAP scope (v1.7.0; was v1.6.0, v1.4.0, v1.3.0, v1.2.0): TreeSHAP-only, on demand, into `individual_importances` | holding (2026-08-07; re-checked 2026-10-23) | Scope-only ADR written 2026-08-07; deliberately no implementation yet (that is the v1.6.0 plan's job). Conformance today = the gate held: no SHAP code in the tree, `shap` not in `pyproject.toml`, no changes under `catwalk/` |
| 0032 | A separate, identity-neutral cohort for forward scoring (`cohort_config.forward_query`) | fulfilled (2026-10-23) | `_COHORT_IDENTITY_NEUTRAL_KEYS` strips the key in `_problem_identity` (`adapters/run.py`), so adding it keeps the `experiment_hash`; precedence `--cohort-query` → `forward_query` → training `query` in `adapters/forward.py`; `triage score` / `predictlist` take `--cohort-query PATH`, refused when missing, empty or without `{as_of_date}` (`cli.py`); the placeholder rule is enforced by `adapters/problem_config.py` (since v1.3.0, where `forward_query` is also the one extra key `cohort_config` accepts); `adapter_tests/test_forward_cohort.py` — 8 tests, re-run green |
| 0033 | Threshold metrics rank the full population; metrics count the labeled rows | fulfilled (2026-10-23) | Migration `0024_population_topk.py`: `triage.population_ranks` (left join to labels, same pin as `labeled_ranks`) under `precision_at_k`, `recall_at_k`, `compute_bias_metrics`, `model_threshold_curve`; `diagnostics/error_tree.py` compares population ranks with the population k; `evaluations.num_labeled_above_threshold`; rank-free metrics stay on `labeled_ranks`. `catwalk_tests/test_population_topk.py` — 28 tests (DSSG-reference parity, exact random-ranking std, tie-bound brute force, 0024 round trip and recompute), re-run green; `test_diagnostics.py::test_error_tree_cuts_at_the_population_rank`. Live: DirtyDuck 1,048 rows recomputed, 0 skipped, max diff from a DSSG reference 0; Chicago 311 + DonorsChoose (fully labeled) 0 of 416 rows moved; migration `0025_split_ranks_and_curve.py` moves `model_threshold_curve` onto `population_ranks` for one test date at the scored matrix's label horizon (v1.3.1), and `0026_scored_labels.py` gives the score histogram and predicted list the same label pin and horizon (v1.3.2) |
| 0034 | The leakage check tests as-of invariance by delete and rollback | fulfilled (2026-10-28) | `src/triage/diagnostics/leakage.py` + the `triage check` command group in `cli.py` (exit 0 no differences, 1 leakage, 2 could not run); relations read but not declared as Sources come from `explain (format json)` plans and are listed as not checked. `src/tests/test_leakage_check.py` — 27 tests, re-run green: the commit guard refuses any `COMMIT`, the module has no commit call, the featurizer tripwire, Source fingerprints equal before and after a run that found leaks, three planted leaks exit 1 (label window without an upper bound, cohort selected by future activity, late-arriving events named by feature column), an undeclared table exits 0 and is listed, a `SELECT`-only role exits 2. Live, re-run for this audit on DirtyDuck with `example/dirtyduck/experiment-guides.yaml` (7 as_of_dates; cohort, labels and features): exit 0 in 10.7 s. A variant of that config whose label window has no upper bound (planted, not committed) exits 1 with label differences on all 7 dates, and a variant without `temporal_ix` on the `inspections` entity (planted, not committed) exits 1 at 2016-10-01 with 9,829 feature rows moved across 18 inspection columns. Late-arriving data cannot be planted on DirtyDuck by config alone, because one date column is both its event and its knowledge date, so the synthetic test is the only evidence for that case |
| 0035 | Plots are a CLI surface over one query layer shared with the dashboard | fulfilled (2026-11-05) | `src/triage/diagnostics/readers.py` (no FastAPI import, asserted by a test) feeds the dashboard routes and `src/triage/plots/`; `triage plot` group in `cli.py` (8 commands; exit 0 written, 1 nothing to draw, 2 bad input or a database or file error). `test_readers.py` — 14 tests, `test_plots.py` — 25 (parity with the readers, byte-identical SVG, the series cap, `--feature`), `test_cli_plot.py` — 7, `dashboard_tests` unchanged through the move; 153 passed together. Live on DirtyDuck: the 15 reproduce commands in the guides exit 0, and `scripts/docs_figures.py` draws 14 worked figures through `triage.plots` |
| 0036 | Target history is placed on the calendar; interior gaps stop the matrix build unless filled | fulfilled (2026-11-14) | `adapters/target_history.py`: `pivot_series_to_history_columns(series, width, period, fill)` places slot `_hist_{width−k}` at `k × history_period` before the as_of_date, raises `HistoryPeriodMisaligned` on an off-grid row or one at or after the as_of_date, and returns the gap counts; the lag SQL ranks the Experiment's admissible label dates, with the `as_of_date + label_timespan <= cur.as_of_date` predicate unchanged. `history_period` (required with `history_query`) and `fill_missing_periods` (`zero` / `null`) are config keys with their errors in `analyze-config`; `history_layout: calendar` enters matrix identity only when history is attached. `HistoryGapsError` is raised before featurizer runs when a series has interior gaps, the key is unset and the grid holds a `requires_complete_calendar` class (`catwalk/baselines/timeseries.py`: five classes `abstain`, four `calendar_positions`). `triage check history` in `diagnostics/history_check.py`. Tests: `adapter_tests/test_target_history.py` 18, `test_history_check.py` 5, `catwalk_tests/test_timeseries_calendar.py` 10, `test_matrix_assembler.py::test_history_gaps_fail_the_build_unless_filled`, `test_run_orchestration.py::test_history_gaps_stop_the_run_before_any_model_is_fitted`. Live on DirtyDuck: `triage check history example/dirtyduck/experiment-regression.yaml` exit 0 (18,909 series, 0 gaps); a copy with the 1.5.0 sparse `history_query` exits 1 (14,320 of 14,537 series with gaps) and its `triage run` fails with `HistoryGapsError` (10,778 of 11,369 series) with no model fitted; the rewritten example runs to completion (60 models) |

## Contradiction found (1)

`docs/cloud-profile-spec.md` resolved-decision 3 states the inherited
`catwalk/storage.py` `Store` **"is retired"**, while the same document's
implementation note (2026-06-21) records that it was **not** retired —
`cli.py` (`Store.factory` config loading) and four test modules still imported it
(re-verified 2026-07-03). **Closed the same day** (plan Phase 2): the CLI config
loaders now read through `profiles.storage.storage_for_root` (preserving the cloud
`s3://` config path), `catwalk/storage.py` + `util/pandas.py` and their tests are
deleted, and the spec's §3 status note records the closure.

## Out-of-scope check

`.out-of-scope/deep-learning.md` is honored: no `torch`/`tensorflow`/`keras`
anywhere in `pyproject.toml` or `src/` (grep-verified 2026-07-03). Note for
Phase 3: `scikit-survival` (classical survival analysis) does **not** violate
this exclusion.

## Flags for the maintainer (decisions, not defects)

1. **Audition dual surface.** ~~Needs a call.~~ **CLOSED 2026-07-05 — retired**
   (maintainer decision, v1-release plan P1). `component/audition/` and
   `audition_tests/` are deleted; migration 0013 brings the SQL surface to full
   parity (`dist_from_best_case_next_time` + `avg/max_regret_next_time`, DSSG
   semantics) and `triage audition` / `triage leaderboard` are Rich-table CLI
   reads over the same views the dashboard uses (ADR-0012 headless parity; the
   8-rule catalog lives once in `in_pg_evaluation.AUDITION_RULES`). The original
   flag text: the inherited Python module (AuditionRunner, ~15 modules incl.
   `plotting.py` and a notebook) survived as a second audition surface,
   repointed at greenfield tables — accept-or-retire was the open question.
2. **Stale `component/postmodeling/__pycache__/`** on disk (gitignored, no
   sources). Deleting it is a one-liner left to the maintainer.
3. **ADR-0020 re-confirmed** for the monitoring track (serial is correct for
   single-model forward scores); no change needed.
4. **Planned ADRs 0026–0028** each pass the three-criteria bar (hard to
   reverse / surprising without context / real trade-off): 0026 survival
   (estimator library + C-index locus bind config surface and eval identity),
   0027 monitoring (no-daemon scheduling vs pg_cron vs a worker is a real
   architectural fork), 0028 OIDC (in-app flow vs proxy-injected identity).
   Each ADR will record its criteria check in its Context section.
   **CLOSED 2026-08-07**: all three were accepted, implemented, and now carry
   audited table rows above.

## Verification

- `just test` — full suite green after the audit's two hygiene edits (stale
  docstrings in `in_pg_evaluation.py`); count recorded in the plan's Phase 1
  checklist.
- `grep -L 'Status' docs/adr/00*.md` — empty: every ADR carries a status line.
- This document: 36 ADR rows (`grep -c '^| 00'`) — one per accepted ADR in
  `docs/adr/`; a count mismatch means an ADR landed without an audit row.
