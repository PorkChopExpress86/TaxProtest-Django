# Shared helpers for the clean-up of tests that run an import

A `TransactionTestCase` empties its tables at the end, but the schemas of its candidates stay. So the
test classes that prepare candidates drop those schemas themselves, and many also point the county's
folders at a temporary root. No shared helper does either for all of them.

## Why this is out of scope

The repetition has caused no known failure, and what it guards against is guarded elsewhere.

On 2026-12-28 `DROP SCHEMA IF EXISTS` stood 26 times in 21 test files. It is a few plain lines, which do
not change when the importer does. Each test run has a database of its own, so a schema that a test
forgets goes when the run ends. Since `dde8b01` each run has import folders of its own too, so a test that
forgets its folder settings does not reach those of the checkout.

A helper would touch many test files, or serve a few of them and leave two ways to do the same thing.
Moving the three helpers that `hcad_imports.py` borrows from test modules, which #552 also proposes, only
made sense together with it.

What would change this decision: a test that fails because of a schema or a file that another test left, or
a change to how candidate schemas are named or stored that all of these places would have to follow.

## Prior requests

- #552: "Tests that run a real import repeat the same clean-up of candidate schemas and the same folder
  settings"
