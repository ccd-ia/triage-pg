# 0038. An imported model is registered on a Run's matrices, belongs to one Experiment and holds no estimator

- Status: Accepted
- Date: 2026-12-31
- Deciders: Adolfo De Unánue

## Context

Some models cannot be trained by `triage run`: a network trained on its own infrastructure, a pretrained relational model that reads the raw tables, a policy. Issue #84 reported that each project with such a model kept its own copy of evaluation, the bias audit and the diagnostics, on labels and rows that could not be compared with a triage-pg baseline. Such a model still gives one score per `(entity_id, as_of_date)`, which is all the score → rank → evaluate spine reads (ADR-0010).

`triage import-predictions` (PR #131) registers those scores against an Experiment that already ran. The schema assumes that a model has a train matrix and an estimator file, and that its Predictions come from a test matrix. An imported model has neither, so four choices had to be made. Each one is stored in the schema or in a model's identity, and is hard to change once a database holds imported models.

## Decision

- **Scores attach to the matrices of a reference Run.** A row belongs to the split whose test dates hold its `as_of_date`. The model row points at that split's train matrix, which gives it the split's train end and label timespan. Each Prediction carries the split's test matrix, because the ranks functions read the labels artifact from it (`triage.population_ranks`, `triage.label_source`). The reference Run is the Experiment's latest completed Run, or the one `--run` names. Every row must be in the Experiment's Cohort at a test date.
- **Identity is the name, the parameters and the Experiment.** The model group is `external.<NAME>` with the `--param` pairs as its hyperparameters and an empty feature list. A model adds the Experiment's hash and the split's train matrix. No engine version enters (ADR-0016): no engine of triage-pg's computed the scores, and the external library's version counts only when it is declared as a parameter. A model stays with the Run that first imported it; a later import is a use of it in `triage.run_artifacts`, as a cache hit is (ADR-0037).
- **An import is a Run with `purpose = 'import'`.** Migration 0045 adds the value. Its downgrade refuses while an import Run exists.
- **A second import appends and replaces.** It appends Predictions under the same models (ADR-0006). It must score every row those models already hold, and it deletes the evaluations, bias rows and persisted diagnostics computed from the earlier scores before it evaluates the new ones. Everything an import writes, except its Run row, is one transaction.

### Alternatives considered

- **A null `matrix_uuid` on imported Predictions.** Rejected: without a matrix the ranks functions join the labels with no pin, so two label definitions for the same entity, date and timespan in one database would both match.
- **Hash the file into the model's identity.** Rejected: every corrected file would be a new model. Scores are Predictions, which have no identity (ADR-0015).
- **The triage-pg version in the identity, as for trained models.** Rejected: each release would split the imported models without any change in their scores.
- **Identity without the Experiment.** Rejected after review: two configs that write one temporal key as a scalar and as a list are two Experiments on the same matrices, and an import into the second took the first's models.
- **Reuse `purpose = 'experiment'`.** Rejected: the Run list would not show that nothing was trained here.
- **Keep the earlier evaluations on a second import.** Rejected: `triage.evaluate_model` writes only the metrics it is asked for, so rows computed from the old scores would stay beside the new ones.

## Consequences

- triage-pg cannot check that the external model saw only data knowable before each `as_of_date`, or that it trained on nothing after the split's train end. Assigning a row to a split is the importer's claim.
- The commands that need the fitted estimator refuse an imported model and say why: `triage score`, `predictlist`, `retrainpredict` and `postmodel structure`. An imported group has no feature importances and no fit time.
- The crosstabs, error trees, near-miss bands and prototypes of an imported model read the features of the reference Run's test matrix. They describe its list in that Run's terms, whatever the external model read.
- An Experiment needs one completed Run before anything can be imported into it. When it is run again with other features or source pins, the default reference Run changes, and the next import makes new models in the same group; group reads then take the latest Run's (ADR-0037).
- After a second import the `postmodel` commands must be run again, and `--config` passed again if the first import had it.
- Only test scores are imported. A forward score of an imported model is not supported.
- Multi-class stays out of scope (`.out-of-scope/multi-class.md`). Per-class scores of a multi-class model can be imported, one model group per category, each against that category's binary Experiment.
