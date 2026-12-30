# Coding standards

Read during code review. These are judgement calls; mechanical rules are enforced by tests
and linters instead (for example `counties/common/tests/test_shared_code_boundaries.py`).

## Query cost

A request's query count must not grow with the size of the dataset. Where code scans
until it finds enough rows, check the sparse case, where the scan never finds enough and
reads everything. A query-count test for that case belongs beside the change.

A flat query count does not show a cheap page. Django's query log times how long a cursor takes to
open, not to read, so judge a page's speed by profiling the whole request, through the view and its
transaction. (The Harris report pool check logged 2 ms and took 170 ms.) `PageCursorTests` keeps
pages from opening a cursor over other properties' rows.

## Behaviour contracts

Exit codes, strict-mode failures, Celery result keys and persisted evidence are contracts
(ADR-0002, ADR-0024). A refactor that reroutes how a result is classified keeps a test that
goes red if a strict run that ends incomplete stops failing, or if an exit code changes.

Order is part of a contract. When a refactor changes the order a collection is built or walked
in, check every stored list, warning and message that follows it, including failure paths
(ADR-0024).

## Advice in messages

A message that tells the operator what to do is checked by doing it. List the states that print
the message, follow its advice in each one, and report a state where the advice fails or loads
something other than it says. (#335: "name the year: --year 2026" also appeared with
`--skip-download` when only the kept parcels file was of 2026, and failed there. Fixed in #356.)

A sentence about which imports do something states the rule and links to the rule's one definition,
because a list of kinds goes incomplete. The first review checks it against every `OperationStatus` and
`CandidateState`, and against a recovery before and after it is applied. (#405 listed the kinds, and three
reviews in turn each found one that it had missed.)

## Checks that guard production

For a check that protects production or data, remove each protection in turn and confirm the
check goes red (`scripts/mutants.py`). A check that stays green without its protection guards
nothing.

## Commands that write live rows directly

Some commands change the published rows at once, with no candidate to review: for example `load_gis_data`,
`enrich_brazos_address_points --apply` and `enrich_brazos_coordinates --apply`. For such a command, new or
changed, answer these questions from the code, and report each one whose answer is unsafe or missing from the
command's guide:

- **What must be loaded first?** The code refuses to write without it.
- **What does each later import do to these rows?** Check a full import, one that publishes only part of
  the data, and a recovery. If the rows are lost, the guide says what to run again and when.
- **Does their loss hold an import for review?** `compare_coverage` counts every loss, but asks for a review
  only when an outcome loses more than 1% of its ready homes.
  [ADR-0010](docs/adr/0010-property-publication-reviews-coverage-loss.md) names the two losses that are only
  recorded, and the case that blocks the candidate.
- **What if a candidate already waits?** Once the command has changed the rows, that candidate is refused with
  "Published baseline changed".

(#608 passed its review with an `--apply` that also ran before the parcel layer was loaded, when it would place
the homes that have a parcel too. And until #636 the next full import lost every home that it placed.)

## Review scope

Where the spec freezes a file or limits its edits to forced ones, style and naming findings in
that file are reported, not applied.

A bug that predates the change is reported under **Existing bugs**, apart from the findings.
Whoever asked for the review gives each one
[a place where it is found again](docs/agents/issue-tracker.md#faults-that-a-change-leaves).

## Domain vocabulary

Use the terms defined in `CONTEXT.md` for new and edited symbols, docstrings, comments and
user-facing or failure messages, and avoid terms listed under its `_Avoid_` lines.
