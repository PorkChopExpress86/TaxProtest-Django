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

Lifecycle hash of the files last confirmed true to the spec: `1cd3d69e7f3e0100`

- `counties/common/candidate_lifecycle.py`: `prepare`, `publish`, `apply`
- `counties/common/candidate_transitions.py`: `end_preparation`, `block_unsaved_preparation`, `block_unfinished`, `decide_review`, `publish_candidate`
- `counties/common/import_review.py`: `check_recorded_qualification`, `checked_binding`, `authorize_publication`, `review_candidate`
- `counties/common/import_writers.py`: `county_writer`, `fenced_write`, `recover_writer`, `ensure_writer_free`
- `counties/common/import_audit.py`: `audited_operation`, `_reconcile_dead_operations`, `_dead_operations`, `_abandoned_candidates`
- `counties/common/import_states.py`: `CandidateState`, `RETIRED_CANDIDATE_STATES`, `OperationStatus`

`counties/common/tests/test_lifecycle_record.py`, one of the guard tests, fails when a listed file no longer has that hash, and prints the new one. Then:

1. Inspect what changed since the hash was recorded:

   ```sh
   recorded=$(git blame --porcelain -L '/^Lifecycle hash of/,+1' HEAD -- .agents/skills/candidate-lifecycle-verification/SKILL.md | sed -n '1s/ .*//p')
   git diff "$recorded" -- counties/common/
   ```

2. When a state, lock or guard that the spec models changed, update `spec/CandidateLifecycle.tla` and run the check below. Otherwise leave the spec alone: TLC checks the spec, not the Python, so your inspection is the evidence.
3. Record the new hash above, in the same branch, and commit it together with the files that it describes: step 1 finds it through that commit. After a merge that conflicts on that line, inspect the merged files and record the hash that the test prints.

## Run the check

```sh
.agents/skills/candidate-lifecycle-verification/scripts/check.sh
```

If the pstack `/statechart` skill is installed, read the TLC result with it (pass `spec/CandidateLifecycle.tla`, `spec/CandidateLifecycle.cfg`, and `spec/view.mjs`). `/statechart` renders the shortest counterexample path in plain words when an invariant breaks, or draws the statechart when all invariants pass. All six invariants pass (57,992 distinct states, 0 errors).

## Telling a real bug from model drift

1. Trace each step of TLC's counterexample against the exact Python lines listed in the Coverage record.
2. If every step in the counterexample is reachable in the Python code, it is a real bug. Report it with the exact sequence of calls.
3. If a step is impossible in the Python code (for example, a new guard or transaction boundary was added), update `spec/CandidateLifecycle.tla` so the action's enabling condition matches the code, re-run `scripts/check.sh`, and record the new hash in this file.

## Scope, bounds, and assumptions

- Bounded to 1 county, 2 concurrent workers (`w1`, `w2`), 2 candidates (`c1`, `c2`), and `publishedVersion <= 2` (57,992 distinct states, checked in ~3s).
- Assumes PostgreSQL `SELECT ... FOR UPDATE` and advisory locks (`pg_try_advisory_lock`) are atomic at the database boundary.
- Does not cover an operation's own lock (`operation_alive`, `operation_is_alive`) or the moment its row is stored.
- Does not cover SQL DDL internals inside `candidate_staging.py`, filesystem SHA-256 hashing of retained sources, or `recover()` replay validation (`import_recovery.py`).
