/*
 * Typed API contract for the read dashboard.
 *
 * These types mirror the ACTUAL FastAPI responses in
 * src/triage/dashboard/routes.py (the §5 endpoints over the §3 SQL
 * views/functions of migration 0004). routes.py is the source of truth: the SPA
 * was first sketched against docs/read-dashboard-spec.md §5, then reconciled to
 * the shapes the API actually ships. Where the API returns a raw view row (bare
 * arrays, long-format metrics), the SPA reshapes client-side — those derived
 * shapes are marked `derived (client-side)`.
 *
 * Empty-state contract (routes.py `_empty`, spec §3.7): a panel whose source is
 * empty returns 200 with `{empty: true, reason, hint}` instead of an empty list,
 * so the SPA renders the state. Panels that can be empty are typed as
 * `<Rows> | EmptyState`.
 */

/** Mirrors the triage.problem_type DB enum (migration 0001, ADR-0010/0026). The previous
 * union predated survival and misspelled the regression modes — it type-checked only
 * because the values are rendered as opaque text. */
export type ProblemType = 'classification' | 'regression_ranking' | 'regression' | 'survival'
export type RunStatus = 'started' | 'building' | 'completed' | 'failed'
export type ArtifactStatus = 'building' | 'built' | 'collected' | 'failed'

/** Pipeline stage kinds used by run_progress + the NOTIFY payload (spec §4). */
export type StageKind = 'cohort' | 'labels' | 'matrices' | 'models' | 'evaluate'

/** Selector provenance for the model driving the model-scoped panels (§3.5). */
export type SelectionSource = 'audition' | 'leaderboard' | 'manual'

/** Run-state of the selected-model bar (§3.5), derived client-side from run status. */
export type SelectionState = 'pending' | 'provisional' | 'final'

/** Empty-state envelope shared by panels whose source may be empty (routes.py `_empty`, §3.7). */
export interface EmptyState {
  empty: true
  reason: string
  hint: string
}

