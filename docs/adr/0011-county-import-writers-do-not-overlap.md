---
status: accepted
---

# County import writers do not overlap

An overlapping writer for the same county is rejected immediately with the active
operation's identity rather than queued or allowed to compete. Different counties
may write independently. This favors an explicit operator retry over an operation
waiting and later applying against unexpectedly changed county state.

Reservations release automatically only when the owning writer has definitively
ended. Uncertain ownership blocks new writers; elapsed time alone does not
authorize competition. An audited operator recovery action must first verify
that the previous writer cannot continue.

A first load is the one exception to the operator (ADR-0030, decided 2026-12-31):
while a county's first load is unfinished or about to begin, its runner may
recover that county's writer, whichever import left it. It needs the same proof
that the session ended, and leaves the same audit entry.

The shared Django admin import area displays each county's persisted writer
status, active operation identity, and a visible recovery-required state. It
provides access to the operator recovery action and its audit evidence.

County writers are coordinated by one PostgreSQL advisory lock per county,
taken inside each Import operation. The lock key is declared by the County
registration and is frozen (ADR-0022, ADR-0024).
