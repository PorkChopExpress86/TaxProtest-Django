# Parallel checkouts

Use this when several checkouts run project commands at once: git worktrees, or parallel
agents each working one ticket.

## Running commands

Run every dev-container command through the checkout's own wrapper:

```bash
scripts/dc pytest counties/brazos/tests -q
scripts/dc fmt     # ruff check --fix . && black .
scripts/dc check   # ruff, black --check, mypy, makemigrations --check in one container
scripts/dc guards  # the source-text guard tests, after a deletion, move, or rename
```

`docker-compose.yml` fixes its container names, so a second checkout cannot start its own
stack. `scripts/dc` gets around that:

- **Shared stack:** every checkout joins the main checkout's Compose project and its
  postgres container.
- **This checkout's code:** the dev container mounts the checkout the script lives in, so
  it works from any directory.
- **Settings:** it reads the main checkout's `.env`; a worktree needs no copy.
- **Own dev image:** the image is tagged by a hash of what its build bakes outside the
  `.:/app` bind mount: the `Dockerfile`, `requirements.txt` and the Rust workspace, whose
  compiled `hcad_fast` wheel lives in `site-packages`. The first run with new inputs, such
  as after a crate edit or after merging one, builds that image, which takes a few minutes.
  Checkouts with the same inputs share it, and no checkout rebuilds another's. Old tags
  pile up: list them with `docker images taxprotest-django-taxprotest-dev` and remove the
  ones no checkout uses. `TAXPROTEST_DEV_IMAGE` overrides the choice.
- **Own test database:** each `pytest` or `python -m pytest` run gets a database named
  `taxprotest_<checkout>_<hash>_<pid>`: the checkout's directory name, cut short so the name
  plus Django's `test_` prefix stays within PostgreSQL's 63-character limit, a hash of the
  checkout's full path, and the process id. Any worktree name works, concurrent runs, even
  in one checkout, never share a test database, and no stale one is reused. Other commands
  use the shared dev database.

Create a worktree from the main checkout:

```bash
git worktree add --no-track ../TaxProtest-Django-wt/<name> -b <name> <base-branch>
```

`--no-track` matters when `<base-branch>` is a remote ref such as `origin/main`: without it the
new branch tracks `main`, and a bare `git push` aims at it. Push a new branch with
`git push -u origin <name>`.

## Which tests to run

On Windows the full suite takes 13–20 minutes in Docker, because the checkout is a slow
bind mount, and longer when several agents share the machine. On CI's Linux runner it
takes about 4 minutes. CI runs on every branch push, so:

- **Implementer:** run the focused tests, then `scripts/dc fmt` and `scripts/dc check` (`ruff`,
  `black --check`, `mypy`, and `makemigrations --check`). Push the ticket branch and read its CI run
  for the directory-wide and full-suite results, then cite the run id in the report, separately from
  the local results. Run a directory locally for failures CI cannot reproduce, such as a
  Windows-only bug.
- **Integration branch:** the merger runs the full suite once per batch of merges, or
  pushes the branch and reads the CI result. It merges each ticket with
  `git merge --no-ff -m "Merge #<ticket>: ..."`: the implementer has already merged the
  integration tip in, so a plain merge fast-forwards and the ticket loses its own reviewable
  merge commit.
- **Characterization tests:** a ticket that pins today's behaviour also runs its new tests on
  the base commit (a `--detach` worktree there, with the new test files copied in) before it
  merges, so the pins describe the code they claim to describe.

Wait for a commit's CI run and read each job's result:

```bash
scripts/ci-wait                    # HEAD, after a push
scripts/ci-wait <commit> --deploy  # a merge commit on main, then its production deploy
```

It follows the exact commit and exits non-zero unless CI passed, so wait on the newest one: a
newer push to a branch other than `main` cancels the run in progress (a concurrency group in
`ci.yml`). With `--deploy` it also fails when the Deploy run skipped the deploy.

CI runs the test files in one order. A weekly workflow, `shuffled-tests.yml`, runs them in a
random one to catch tests that leak state into later ones, and prints its seed. Repeat it with
`scripts/dc pytest -q $(scripts/shuffled-tests <seed>)`.

CI is the only Linux run. Behaviour that depends on the filesystem, such as
directory-listing order, can pass on Windows and fail there.

## Reviewing a branch

Review from a worktree detached at that branch, or from the branch's own worktree if it
has one (`git worktree list`). From the main checkout:

```bash
git worktree add --detach ../TaxProtest-Django-wt/<name> <branch>
```

`--detach` works when another worktree already holds `<branch>`, and `<branch>` can be a
fetched `origin/<branch>`.

The primary checkout stays on the branch its owner left it: a review that checks out
another ref there moves the owner's HEAD, and carries their uncommitted changes, off their
branch.
