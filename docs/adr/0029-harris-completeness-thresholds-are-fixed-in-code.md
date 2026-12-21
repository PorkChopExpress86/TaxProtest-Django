---
status: accepted
---

# Harris completeness thresholds are fixed in code

The Harris completeness check came out of the `validate_data` command unchanged (#202). It
brought three oddities with it (#206), which this record settles.

1. **The thresholds are constants in the Harris completeness check, not environment
   configuration.** The GIS coverage floor (99.0%), the missing-building, missing-room and
   not-ready tolerances (1.0% each), and the building-field pass bar (90.0%) and fail floor
   (50.0%) are named constants in `counties/harris/etl_pipeline/completeness.py`. The
   check reads no `VALIDATE_*` variable. Four of these thresholds used to come from
   `VALIDATE_*` variables, read once when the module was first imported, so a changed
   value needed a process restart, and a bad value fell back to the default without a
   word. The two building-field thresholds were already literals. No deployment, compose
   file, workflow or doc ever set the variables, so every import already ran on the
   defaults, and fixing them changes no outcome. A threshold that changes is now a
   reviewed code change: the check's failure text is stored evidence (ADR-0024), and a
   tolerance decides which imports block. An operator who must get past a bad HCAD year
   still has the import's option to skip completeness validation. There is no other
   override.

2. **A coordinate gap fails once, at the GIS coverage floor.** The check used to judge
   coordinates twice: the missing share against the *building* tolerance, and coverage
   against the GIS floor. The two row sets are exact complements, and the two thresholds
   defaulted to the same boundary, so a gap produced two failure messages in the stored
   failure text. Loosening the building tolerance also loosened the first GIS check. Only
   the floor check remains. It prints coverage to two decimals, so a coverage just below
   the floor, such as 98.96%, no longer reads as the floor itself ("Only 99.0% … below
   99.0% floor").

3. **Readiness is enforced exactly when the plan includes the building stage.** The check
   used to fail on the share of residential properties that are not data-ready only for
   plans with both the building and the GIS stage. It was warning-only for every other
   plan, including a building-only refresh. Nothing recorded why. The GIS half of the
   rule had no basis left once commit b231e71 removed coordinates from Harris readiness:
   `is_data_ready` depends only on an active building with bedroom and bathroom counts,
   which only the building stage writes. A plan without the building stage cannot change
   readiness, so for it the readiness line stays warning-only.

Decisions 2 and 3 change the stored failure text and which imports block. They ship as one
ADR-0024 release, together with recording within-tolerance gaps as candidate and Import
operation evidence (#207): merge when no Harris candidate is awaiting review or approved,
then re-prepare any held candidate.
