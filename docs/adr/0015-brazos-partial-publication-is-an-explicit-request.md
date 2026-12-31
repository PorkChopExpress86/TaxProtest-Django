---
status: accepted
---

# Brazos Partial publication is an explicit request

Brazos annual refresh remains strict: unavailable or failed year-matched GIS does
not automatically publish CAD-only data. An operator explicitly requests Partial
publication through the county-owned property-import operation and sees the
missing capabilities before applying. This preserves the meaning of an annual
request while permitting a deliberate, qualified Partial snapshot.

A first load is the exception (ADR-0030, decided 2026-12-31): when no year has both
a roll and map data, it publishes the homes for search without a request, and adds
the map data once it is offered. An annual refresh stays strict.

The current annual operation and CAD recovery modes support the distinction
between an annual refresh and an explicit Partial request. The first-load
exception is not built yet (issue #690);
the complete operator presentation and qualification contract remain unverified.
