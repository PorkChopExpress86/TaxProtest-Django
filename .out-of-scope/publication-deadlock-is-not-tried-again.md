# Trying a publication again after a deadlock

`lock_for_exchange()` in `counties/common/publication_lock.py` tries again when it does not get a lock in time
(`lock_not_available`, 55P03). When PostgreSQL ends it with `deadlock_detected` (40P01), the publication fails at
once.

The case in the issue has three sessions. A publication holds weak locks on the published tables. A migration
waits for an exclusive lock on one of them. A page that holds the shared publication lock waits behind the
migration, and the publication then waits for the page.

## Why this is out of scope

The repository owner decided on 2027-01-02 not to fix it.

- **Nothing is lost.** A publication that fails changes nothing, and its candidate can be applied again.
- **It is rare.** `scripts/deploy.sh` waits for a running import, and stops one that starts later in `web` or
  `worker` before it migrates. What is left is a migration that is run by hand, a deploy that cannot tell whether
  an import runs and goes on with a warning, or an import in a container of its own (`docker compose run`) that
  starts after the check.
- **The case was never seen.** It was found by reading. By PostgreSQL's description of its deadlock detector, it
  would not even end in a deadlock: the page only waits in the queue behind the migration, and PostgreSQL can let
  it go first. Nobody has tried this.
- **Another try would not always help.** It gives back only the locks of the failed try. The publication also
  holds locks that it took earlier in its transaction. A deadlock through one of those could come back at each
  try, for up to two minutes, in which the migration and the pages wait.

What would change this decision: a publication on the live site that failed with `deadlock detected`.

## Prior requests

- #784: "A publication could end in a deadlock with a migration on a published table, and does not try again"
