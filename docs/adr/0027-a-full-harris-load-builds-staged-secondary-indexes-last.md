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

A load that starts from the published rows (a partial plan or a property file) keeps every
index. It may write only a fraction of a seeded table, so rebuilding every index after it
could cost more than maintaining them during the load. Brazos staging is unchanged.
