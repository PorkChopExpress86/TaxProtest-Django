---
name: candidate-lifecycle-verification
description: "Formally verifies TaxProtest-Django's shared Candidate lifecycle, writer reservation, PostgreSQL advisory-lock fencing, coverage review, and crash reconciliation invariants using TLA+/TLC. Use when modifying counties/common/candidate_lifecycle.py, candidate_transitions.py, import_review.py, import_writers.py, import_audit.py, or import_states.py."
---

# Candidate lifecycle formal verification

Checks every reachable interleaving of two concurrent county import operations across two candidates using TLA+ and TLC.

## Properties verified

| Invariant | Plain-English promise | Harm prevented |
|---|---|---|
| `SingleActiveWriter` | Whenever a worker holds the county PostgreSQL advisory lock, `CountyWriter.operation` names that worker. | Two operations mutating county tables or staged schemas concurrently. |
| `AtMostOnePublished` | At most one candidate per county is in `published` state at any moment. | Split-brain published state where two datasets claim to be live. |
| `NoUnauthorizedPublication` | Every `published` candidate either required no coverage review or was approved by an active staff reviewer with `data.approve_import_coverage` on the exact live baseline. | Publishing a dataset with unexplained coverage loss or stale baseline evidence. |
| `RetiredHasNoSchema` | Once an operation finishes, any candidate in a retired state (`blocked`, `rejected`, `published`, `superseded`) has no remaining staged schema (unless left in the `#192` `block_unsaved_preparation` fallback when `DROP SCHEMA` failed, which `cleanup_sources` reclaims). | Orphaned PostgreSQL candidate schemas leaking storage and stale tables permanently. |
| `PublishedConsistentWithState` | The recorded live `publishedCand` is always in `published` state. | Operation evidence pointing to a superseded or non-published candidate. |

## Coverage record

Last confirmed true to the code at sync commit `85e1d07`:

- `counties/common/candidate_lifecycle.py`: `prepare`, `publish`, `apply`
- `counties/common/candidate_transitions.py`: `end_preparation`, `block_unsaved_preparation`, `block_unfinished`, `decide_review`, `publish_candidate`
- `counties/common/import_review.py`: `check_recorded_qualification`, `checked_binding`, `authorize_publication`, `review_candidate`
- `counties/common/import_writers.py`: `county_writer`, `fenced_write`, `recover_writer`, `ensure_writer_free`
- `counties/common/import_audit.py`: `audited_operation`, `_reconcile_dead_operations`, `_dead_operations`, `_abandoned_candidates`
- `counties/common/import_states.py`: `CandidateState`, `RETIRED_CANDIDATE_STATES`, `OperationStatus`

If `git diff 85e1d07 -- counties/common/candidate_lifecycle.py counties/common/candidate_transitions.py counties/common/import_review.py counties/common/import_writers.py counties/common/import_audit.py counties/common/import_states.py` is non-empty, inspect the diff and update `spec/CandidateLifecycle.tla` before trusting a pass.

If that diff changes no state, lock or guard the spec models, leave the spec alone and set the sync commit in this file to the commit you inspected, in the same branch. TLC checks the spec, not the Python, so the inspection is the evidence.

## Run the check

```sh
.agents/skills/candidate-lifecycle-verification/scripts/check.sh
```

If the pstack `/statechart` skill is installed, read the TLC result with it (pass `spec/CandidateLifecycle.tla`, `spec/CandidateLifecycle.cfg`, and `spec/view.mjs`). `/statechart` renders the shortest counterexample path in plain words when an invariant breaks, or draws the statechart when all invariants pass. All six invariants pass at `85e1d07` (57,992 distinct states, 0 errors).

## Telling a real bug from model drift

1. Trace each step of TLC's counterexample against the exact Python lines listed in the Coverage record.
2. If every step in the counterexample is reachable in the Python code, it is a real bug. Report it with the exact sequence of calls.
3. If a step is impossible in the Python code (for example, a new guard or transaction boundary was added), update `spec/CandidateLifecycle.tla` so the action's enabling condition matches the code, re-run `scripts/check.sh`, and update the sync commit in this file.

## Scope, bounds, and assumptions

- Bounded to 1 county, 2 concurrent workers (`w1`, `w2`), 2 candidates (`c1`, `c2`), and `publishedVersion <= 2` (57,992 distinct states, checked in ~3s).
- Assumes PostgreSQL `SELECT ... FOR UPDATE` and advisory locks (`pg_try_advisory_lock`) are atomic at the database boundary.
- Does not cover SQL DDL internals inside `candidate_staging.py`, filesystem SHA-256 hashing of retained sources, or `recover()` replay validation (`import_recovery.py`).
