# Refusing a negative bedroom count in the Brazos export

The preflight of the certified Brazos export, `inspect_cad`, does not look inside `attribute_value`. A
"Number of Bedrooms" of `-3` is stored as -3 bedrooms, without a warning. By reading, "Number of Rooms" does
the same, and `1_0` is read as 10.

The check of the property key uses `str.isdigit`, which also accepts `¹`, `²` and `³`. By reading, a key
with one of these passes.

## Why this is out of scope

BCAD does not write such values. On 2026-12-28 every row of the certified exports of 2024, 2025 and 2026 was
read. All 174,221 bedroom and room counts are plain digits, and no property key has one of the three
characters.

The effect would be small. A wrong bedroom count shows on the pages of that home and wherever another home
lists it as a comparable. It changes one part of the similarity scores between them, so it can also change
which comparables a report uses. No page or score uses the number of rooms.

The layout has `attribute_value` as text, because it also holds words and fractions. A check would need a
rule that applies only to the two counts, for a value that nobody has seen.

What would change this decision: an export that holds such a value, or a check of `attribute_value` that is
needed for another reason and can include it.

## Prior requests

- #573: "The Brazos preflight accepts a negative number of bedrooms"
