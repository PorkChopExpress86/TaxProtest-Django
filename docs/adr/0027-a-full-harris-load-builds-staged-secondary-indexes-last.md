---
status: accepted
---

# A full Harris load builds its staged secondary indexes last

Candidate staging creates each staged table with every production index before any row is
written. A full Harris load then pays to maintain those indexes three times over: once
for each inserted row, and again for every property row that the GIS update and the
readiness refresh rewrite. The GIS update writes indexed columns (latitude, longitude,
parcel id) and the readiness refresh writes `is_data_ready`, which a partial index also
reads, so neither can make a heap-only update. On the full dataset, index maintenance
took most of preparation's database time (#212).

A Harris load that replaces every staged row drops the staged indexes that neither enforce
uniqueness nor back a constraint, after staging creates them and before it writes any
rows. Primary keys, unique constraints and foreign keys stay: `ON CONFLICT DO NOTHING`
arbitrates on them, the GIS update joins on the unique account number, and the deferred
foreign key checks look up the parent key. Once the load and the readiness refresh have
written their rows, the load recreates each dropped index from the exact definition it
captured, before completeness validation, coverage, dataset identity or publication reads
the tables. On the full dataset this cut the inserts, GIS update and readiness refresh
from about 415 s to 60 s, plus about 30 s to build the 35 deferred indexes (#218).

This is not the index drop that ADR-0025 rejected. That drop was on published tables, where
the dropped indexes would hold an exclusive lock that live search waits behind. A staged
schema has no readers until publication, so nobody waits for its indexes. ADR-0025's
promise, that every staged table, index, constraint and sequence carries production's exact
name and definition, now holds when the load ends rather than throughout it. Publication's
definition check still refuses a candidate whose recreated indexes differ from production's.

A partial Harris plan, which starts from the published rows, keeps every index. It may write
only a fraction of a seeded table, so rebuilding every index after it could cost more than
maintaining them during the load.

## Amended for Brazos and Brazoria (#707)

An import of the certified roll of Brazos or Brazoria (`ANNUAL` or `CAD_RECOVERY`) builds the
staged secondary indexes last too, although its staged tables start as a copy of the published
rows. Brazoria does so since #721. Brazos keeps every index until #722.

Such an import has to start from the published rows: it replaces the rows of one tax year, and the
other years and the earlier snapshots must survive. But it writes a whole year of each table, and
the accounts several times: the insert, the roll-ups and the parcel layer. So the reason above for
keeping the indexes does not hold. The indexes are back before the counts for the evidence are
read. A recovery of only the parcel layer (`GIS_RECOVERY`) updates one table and keeps every
index.
