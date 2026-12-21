---
status: accepted
---

# Coverage exceptions use an admin review workflow

Both counties use one Django admin operator review surface with a dedicated
coverage-exception permission, rather than granting exception authority to every
staff user. County-owned import operations continue to own validation and
publication; the review surface is an adapter, not a shared ETL framework.

A replacement whose coverage needs an exception is held *awaiting review* and
stays staged while the previous qualified dataset stays available. An operator
with the `approve_import_coverage` permission reviews its source evidence,
coverage differences, and exclusion reasons, enters a required justification,
and approves the exact replacement. Publication rechecks source identity and the
active dataset; changed inputs invalidate approval. The audit records the
approver, time, reason, and observed publication result.

The shared Candidate lifecycle (ADR-0018) implements this. A *blocked* candidate
is different: it has a hard failure that review cannot approve, so it is retired
and loses its staged schema (`CONTEXT.md`, "Retired candidate").

Refined by ADR-0018: the review and publication lifecycle is shared through county
candidate ports; validation and readiness remain county-owned.