/** Narrowing helper for the empty-state envelope. */
export function isEmpty(x: unknown): x is EmptyState {
  return typeof x === 'object' && x !== null && (x as { empty?: unknown }).empty === true
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs — rail list (triage.runs)                                    */
/* -------------------------------------------------------------------------- */

/** A row of triage.runs as returned by GET /runs (newest first). */
export interface RunListItem {
  run_id: string
  experiment_hash: string | null
  profile: string | null
  purpose: string | null
  status: RunStatus
  started_at: string // ISO-8601
  finished_at: string | null
  triage_version: string | null
  git_hash: string | null
  batch_job_id: string | null
  /* built vs reused artifact counts (present on /experiments/{hash} runs). A run with
   * n_built === 0 (and n_reused > 0) is a "replay" — it ran but rebuilt nothing. */
  n_built?: number
  n_reused?: number
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/summary — run_summary + per-split profiles (§3.1/§3.2)   */
/* -------------------------------------------------------------------------- */

/**
 * runs.plan denominators + temporal config (jsonb). Shape is open — routes.py
 * passes runs.plan through verbatim. The SPA reads `n_splits` (planned splits)
 * and the temporal window/frequency strings when present.
 */
/** The run's ATTEMPT at the problem (ADR-0022): the per-run feature/grid/imputation config
 *  recorded on runs.plan. The experiment row itself only carries the problem. */
export interface ExperimentAttempt {
  feature_config?: unknown
  grid_config?: Record<string, unknown> | null
  imputation_config?: unknown
}

export interface TemporalPlan {
  n_splits?: number | null
  label_timespan?: string | null
  history?: string | null
  /** per-run feature/grid/imputation config (ADR-0022). */
  attempt?: ExperimentAttempt | null
  [key: string]: unknown
}

/**
 * runs.experiment_config (jsonb) — the resolved experiment config. cohort/label
 * NAMES live here (NOT top-level on run_summary); the SPA reads
 * `cohort_name` / `label_name` from it. Open shape.
 */
export interface ExperimentConfig {
  cohort_name?: string | null
  label_name?: string | null
  [key: string]: unknown
}

/**
 * triage.run_summary — `select *`, so the column set follows migration 0004's
 * view. Typed permissively (everything optional/nullable) since routes.py does
 * not project a fixed list; the fields below are the ones the SPA reads.
 */
export interface RunSummary {
  run_id: string
  status: RunStatus
  profile?: string | null
  purpose?: string | null
  started_at: string
  finished_at?: string | null
  duration?: string | null // PG interval rendered as text, when the view exposes it
  problem_type?: ProblemType | null
  experiment_hash?: string | null
  /** Resolved config; cohort_name / label_name live in here (jsonb). */
  experiment_config?: ExperimentConfig | null
  /** runs.plan denominators + temporal config (jsonb). */
  plan?: TemporalPlan | null
  n_features?: number | null
  n_feature_groups?: number | null
  n_model_groups?: number | null
  n_models?: number | null
  estimator_types?: string[] | null
  random_seed?: number | null
  triage_version?: string | null
  git_hash?: string | null
  batch_job_id?: string | null
  /** runs.plan->engine_versions, incl. featurizer (e.g. {"featurizer":"v0.4.1"}). */
  engine_versions?: Record<string, string> | null
  // The view may expose more columns; the SPA only reads the ones above.
  [key: string]: unknown
}

/** triage.cohort_profile — entities per as_of_date (§3.2). */
export interface CohortProfilePoint {
  run_id: string
  as_of_date: string
  n_entities: number
}

/** triage.label_base_rate — positive rate per as_of_date (§3.2). */
export interface BaseRatePoint {
  run_id: string
  as_of_date: string
  label_timespan: string
  base_rate: number | null
  n_labeled: number
}

/**
 * GET /summary — composite of run_summary + cohort_profile + label_base_rate
 * (routes.py `run_summary`). NOTE the key is `label_base_rate` (not `base_rate`).
 */
export interface SummaryResponse {
  summary: RunSummary
  cohort_profile: CohortProfilePoint[]
  label_base_rate: BaseRatePoint[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/progress — run_progress (§3.3)                          */
/* -------------------------------------------------------------------------- */

/** triage.run_progress — one row per (kind, status) with a count. */
export interface RunProgressRow {
  run_id: string
  kind: string
  status: string
  n: number
}

/**
 * GET /progress — raw per-(kind,status) counts + the runs.plan denominators
 * (routes.py `run_progress`). The SPA folds these into per-stage done/current/
 * todo + N/M client-side (see deriveStages).
 */
export interface ProgressResponse {
  progress: RunProgressRow[]
  plan: TemporalPlan | null
}

/** Derived (client-side): one entry per pipeline stage for PipelineGraph. */
export interface StageProgress {
  kind: StageKind
  status: 'done' | 'current' | 'todo'
  /** Built count and planned denominator (N/M from runs.plan). */
  n: number
  m: number
  /** Optional headline detail. */
  detail?: string | null
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/derivation — {nodes, edges} (§3.6)                      */
/* -------------------------------------------------------------------------- */

export interface DerivationNode {
  artifact_id: string
  kind: string // cohort | labels | feature_group | matrix | model | source | ...
  status: ArtifactStatus | 'collected' | string
  built_by_run: string | null
  /** True when used by this run but built by a different run (cache hit, §3.6). */
  cache_hit: boolean
  /** Temporal split (train_end date) for matrix/model nodes; null for others. */
  split: string | null
  /** 'train' | 'test' for matrix nodes; null otherwise. */
  matrix_kind: string | null
}

export interface DerivationEdge {
  parent_id: string
  artifact_id: string
}

export interface DerivationResponse {
  nodes: DerivationNode[]
  edges: DerivationEdge[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/audition?metric=&parameter=&rule= — ranking+curves+pick */
/* -------------------------------------------------------------------------- */

/** triage.audition ranking row (one per model_group). */
export interface AuditionRankRow {
  run_id: string
  metric: string
  parameter: string
  model_group_id: number
  n_splits_evaluated: number
  avg_value: number | null
  stddev_value: number | null
  avg_distance_from_best: number
  max_regret: number
}

/** triage.audition_distances — a model_group's per-split distance row. */
export interface AuditionCurveRow {
  run_id: string
  model_group_id: number
  metric: string
  parameter: string
  as_of_date: string
  raw_value: number | null
  best_value: number | null
  dist_from_best_case: number | null
}

export interface AuditionData {
  empty?: false
  metric: string
  parameter: string
  rule: string
  ranking: AuditionRankRow[]
  curves: AuditionCurveRow[]
  /** model_group_id of the rule's pick (audition_pick), or null. */
  pick: number | null
  k: number // evaluated splits
  n: number | null // planned splits (runs.plan->n_splits), may be null
  provisional: boolean
}

export type AuditionResponse = AuditionData | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/bias?model_id= — bias_metrics (long format) | empty     */
/* -------------------------------------------------------------------------- */

/** triage.bias_metrics — long format: one row per (model, attribute, value, metric). */
export interface BiasMetricRow {
  model_id: number
  split_kind: string
  as_of_date: string
  parameter: string
  attribute_name: string
  attribute_value: string
  metric: string
  value: number | null
  ref_group_value: string | null
  disparity: number | null
  /** fairness threshold the SQL verdict used (migration 0014; null on pre-0014 rows). */
  tau: number | null
  /** disparity ∈ [tau, 1/tau] (null: count rows / no disparity / pre-0014 rows). */
  passes_fairness: boolean | null
}

/** The experiment config's bias_config block, echoed to the bias tab (wizard preseed). */
export interface BiasConfigEcho {
  intervention?: 'punitive' | 'assistive' | 'representation'
  tau?: number
  ref_groups?: Record<string, string>
  parameter?: string
}

/** GET /bias returns a bare array of long-format rows, OR the empty envelope. */
export type BiasResponse = BiasMetricRow[] | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/leaderboard — triage.leaderboard (bare row array)       */
/* -------------------------------------------------------------------------- */

/** triage.leaderboard — one row per (model, metric, parameter, as_of_date). */
export interface LeaderboardRow {
  run_id: string
  model_group_id: number
  model_type: string | null
  split_kind: string
  metric: string
  parameter: string
  as_of_date: string
  value: number | null
  value_expected: number | null
  value_std: number | null
  model_id: number
  train_end_time: string | null
}

/** GET /leaderboard returns a bare array (may be empty until the matview is REFRESHed). */
export type LeaderboardResponse = LeaderboardRow[]

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/evaluations?metric= — raw test-split evaluations        */
/* -------------------------------------------------------------------------- */

/** triage.evaluations (test split, run-scoped) — one row per model/metric/split. */
export interface EvaluationRow {
  run_id: string
  model_id: number
  model_group_id: number
  split_kind: string
  as_of_date: string
  metric: string
  parameter: string
  value: number | null
  num_labeled: number | null
  num_positive: number | null
}

/** GET /evaluations returns a bare array; the SPA builds overlay series client-side. */
export type EvaluationsResponse = EvaluationRow[]

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/predictions?model_id=&k= — prediction_ranks | empty     */
/* -------------------------------------------------------------------------- */

/** triage.prediction_ranks — one scored entity. */
export interface PredictionRankRow {
  model_id: number
  entity_id: string | number
  as_of_date: string
  split_kind: string
  score: number
  scored_at: string
  rank_abs: number
  rank_pct: number | null
}

/** GET /predictions returns a bare array of ranked rows, OR the empty envelope. */
export type PredictionsResponse = PredictionRankRow[] | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/source-pins — run pins + registry head (drift)          */
/* -------------------------------------------------------------------------- */

/** A source fingerprint (capture_fingerprint): an advisory {row_count, max_knowledge_date}
 *  jsonb object — NOT a string. Rendered via fmtFingerprint, never as a raw React child. */
export type Fingerprint =
  | { row_count?: number; max_knowledge_date?: string | null }
  | Record<string, unknown>
  | string
  | null

/** triage.run_source_pins — a pin frozen at this run's plan time. */
export interface RunSourcePin {
  run_id: string
  source_name: string
  version_label: string | null
  fingerprint: Fingerprint
}

/** triage.current_source_pins — the registry's current head per source. */
export interface CurrentSourcePin {
  source_name: string
  version_label: string | null
  registered_at: string | null
  fingerprint: Fingerprint
}

/** GET /source-pins — the run's frozen pins + the registry's current head. */
export interface SourcePinsResponse {
  run_pins: RunSourcePin[]
  current: CurrentSourcePin[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/selected-model — selected_model (§3.5)                  */
/* -------------------------------------------------------------------------- */

export interface SelectedModelData {
  empty?: false
  metric: string
  parameter: string
  rule: string
  /** Audition pick's model_group + its concrete model (bigint ids; no labels). */
  audition_group: number | null
  audition_model: number | null
  /** Leaderboard #1 model + its group. */
  leaderboard_group: number | null
  leaderboard_model: number | null
  diverges: boolean
}

export type SelectedModelResponse = SelectedModelData | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/models/{model_id} — feature_importances + per-split evals          */
/* -------------------------------------------------------------------------- */

/** triage.feature_importances — one feature's importance for a model. */
export interface FeatureImportanceRow {
  model_id: number
  feature: string
  feature_importance: number
  rank_abs: number | null
  rank_pct: number | null
  /** 'gini' (trees) | 'coef'/'abs_coef' (linear). null for pre-0009 rows. */
  importance_kind?: string | null
  /** signed coefficient β (linear models only). */
  signed_value?: number | null
  /** odds-ratio exp(β) (linear models only). */
  odds_ratio?: number | null
}

/** triage.evaluations row for a single model (long format, all splits). */
export interface ModelEvaluationRow {
  model_id: number
  split_kind: string
  as_of_date: string
  metric: string
  parameter: string
  value: number | null
  value_expected: number | null
  value_std: number | null
  num_labeled: number | null
  num_positive: number | null
}

export interface ModelDetailResponse {
  model_id: number
  feature_importances: FeatureImportanceRow[]
  evaluations: ModelEvaluationRow[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/runs/{id}/stream — SSE delta payload (spec §4)                    */
/* -------------------------------------------------------------------------- */

/** Stable NOTIFY/SSE payload contract (spec §4). */
export interface ProgressDelta {
  run_id: string
  kind:
    | 'cohort'
    | 'labels'
    | 'feature_group'
    | 'target_history'
    | 'matrix'
    | 'model'
    | 'evaluation'
    | 'run'
  status: 'building' | 'built' | 'failed' | 'completed'
}

/* ========================================================================== */
/* EXPERIMENT-SCOPED contract (rework — dashboard-api-contract.md §"Experiment-*) */
/* ========================================================================== */

/* -------------------------------------------------------------------------- */
/* GET /api/experiments — experiment_summary rows                             */
/* GET /api/experiments/{hash} — summary + config + runs                      */
/* -------------------------------------------------------------------------- */

/** The observation regime — who gets a label and why (migration 0019). Orthogonal to
 * problem_type and identity-neutral (tagging an existing config never forks its hash). */
export type TaskFraming = 'early_warning' | 'resource_prioritization' | 'visit_level'

/** triage.experiment_summary — one row per experiment (the rail/list shape). */
export interface ExperimentSummary {
  experiment_hash: string
  name: string | null
  description: string | null
  author: string | null
  problem_type: ProblemType | null
  task_framing: TaskFraming | null
  created_at: string | null
  n_runs: number
  last_started_at: string | null
  last_status: RunStatus | null
  /** runs.plan rollup of the latest run (n_splits, label_timespan, …). */
  last_plan: TemporalPlan | null
  /* actuals (migration 0006) — the *built* shape, independent of runs.plan. */
  n_model_groups: number
  n_models: number
  n_splits: number
  n_features: number | null
  base_rate: number | null
  cohort_size: number | null
}

/** Models the experiment's runs built vs reused from another run's cache (the Q1 mechanism). */
export interface ModelReuse {
  built: number
  reused: number
}

/**
 * Cross-experiment artifact sharing. Of the artifacts this experiment's runs touched,
 * how many were actually built by a DIFFERENT experiment's run. n_foreign === n_total
 * means this experiment rebuilt nothing — it duplicates whatever it borrowed from
 * (`shared_with_name`, the dominant lender, e.g. the same config under a stale hash).
 */
export interface ArtifactSharing {
  n_total: number
  n_foreign: number
  n_shared: number
  shared_with_hash: string | null
  shared_with_name: string | null
}

/** GET /experiments/{hash} — the experiment header detail. */
export interface ExperimentDetailResponse {
  summary: ExperimentSummary
  /** experiments.config jsonb (open shape; name/description stripped from hash). */
  config: ExperimentConfig | null
  /** Sibling runs for this experiment, newest first. */
  runs: RunListItem[]
  model_reuse: ModelReuse
  artifact_sharing: ArtifactSharing
}

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/audition — ranking + curves + 8 strategies      */
/* -------------------------------------------------------------------------- */

/** experiment_audition ranking row (one per model_group, experiment-scoped). */
export interface ExpAuditionRankRow {
  experiment_hash: string
  metric: string
  parameter: string
  model_group_id: number
  n_splits_evaluated: number
  avg_value: number | null
  stddev_value: number | null
  avg_distance_from_best: number
  max_regret: number
  /** share of the labeled rows the group scored (migration 0031); null when unknown. */
  coverage?: number | null
}

/** experiment_audition_distances — a model_group's per-split distance row. */
export interface ExpAuditionCurveRow {
  experiment_hash: string
  model_group_id: number
  metric: string
  parameter: string
  as_of_date: string
  raw_value: number | null
  best_value: number | null
  dist_from_best_case: number | null
}

/** One (rule → picked model_group) entry; all 8 rules are returned. */
export interface AuditionStrategy {
  rule: string
  model_group_id: number | null
}

export interface ExpAuditionData {
  empty?: false
  metric: string
  parameter: string
  rule: string
  /** The Subset the groups were compared on; '' = everyone, each group on its own rows. */
  subset_hash?: string
  ranking: ExpAuditionRankRow[]
  curves: ExpAuditionCurveRow[]
  /** model_group_id of the active rule's pick (audition_pick_exp), or null. */
  pick: number | null
  k: number // evaluated splits
  n: number | null // planned splits (any run's plan->n_splits), may be null
  provisional: boolean
  /** The 8 selection rules, each with its picked model_group_id. */
  strategies: AuditionStrategy[]
}

export type ExpAuditionResponse = ExpAuditionData | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/bias?model_id= — bias_metrics (long format)      */
/* -------------------------------------------------------------------------- */

/** GET /experiments/{hash}/bias — bare array of long-format rows, OR empty. */
export type ExpBiasResponse = BiasMetricRow[] | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/leaderboard — triage.leaderboard rows           */
/* -------------------------------------------------------------------------- */

/** triage.leaderboard row scoped to an experiment_hash (same columns as 0004). */
export interface ExpLeaderboardRow {
  experiment_hash: string
  model_group_id: number
  model_type: string | null
  split_kind: string
  metric: string
  parameter: string
  as_of_date: string
  value: number | null
  value_expected: number | null
  value_std: number | null
  model_id: number
  train_end_time: string | null
}

export type ExpLeaderboardResponse = ExpLeaderboardRow[]

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/evaluations?metric= — test-split evals          */
/* -------------------------------------------------------------------------- */

/** Experiment-scoped evaluation row (test split, via evaluations ⋈ models ⋈ runs). */
export interface ExpEvaluationRow {
  experiment_hash: string
  model_id: number
  model_group_id: number
  split_kind: string
  as_of_date: string
  metric: string
  parameter: string
  value: number | null
  num_labeled: number | null
  num_positive: number | null
}

export type ExpEvaluationsResponse = ExpEvaluationRow[]

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/model-groups — model_group_summary rows          */
/* -------------------------------------------------------------------------- */

/** triage.model_group_summary — one row per (experiment_hash, model_group_id). */
export interface ModelGroupSummaryRow {
  experiment_hash: string
  model_group_id: number
  model_group_hash: string | null
  model_type: string | null
  hyperparameters: Record<string, unknown> | null
  feature_list: string[] | null
  n_models: number
  first_train_end: string | null
  last_train_end: string | null
  /** mean share of the labeled rows the group's models scored (migration 0031), and the
   *  lowest. A baseline with no history to forecast from abstains on a row. */
  coverage?: number | null
  min_coverage?: number | null
}

export type ModelGroupsResponse = ModelGroupSummaryRow[]

/** True when groups' coverage spans more than one percentage point: they were evaluated on
 *  different rows (the CLI's `--common-rows` compares them on equal rows). */
export function coverageDiffers(values: (number | null | undefined)[]): boolean {
  const defined = values.filter((v): v is number => v != null)
  return defined.length > 0 && Math.max(...defined) - Math.min(...defined) > 0.01
}

/* -------------------------------------------------------------------------- */
/* GET /api/experiments/{hash}/selected-model — selected_model_exp              */
/* -------------------------------------------------------------------------- */

export interface ExpSelectedModelData {
  empty?: false
  metric: string
  parameter: string
  rule: string
  audition_group: number | null
  audition_model: number | null
  leaderboard_group: number | null
  leaderboard_model: number | null
  diverges: boolean
}

export type ExpSelectedModelResponse = ExpSelectedModelData | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/model-groups/{id} — group detail (summary + models + over-time)     */
/* -------------------------------------------------------------------------- */

export interface ModelGroupModelRow {
  model_id: number
  train_end_time: string | null
  run_id: string
  training_label_timespan: string | null
  /** test/evaluation period (min test as_of_date) — the period the model is scored on. */
  test_as_of: string | null
  /** wall-clock fit time (migration 0016); null on pre-0016 / cache-reclaimed models. */
  train_duration_ms: number | null
}

/** triage.audition aggregates for one group (migration 0013) — experiment-scoped. */
export interface GroupAuditionRow {
  metric: string
  parameter: string
  n_splits_evaluated: number
  avg_value: number | null
  stddev_value: number | null
  avg_distance_from_best: number | null
  max_regret: number | null
  avg_regret_next_time: number | null
  max_regret_next_time: number | null
}

export interface ModelGroupDetailResponse {
  summary: ModelGroupSummaryRow
  /** The type the group's models (in the experiment scope) were trained for; null when
   *  they span several types or none is in scope. The recurrence panel's kinds follow it. */
  problem_type: ProblemType | null
  models: ModelGroupModelRow[]
  /** evals for this group's models (long format, for metric-over-time). */
  metric_over_time: ExpEvaluationRow[]
  /** same shape as the experiment evaluations table (test split). */
  per_split: ExpEvaluationRow[]
  /** group-level avg ± σ / regret per metric (empty without an experiment scope). */
  audition: GroupAuditionRow[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/models/{id} — feature importances + evals (+ model_group_id)        */
/* -------------------------------------------------------------------------- */

/** triage.evaluations_windowed (migration 0010) — one rollup row per metric. */
export interface WindowedEvalRow {
  metric: string
  parameter: string
  n_as_of_dates: number
  window_start: string
  window_end: string
  value_mean: number | null
  value_min: number | null
  value_max: number | null
  value_stddev: number | null
  num_labeled_total: number | null
}

export interface ModelCardResponse {
  model_id: number
  model_group_id: number | null
  /** The experiment's problem type (classification when the model has no run lineage): the
   *  model card shows the panels that apply to it. */
  problem_type: ProblemType
  feature_importances: FeatureImportanceRow[]
  evaluations: ModelEvaluationRow[]
  /** per-metric rollup over the model's test window (evaluations_windowed). */
  windowed: WindowedEvalRow[]
}

/** GET /api/models/{id}/calibration — reliability deciles (migration 0029). Tied scores
 *  share a decile, so a decile a block of ties covers is absent. `realized_rate` is null
 *  unless the model is a classifier; `lift` is null when the population's mean outcome is 0. */
export interface CalibrationDecile {
  decile: number
  n: number
  avg_score: number | null
  mean_outcome: number | null
  lift: number | null
  realized_rate: number | null
  n_distinct_scores: number
}
/** The largest block of tied scores on the calibrated date (`triage.score_ties`). */
export interface ScoreTies {
  n: number
  n_distinct: number
  largest_tie_n: number | null
  largest_tie_score: number | null
  largest_tie_share: number | null
}
export type CalibrationResponse =
  | {
      as_of_date: string
      label_timespan: string
      problem_type: ProblemType
      bins: number
      deciles: CalibrationDecile[]
      ties: ScoreTies | null
    }
  | EmptyState

/** The two crosstab rankings the route serves (`?stat=`): the ratio of means, ranked by
 *  |log ratio|, or the nonzero rates, ranked by |selected − rest|. */
export type CrosstabStat = 'mean' | 'nonzero_rate'

/** What the selected rows are compared with (`?comparison=`, migration 0037): every row below
 *  the cut, or the near miss — the next k rows. `rest_value` holds the comparison's value. */
export type CrosstabComparison = 'rest' | 'near_miss'

/** GET /api/models/{id}/crosstabs — top distinguishing features (triage postmodel).
 *  With `?stat=nonzero_rate`, `selected_value`/`rest_value` are the shares of the list
 *  and of the rest with a nonzero value (0..1). */
export interface CrosstabRow {
  as_of_date: string
  parameter: string
  feature: string
  selected_value: number | null
  rest_value: number | null
  ratio: number | null
}
export type CrosstabsResponse = CrosstabRow[] | EmptyState

/** The error-tree leaf kinds. fp / fn / confusion are a top-k cut's (migration 0027 added
 *  confusion: TP/FP/FN/TN over all labeled rows); a survival model's trees at a horizon are
 *  these kinds too, at parameter `<cut>|horizon=<H>`. abs_error and beats_baseline are a
 *  regression model's (migration 0034): where |error| is large, and where the model is
 *  closer than its baseline. */
export type ErrorKind = 'fp' | 'fn' | 'confusion' | 'abs_error' | 'beats_baseline'

/** A regression leaf's own numbers (`leaf_stats`). abs_error: n, mean_abs_error, bias,
 *  share_of_abs_error, mean_outcome, population_mae. beats_baseline: train_n,
 *  train_win_share, test_n, test_win_share, mean_gain, total_gain. */
export type LeafStats = Record<string, number | null>

/** GET /api/models/{id}/error-rules — the error-tree rules (triage postmodel). */
export interface ErrorRuleRow {
  as_of_date: string
  parameter: string
  error_kind: ErrorKind
  rule: string
  n_matched: number
  n_errors: number
  error_rate: number
  depth: number
  /** {tp, fp} on fp leaves, {fn, tn} on fn leaves, all four on confusion leaves; null before 0027. */
  class_counts: Record<string, number> | null
  /** Sorted feature+op pairs without thresholds, e.g. "age>|visits<="; null before 0027. */
  signature: string | null
  /** The population error rate of this leaf's kind at its date and cut: fp = fp/(tp+fp)
   *  (1 − precision@k), fn = fn/(fn+tn), confusion = (fp+fn)/labeled. Null on a train
   *  leaf, or when the model has no test predictions at the date. An abs_error leaf's
   *  error_rate is its mean |e| over the population MAE, so its reference is 1; a
   *  beats_baseline leaf's is the share of the training rows where the model is not closer. */
  reference_error_rate: number | null
  /** A regression leaf's own numbers; null on the classification kinds. */
  leaf_stats?: LeafStats | null
}
export type ErrorRulesResponse = ErrorRuleRow[] | EmptyState

/** GET /api/models/{id}/error-rules?suspicious=true — triage.error_rules_suspicious. */
export interface SuspiciousRuleRow {
  split_kind: string
  as_of_date: string
  parameter: string
  error_kind: 'fp' | 'confusion' | 'abs_error'
  rule_id: number
  rule: string
  n_matched: number
  n_errors: number
  error_rate: number
  tp_share: number | null
  class_counts: Record<string, number> | null
  signature: string | null
  precision_at_k: number | null
  /** (1 − error_rate) / precision@ at the same date and cut; null when that cut was not
   *  evaluated. An abs_error leaf's lift is the population MAE over its own. */
  lift: number | null
  /** An abs_error leaf's mean |e| and the date's population MAE; null on the other kinds. */
  mean_abs_error?: number | null
  population_mae?: number | null
  /** The population error rate of the leaf's kind at its date and cut (see ErrorRuleRow). */
  reference_error_rate: number | null
}

/** GET /api/model-groups/{id}/error-recurrence — triage.error_rule_recurrence. */
export interface ErrorRecurrenceRow {
  signature: string
  n_dates: number
  n_dates_total: number
  mean_error_rate: number
  mean_support: number
  example_rule: string
}
export type ErrorRecurrenceResponse =
  | {
      model_group_id: number
      parameter: string
      error_kind: ErrorKind
      /** The cuts this group's error trees were fitted at, most recently analysed first. */
      parameters: string[]
      rules: ErrorRecurrenceRow[]
    }
  | EmptyState

/** GET /api/models/{a}/overlap/{b} — top-k list overlap (migration 0016). */
export interface ListOverlapRow {
  as_of_date: string
  k_a: number
  k_b: number
  n_intersection: number
  jaccard: number | null
  rank_corr: number | null
}

/* -------------------------------------------------------------------------- */
/* GET /api/models/{id}/curve — the Rayid threshold curve                       */
/* -------------------------------------------------------------------------- */

/** One point on triage.model_threshold_curve (cumulative TP/FP by rank). */
export interface ThresholdCurvePoint {
  k: number
  pct: number
  prec: number | null
  rec: number | null
  tp: number
  fp: number
  fn: number
  tn: number
  /** Labeled positives ÷ labeled rows of the population (the subset, when one is given);
   *  the same on every point. Null when the population has no labeled row. */
  base_rate: number | null
}

export type ModelCurveResponse = ThresholdCurvePoint[]

/** GET /api/model-groups/{id}/curves — one thinned curve per (model, test date). */
export interface GroupCurveSeries {
  model_id: number
  as_of_date: string
  /** The population's base rate (the subset's, when one is given). */
  base_rate: number | null
  /** The population's scored rows: the curve's last k. */
  population: number
  /** The curve rows, thinned (`?points=`) and ordered by k. */
  points: ThresholdCurvePoint[]
}
/** Series in date order, then model; the envelope when the group has no test curve. */
export type ModelGroupCurvesResponse = GroupCurveSeries[] | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/models/{id}/histogram — score histogram                             */
/* -------------------------------------------------------------------------- */

/** One score-histogram bin (migration 0029): [0, 1] bins for a classifier, the model's own
 *  score range otherwise. `n_pos` is null unless the model is a classifier; `mean_outcome`
 *  averages the bin's labeled rows. `n_event` and `n_censored` count a survival model's rows
 *  with an observed event and its censored rows (migration 0036); null for the other types. */
export interface HistogramBin {
  bin: number
  lo: number
  hi: number
  n: number
  n_pos: number | null
  mean_outcome: number | null
  n_event?: number | null
  n_censored?: number | null
}

export type ModelHistogramResponse = HistogramBin[]

/* -------------------------------------------------------------------------- */
/* GET /api/models/{id}/predictions?k= — top-k predictions ⋈ labels             */
/* -------------------------------------------------------------------------- */

/** triage.prediction_ranks ⋈ labels — one scored entity with its outcome. */
export interface PredictionRow {
  entity_id: string | number
  as_of_date: string
  score: number
  rank_abs: number
  rank_pct: number | null
  outcome: number | null
}

/** A page of ranked predictions + the full count (migration 0006: limit/offset paging). */
export interface PredictionsPage {
  rows: PredictionRow[]
  total: number
}

export type ModelPredictionsResponse = PredictionsPage | EmptyState

/* -------------------------------------------------------------------------- */
/* GET /api/metrics — the metric catalog (for SPA selectors)                    */
/* -------------------------------------------------------------------------- */

export interface MetricCatalogRow {
  metric: string
  parameter: string
  higher_is_better: boolean
}

export type MetricsResponse = MetricCatalogRow[]

/* -------------------------------------------------------------------------- */
/* GET /api/ontology — per-project data profile (sources + volumes)             */
/* -------------------------------------------------------------------------- */

export interface OntologySourceRow {
  source_name: string
  relation: string
  knowledge_date_column: string | null
  description: string | null
  /** 'entity' | 'event' | null (migration 0006): which source is the entity grain. */
  role: string | null
  /** the categorical column volume is broken out by, e.g. facility_type (migration 0009). */
  type_column?: string | null
}

/** One bucket of a source's volume-over-time series. */
export interface VolumePoint {
  period: string
  n: number
}

/** triage.source_profile — total rows + knowledge-date range + distinct entities. */
export interface SourceProfile {
  total_rows: number
  first_date: string | null
  last_date: string | null
  n_distinct_entities: number | null
}

/** One (period, type, count) point for the per-type volume series. */
export interface TypeVolumePoint {
  period: string | null
  type_value: string | null
  n: number
}

export interface OntologyResponse {
  sources: OntologySourceRow[]
  /** source_name → its volume-over-time series. */
  volumes: Record<string, VolumePoint[]>
  /** source_name → volume broken out by the source's type_column (entities/events). */
  volumes_by_type?: Record<string, TypeVolumePoint[]>
  /** source_name → its profile stats (migration 0006). */
  profile: Record<string, SourceProfile>
}

/* -------------------------------------------------------------------------- */
/* GET /api/entities/{id} — full entity profile (attributes + histories)        */
/* -------------------------------------------------------------------------- */

/** triage.entity_score_history — one (model_group, as_of_date) trajectory point. */
export interface EntityScorePoint {
  model_group_id: number
  model_id: number
  experiment_hash: string
  as_of_date: string
  score: number
  rank_abs: number
  rank_pct: number | null
  model_type: string | null
  hyperparameters: Record<string, unknown> | null
  train_end_time: string | null
}

/** triage.entity_label_history — outcome over time for the entity (scoped to the
 * opened experiment when one is passed; migration 0018). Survival labels carry
 * duration/event_observed with a NULL outcome (ADR-0010). */
export interface EntityLabelPoint {
  as_of_date: string
  label_timespan: string
  outcome: number | null
  duration?: number | null
  event_observed?: boolean | null
}

/** GET /entities/{id} — the entity-grain attributes + label + score histories. */
export interface EntityProfileResponse {
  entity_id: number
  /** The entity-grain source row as jsonb (role='entity'); null when none resolves. */
  attributes: Record<string, unknown> | null
  label_history: EntityLabelPoint[]
  score_history: EntityScorePoint[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/status — triage status (pins, engine versions, GC, run counts)      */
/* -------------------------------------------------------------------------- */

/** One GC/artifact-status rollup row (artifacts grouped by kind × status). */
export interface ArtifactStatusRow {
  kind: string
  status: string
  n: number
}

/** Live DB health from the pg catalogs (migration-free; proves reachability + headroom). */
export interface DbHealth {
  server_version: string
  db_size: string
  connections: number
  max_connections: number
  max_parallel_workers: number
  uptime: string
  reachable: boolean
}

/** How/where the latest run executed (local in-process vs cloud AWS Batch). */
export interface ExecutionInfo {
  profile: string | null
  purpose: string | null
  status: RunStatus | null
  started_at: string | null
  finished_at: string | null
  duration_s: number | null
  triage_version: string | null
  git_hash: string | null
  batch_job_id: string | null
}

/** Compute telemetry stamped into runs.plan (null for runs predating the telemetry). */
export interface ComputeInfo {
  cpu_count: number | null
  profile: string | null
}

/** A source's frozen run-pin vs the registry's current head (drift = they differ). */
export interface SourceDriftRow {
  source_name: string
  run_version: string | null
  head_version: string | null
  drift: boolean
}

/** A distinct artifact storage directory (parent of the matrices/.parquet, models/.joblib). */
export interface ArtifactPathRow {
  kind: string
  dir: string
  n: number
}

/** One experiment row for the status overview. */
export interface StatusExperimentRow {
  experiment_hash: string
  name: string | null
  n_runs: number
  n_models: number | null
  last_status: RunStatus | null
  last_started_at: string | null
}

export interface StatusResponse {
  sources: CurrentSourcePin[]
  engine_versions: Record<string, string> | null
  gc: ArtifactStatusRow[]
  /** run counts by status (e.g. {completed: 3, failed: 1}). */
  runs: Record<string, number>
  /** experiments overview (not just runs). */
  experiments?: StatusExperimentRow[]
  /** where artifacts land on disk/S3 (parent dirs of matrices/models). */
  artifact_paths?: ArtifactPathRow[]
  db: DbHealth
  execution: ExecutionInfo
  compute: ComputeInfo | null
  source_drift: SourceDriftRow[]
}

/* -------------------------------------------------------------------------- */
/* GET /api/derivation — project-wide derivation graph (shared nodes)           */
/* -------------------------------------------------------------------------- */

export interface ProjectDerivationNode {
  artifact_id: string
  kind: string
  status: string
  built_by_run: string | null
  n_experiments: number
  n_runs: number
  /** Temporal split (train_end date) for matrix/model nodes; null for others. */
  split: string | null
  /** 'train' | 'test' for matrix nodes; null otherwise. */
  matrix_kind: string | null
}

export interface ProjectDerivationEdge {
  parent_id: string
  artifact_id: string
}

export interface ProjectDerivationResponse {
  nodes: ProjectDerivationNode[]
  edges: ProjectDerivationEdge[]
}

/* -------------------------- write surface (ADR-0024) ---------------------- */
// Shapes mirror src/triage/dashboard/write_routes.py + triage/registry.py. The write routes
// return raw registry rows; UUID/timestamp fields arrive as strings over JSON.

export type MemberRole = 'owner' | 'contributor' | 'viewer'
export type Profile = 'local' | 'cloud'

/** GET /api/me — the resolved caller identity (the auth seam). `auth_mode` tells the SPA
 *  which backend resolved it: logout only exists under 'oidc' (ADR-0028). */
export interface Principal {
  user_id: string
  email: string
  display_name: string | null
  is_admin: boolean
  auth_mode?: 'trusted' | 'oidc'
}

/** A registry.projects row. `database_ready` is present on POST /api/projects responses only:
 *  the webapp creates the registry ROW; database provisioning is `triage project create` (CLI). */
export interface Project {
  project_id: string
  slug: string
  display_name: string
  database_name: string
  status: 'active' | 'archived' | 'dropped'
  created_at: string
  archived_at: string | null
  database_ready?: boolean
}

/** A registry.project_members row joined to the user. */
export interface Member {
  project_id: string
  user_id: string
  role: MemberRole
  added_at: string
  email: string
  display_name: string | null
}

/** A registry.submissions row (the append-only audit trail), joined to project + user. */
export interface Submission {
  submission_id: string
  project_id: string
  project_slug: string
  submitted_by: string | null
  submitted_by_email: string | null
  experiment_hash: string | null
  profile: Profile
  batch_job_id: string | null
  submitted_at: string
}

/* ------------------------------ monitoring (ADR-0027) ---------------------- */

/** A triage.monitoring_volume row — the scoring heartbeat. */
export interface MonitoringVolumeRow {
  model_group_id: number
  model_id: number
  split_kind: string
  scored_on: string
  n_predictions: number
  n_entities: number
  first_as_of_date: string
  last_as_of_date: string
}

/** triage.monitoring_score_drift(...) — PSI + KS between two scored_at windows. */
export interface MonitoringDrift {
  psi: number | null
  ks: number | null
  n_reference: number
  n_window: number
}

/** A triage.monitoring_outcome_tracking row — realized metrics over time. */
export interface MonitoringOutcomeRow {
  model_group_id: number
  model_id: number
  purpose: string | null
  split_kind: string
  as_of_date: string
  metric: string
  parameter: string
  value: number | null
  num_labeled: number | null
  computed_at: string
}

/** POST /api/validate-config — the core's dry-run verdict (nothing persisted, nothing run). */
export interface ValidateConfigResult {
  valid: boolean
  experiment_hash: string | null
  problem_type: string | null
  n_splits: number | null
  /** Grid size per split, PER RUN — total fits are n_models × n_splits × n_runs. */
  n_models: number | null
  n_feature_groups: number | null
  /**
   * Runs the experiment fans out into (ADR-0023) — one per feature subset. Distinct from
   * `n_feature_groups`: 2 groups swept ['all', 'leave-one-out'] is 2 groups but 3 runs.
   * Null when feature_config cannot be planned — "not known", not "zero".
   */
  n_runs: number | null
  errors: { path: string; message: string }[]
  warnings: string[]
}

/** GET /api/example-configs — a committed example greenfield config, for the picker. */
export interface ExampleConfig {
  name: string
  dataset: string
  filename: string
  description: string
  content: string
}

/** POST /api/submissions response: the audit row + a run/Batch summary. */
export interface SubmissionResult {
  submission: Submission
  result: {
    experiment_hash?: string
    problem_type?: string
    num_runs?: number
    num_models?: number
    num_predictions?: number
    num_evaluations?: number
    batch_job_id?: string | null
    config_uri?: string | null
    status?: string
  }
}

/** One matrix (train or validation) inside a temporal split — ISO date strings. */
export interface TemporalMatrixBlock {
  first_as_of: string
  last_as_of: string
  /** last as-of date + the label timespan (the outcome-lookahead horizon). */
  label_end: string
  as_of_dates: string[]
  label_timespan: string
  n_as_of: number
}

/** One train/validation split of a temporal_config (POST /api/temporal-viz). */
export interface TemporalSplit {
  train: TemporalMatrixBlock
  validation: TemporalMatrixBlock
  feature_start: string
}

export interface TemporalVizResult {
  splits: TemporalSplit[]
}

/* -------------------------------------------------------------------------- */
/* The postmodel panels per problem type (routes.py, plan Phase 13). Each route  */
/* wraps a triage.diagnostics reader; a wrong problem type answers 422 whose     */
/* detail names the command that applies, an empty source the EmptyState.        */
/* -------------------------------------------------------------------------- */

/** GET /api/models/{id}/residuals — one row per test date (regression_residual_summary).
 *  `bias` is the mean of forecast − outcome; `coverage_point` the share of rows with
 *  outcome ≤ forecast; `mode_share` the share of rows forecast the most frequent value. */
export interface ResidualDateRow {
  as_of_date: string
  n: number
  sum_outcome: number | null
  mae: number | null
  rmse: number | null
  wape: number | null
  bias: number | null
  top100_error_share: number | null
  top1000_error_share: number | null
  top1pct_error_share: number | null
  negative_share: number | null
  n_distinct_scores: number
  mode_score: number | null
  mode_share: number | null
  min_score: number | null
  max_score: number | null
  coverage_point: number | null
}
export type ResidualsResponse = ResidualDateRow[] | EmptyState

/** The history segment cuts of /residuals/segments (besides `subset:NAME`). */
export type ResidualCut = 'band' | 'sbc' | 'cold-start'

/** GET /api/models/{id}/residuals/segments — errors per segment; `as_of_date` is null on a
 *  row pooled over the test dates. */
export interface ResidualSegmentRow {
  as_of_date: string | null
  segment: string
  segment_order: number
  n: number
  entities: number
  sum_outcome: number | null
  sum_forecast: number | null
  mae: number | null
  wape: number | null
  bias: number | null
  share_of_abs_error: number | null
}
export type ResidualSegmentsResponse = ResidualSegmentRow[] | EmptyState

/** GET /api/models/{id}/forecast-actual — labeled (forecast, outcome) pairs, at most `cap`. */
export interface ForecastActualPair {
  entity_id: number
  as_of_date: string
  forecast: number
  outcome: number
}
export type ForecastActualResponse =
  | { n_total: number; sampled: boolean; pairs: ForecastActualPair[] }
  | EmptyState

/** One segment of the model-against-baseline table (baseline_compare.segment_table). */
export interface BaselineSegmentRow {
  cut: string
  segment: string
  segment_order: number
  n: number
  entities: number
  sum_outcome: number
  mae_m: number | null
  mae_b: number | null
  wape_m: number | null
  wape_b: number | null
  bias_m: number | null
  bias_b: number | null
  model_wins: boolean
  closer_share: number | null
  excess_abs_error: number
  /** The segment's share of its cut's excess error where the model loses; null where it wins. */
  excess_share: number | null
  subset_hash?: string
}

/** GET /api/models/{id}/baseline — the model's group against a baseline group on the rows
 *  both scored (baseline_compare.Comparison). `chance` and `out_of_time` are null with
 *  fewer than two shared test dates. */
export interface BaselineComparison {
  experiment_hash: string
  model_group_id: number
  baseline_group_id: number
  /** True when the route picked the baseline (lowest MAE on the shared rows). */
  baseline_chosen: boolean
  dates: string[]
  n_rows: number
  segments: BaselineSegmentRow[]
  segment_win_share: number | null
  entities: {
    level: string
    n: number
    won_share: number | null
    tie_share: number | null
    outcome_share_won: number | null
    median_error_ratio: number | null
  }
  chance: {
    n_entities: number
    n_dates: number
    chi_square: number | null
    dof: number
    p_value: number | null
    p_win_last: number
    n_won_all_earlier: number
    p_win_last_given_all_earlier: number | null
  } | null
  out_of_time: {
    last_date: string
    n_leaders: number
    n_rows: number
    mae_m: number | null
    mae_b: number | null
  } | null
}
export type BaselineResponse = BaselineComparison | EmptyState

/** GET /api/models/{id}/structure — the fitted estimator's checks (structure.model_structure). */
export interface StructureData {
  model_id: number
  problem_type: ProblemType
  estimator: string
  /** Why a check does not apply to this estimator, one message per check. */
  unavailable: string[]
  forecast_structure?: ResidualDateRow | null
  leaf_support?: {
    estimator: string
    min_rows: number
    n_trees: number
    leaves: number
    leaves_per_tree: { min: number; mean: number; max: number }
    small_leaves: number
    trees_with_small_leaf: number
    small: { tree: number; node: number; n_rows: number; value: number }[]
  }
  mean_shift?: {
    estimator: string
    intercept: number
    mean_forecast_train: number
    mean_forecast_test: number
    stored_mean_test: number | null
    check_error: number | null
    shift: number
    families: { family: string; n_features: number; contribution: number; share: number | null }[]
  }
}
export type StructureResponse = StructureData | EmptyState

/** One cut of the cumulative-gains curve (triage.gains_curve, migration 0035). */
export interface GainsRow {
  k_pct: number
  k: number
  n_labeled_topk: number
  /** Share of the date's outcome total held by the top k; null on a signed or zero target. */
  captured: number | null
  lift: number | null
  mean_outcome_topk: number | null
}
/** GET /api/models/{id}/gains — one evaluated date's curve and its stored AUCC. */
export type GainsResponse =
  | {
      as_of_date: string
      problem_type: ProblemType
      points: number
      aucc: number | null
      rows: GainsRow[]
    }
  | EmptyState

/** One row of triage.survival_diagnostics: `bin` 0 is the population, decile or tertile 1
 *  the riskiest; `value` is null where the kind is undefined and `extra.undefined` says why. */
export interface SurvivalRow {
  bin: number
  t: number
  value: number | null
  n: number | null
  extra: Record<string, unknown> | null
}
export type SurvivalKind =
  | 'km_decile'
  | 'km_group'
  | 'logrank'
  | 'calibration'
  | 'brier'
  | 'auc_t'
  | 'uno_c'
/** GET /api/models/{id}/survival — the persisted set of one date and horizon. */
export type SurvivalResponse =
  | {
      as_of_date: string
      horizon: number
      computed_at: string
      kinds: Record<SurvivalKind, SurvivalRow[]>
    }
  | EmptyState

/** GET /api/models/{id}/near-miss — the three bands of each scored date (triage.near_miss).
 *  Rates count labeled rows (positive = outcome > 0); a band with no row has null ranks. */
export interface NearMissBand {
  as_of_date: string
  band: 'selected' | 'near_miss' | 'rest'
  first_rank: number | null
  last_rank: number | null
  n: number
  n_labeled: number
  n_positive: number
  base_rate: number | null
  mean_outcome: number | null
  mean_score: number | null
}
export type NearMissResponse = NearMissBand[] | EmptyState

/** One deviation of a prototype from its class centroid, in standard deviations. */
export interface PrototypeDeviation {
  feature: string
  value: number
  z: number
  centroid_z: number
  deviation: number
}
/** GET /api/models/{id}/prototypes — the entities nearest each class's centroid at a cut. */
export interface PrototypeRow {
  as_of_date: string
  parameter: string
  class: 'tp' | 'fp' | 'fn' | 'tn'
  class_size: number
  rank: number
  entity_id: number
  distance: number
  deviations: PrototypeDeviation[]
  computed_at: string
}
export type PrototypesResponse = PrototypeRow[] | EmptyState

/** GET /api/experiments/{hash}/common-rows — each group's error on its own rows and on the
 *  rows every listed group scored, per test date (triage.common_rows_metrics). */
export interface CommonRowsRow {
  model_group_id: number
  model_id: number
  as_of_date: string
  n_labeled: number
  n_scored_own: number
  n_common: number
  mae_own: number | null
  mae_common: number | null
  rmse_common: number | null
  wape_common: number | null
  bias_common: number | null
}
export type CommonRowsResponse = CommonRowsRow[] | EmptyState

/** POST /api/experiments/{hash}/common-rows — the Subset of common rows the groups were
 *  evaluated on; its subset_hash selects on it in the audition route. */
export interface CommonRowsSubset {
  subset_hash: string
  name: string
  model_group_ids: number[]
  n_rows: number
  n_dates: number
  n_evaluations: number
}
