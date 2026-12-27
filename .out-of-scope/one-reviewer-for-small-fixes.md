# One reviewer for a small code fix

The workflow `review-branch` starts its standards, spec and correctness reviewers for every follow-up
review of a code fix, however small. It has no argument that puts one reviewer in place of the three.

## Why this is out of scope

The saving is limited, and it gives up independent reviewers.

A small fix looks safe, but follow-up reviews often find something. On 2026-12-27 the saved runs on the
deployment host held 52 finished follow-ups that did not use `textOnly`. 25 of them had a confirmed
"should-fix" or "blocking" finding. Of the 64 confirmed findings in those 25, 28 came from the spec or
correctness reviewer, though some of these repeat a finding of the standards reviewer. Nobody has tested
whether one reviewer with all three briefs finds as much.

Since `textOnly` exists, 27 of these follow-ups used 10.2 million of the 34.3 million tokens that all
reviews used, and 14 of them had such a finding. Halving all 27 would save about 15 percent. That is an
estimate, and too high for small fixes alone, because the records do not say how large each fix was. The
16 that were given an issue number used 4.35 million. Halving those would save about 6 percent, and 4 of
them had such a finding, each from the standards reviewer.

A fix that changes only comments, docstrings or documents already has one reviewer in place of the three:
`textOnly`.

What would change this decision: follow-ups of small code fixes becoming a large part of all review
tokens, or a replay of past follow-ups that shows one reviewer finding what three found.

## Prior requests

- #503: "A review of a small fix costs as much as a first review"
