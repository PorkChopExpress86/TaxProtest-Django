# Checking the living area of a Brazoria home before the load

The check of Brazoria's certified roll, `inspect_cad`, tests each number against the column that stores it. It
does not test `PropertyAccount.living_area`, which the load makes: the sum of the home's rows in
`APPRAISAL_IMPROVEMENT_DETAIL.TXT` whose description starts with `MAIN AREA`, such as `MAIN AREA 2 STORY`.
That column holds less than 100,000,000 square feet, but the column of a single row holds less than
10,000,000,000. So several rows, or one, can give a home an area that is too large. The dry run then reports
no problem, and the import ends with `numeric field overflow` without naming the home.

## Why this is out of scope

No real roll comes near it. On 2027-01-01 the `MAIN AREA` rows of each property were added up in the certified
rolls of 2022 to 2026. The largest sum is 199,770 square feet. 100,000,000 square feet is about 3.6 square
miles.

If it happens, nothing wrong is published. The import works on a staged copy, so the published homes stay as
they were. The operation is `failed`, its candidate is `blocked`, and a later import of a correct roll
publishes as usual. `test_a_living_area_that_does_not_fit_stops_the_import` guards the refusal.

What is lost is time: the operator learns it during the load and not in the dry run, and must look for the
home. The error says "precision 10, scale 2", and `living_area` is the only such column in Brazoria's tables,
so the rows to look at are these `MAIN AREA` rows.

A check would have to add up the areas during the inspection too, with a rule, a message and tests of its own,
for a value that nobody has seen. #560 and #571 were fixed for Brazos, but they covered many fields at once,
most of them stored as BCAD writes them. Here only this one sum is left without a check.

What would change this decision: a roll that holds such an area, or a change that makes the inspection add up
the main areas for another reason.

## Prior requests

- #759: "A Brazoria home whose main areas add up to 100 million sq ft passes the check, then fails the load"
