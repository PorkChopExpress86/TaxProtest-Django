# Ending the entry of an import that is killed before it reserves its county

A worker that is killed after its Import operation is stored, and before it reserves the county
writer, leaves an entry that stays `running`, with no end time and no error. No later import ends
that entry.

## Why this is out of scope

The entry only looks wrong. No import, source cleanup or deploy waits for it, the county writer is
free, and nothing is loaded wrongly. The moment is very short: a few queries at the start of an
import.

Ending such an entry would change which operations the reconciliation may fail. It fails only an
operation that held the county writer (`_dead_operations` in `counties/common/import_audit.py`).
That is a guard of the Candidate lifecycle, and it is not worth widening for an entry that only looks
wrong.

A lost database session is a different case. The import is then still there, so once the database
accepts sessions again it can record how it ended (#408, #424), or it stored no entry at all (#444).

What would change this decision: such an entry seen on the live site. On 2026-12-26 it had none.

## Prior requests

- #444: "An import that loses its database session before its operation lock stays running". Its brief
  left this case out. It was reproduced there with a stored row alone.
