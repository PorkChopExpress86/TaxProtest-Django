# A warning about Brazos parcel rows that disagree

When a Brazos property has several rows in BCAD's parcel layer, the import takes its living area, year
built, class code and state class from the last row, also when that row is blank. The street address comes
from there too where the certified export has none. No warning says that the rows differ.

## Why this is out of scope

The fault is real, but what it stores is almost never seen or used.

A property with several parcel rows is loaded without coordinates (#500). Its comparables page and its
report therefore show only that coordinates are unavailable, and it is not a comparable of another
property. The search page and its CSV have no column for the living area, year built, class code or state
class. So a wrong one of these reaches no page and no calculation.

Only the street address can be seen. Where the certified export has none, search and its CSV find the
property under the address of its last row, and not under that of another one.

BCAD's 2026 parcel layer has 29 such properties, and the rows of each agree in every column that the
import reads.

A warning that names the properties whose rows differ was tried and works. It would report something that
has almost no effect. Refusing the file would block the whole county over a few rows, as it did before
#500.

What this leaves: if a later file has such rows, no message says that they differ. The stored warning
about coordinates names the first 100 properties with several parcels and counts the rest, and only these
can be affected.

What would change this decision: a property with several parcels getting coordinates, a page showing one of
these fields for a property without them, or a property found in search under the address of the wrong
parcel.

## Prior requests

- #507: "Brazos: a property whose parcel rows disagree loads the last row's living area without a warning"
