# Multi-class targets

**Decision:** Out of scope. triage-pg has four problem types, and `classification` scores one positive class. A target with three or more unordered categories does not become a fifth problem type.

**Reason:** The ranking spine keeps one score per entity and `as_of_date` and reads one positive class (ADR-0010). The question a multi-class target raises here is "which entities are most likely to end in category c?", asked once for each category that has an action. One binary Experiment per category answers it, with the metrics, audition and diagnostics that exist. A multi-class model trained elsewhere can still be evaluated: import its per-class scores with `triage import-predictions`, one model group per category, each against that category's binary Experiment (ADR-0038). A fifth problem type would need per-class and macro metrics, a confusion matrix per cut and a score per class in `triage.predictions`, and nothing drives that today. A classification run refuses a label with more than two values, so a multi-class target is never scored as one class by accident (PR #128).

**Prior requests:** Issue #84, request 3 ("decide whether multi-class becomes a fifth problem type"); decided out of scope on 2026-12-31.
