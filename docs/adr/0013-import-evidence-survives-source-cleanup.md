---
status: accepted
---

# Import evidence survives source cleanup

Both counties retain a durable import audit after source cleanup: source
identities and content digests, source years, validation results, outcome counts,
active dataset identities before and after the operation, warnings, and any
coverage-exception authorization. This preserves an explanation of publication
or rejection even when source working files are removed, without making raw-file
retention a prerequisite for keeping the audit.

Exact current published sources and unresolved blocked candidates are retained.
So is the copy of the source files that the county's next import starts from
(added for #382): without it, that import could load an older file again.
Superseded or rejected sources are retained for 90 days after supersession or
rejection, then may be removed while their audit records remain. The files of a
dry run are the source of no published data. They may be removed 90 days after it
ended, unless the county's next import would start from them, while its audit
record remains (decided on 2026-12-24 for #386). So may the files that a Harris
history import kept, although stored history came from them: the next history import
starts from the newest copy, which always stays (decided on 2026-12-26). An older
folder also stays while it has a zip that a history import could load for a year
and the newest copy has none, because it can be the last good one. The files
themselves decide that, not the evidence, which also lists zips that no import
could use. Extracted text counts only when neither folder has a good zip of it. A monthly task for each county
removes those sources. Extracted working files need not be retained if the exact
retained sources support replay.

Audit records have no automatic expiry. Operators review both counties' import,
publication, exception, and writer-recovery evidence in the shared Django admin
import area, linked to the corresponding operation.

The shared Import operation audit carries this evidence, and its persisted
shapes are a contract (ADR-0024). Retention deletes only attempt-owned sources
under each county's registered source roots (ADR-0022).
