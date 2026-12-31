---
title: Tutorials
description: Which triage-pg tutorial is for you.
sidebar:
  order: 0
  label: Which tutorial?
---

Five case studies, one shared arc — the case → the data → problem formulation →
features → run → evaluate — modeled on DSSG triage's Dirty Duck tutorial and
extended with the surfaces triage-pg adds (dashboard, in-PG fairness and
audition, subset evaluations, monitoring, survival).

| You are… | Start with | You'll learn |
| --- | --- | --- |
| checking your setup works | [**Dirty Duckling**](/triage-pg/tutorials/dirtyduckling/) | a pass/fail smoke test + 5-minute dashboard tour |
| learning temporal ML on policy data | [**DirtyDuck**](/triage-pg/tutorials/dirtyduck/) | the full case study — early warning vs resource prioritization on the same data |
| running something production-shaped | [**Chicago 311**](/triage-pg/tutorials/chicago311/) | fairness auditing, subset evaluations, monitoring, survival |
| deep into feature engineering | [**DonorsChoose**](/triage-pg/tutorials/donorschoose/) | Deep Feature Synthesis over a multi-stream entity graph |
| checking a result on a second dataset | [**Allegheny County**](/triage-pg/tutorials/allegheny/) | DirtyDuck's problem in another jurisdiction: ten temporal splits across 2020, and a snapshot table that would leak |

Read them in order for the full course — smoke test, the two observation
regimes on one dataset, the production surfaces, the three signal regimes,
the same problem in a second jurisdiction —
or jump to the row that matches you. The
[onboarding one-pager](/triage-pg/onboarding/) is the
system-at-a-glance map, and the runbook READMEs in the
[repository](https://github.com/ccd-ia/triage-pg) stay the terse command
references.
