# Parallel checkouts

Use this when several checkouts run project commands at once: git worktrees, or parallel
agents each working one ticket.

## Running commands

Run every dev-container command through the checkout's own wrapper:

```bash
scripts/dc pytest counties/brazos/tests/test_views.py -q              # one file
scripts/dc pytest counties/brazos/tests -q -n 4 --dist loadfile       # all tests of a county
scripts/dc gates   # fmt, guards and check, one after the other; only its last line says whether they passed
scripts/dc fmt     # ruff --fix, then black; it fails and lists the long lines black cannot wrap
scripts/dc check   # ruff, black --check, mypy, makemigrations --check in one container
scripts/dc shell-tests test_ticket.sh  # a host script's test, on Linux; without a name, all of them in under a minute
scripts/dc guards  # the source-text guard tests, after a deletion, move, or rename (also of a Markdown file or heading), or a change to a candidate-lifecycle file
```

`docker-compose.yml` fixes its container names, so a second checkout cannot start its own
stack, and on the deployment host the main stack is production. `scripts/dc` stays away from
that stack:

- **Development Postgres:** every checkout shares one Postgres container that is separate from
  the main stack, with its own network and volume and no published port. Nothing run through
  `scripts/dc` reaches the live database. The first run starts it. It has the same image,
  `work_mem` and `shm_size` as the main stack's, but runs with `fsync` off: tests create and
  truncate tables all the time, and waiting for the disk makes the ones that do it most two to
  three times slower.
  A host crash can corrupt it, so if it misbehaves after one, remove it as shown below.
  `TAXPROTEST_DC_FSYNC=on` uses a separate Postgres that waits for the disk, for runs that time
  writes.
- **Never recreated under a run:** its Compose project is named
  `taxprotest-dc-<hash of the postgres definition>`. A checkout that changes the definition
  gets a new Postgres, and runs using the old one carry on.
- **No container left behind:** a run that is interrupted or hits a time limit
  (`timeout 550 scripts/dc ...`) removes its container. One stopped by SIGKILL cannot:
  `docker ps --filter 'name=taxprotest-dc-.*-run-'` lists the development runs, including ones
  other agents still have going, so remove only your own.
- **This checkout's code:** the dev container mounts the checkout the script lives in, so
  it works from any directory.
- **Settings:** its fixed throwaway credentials and secret key override any `.env`; a
  worktree needs none.
- **Own dev image:** the image is tagged by a hash of what its build bakes outside the
  `.:/app` bind mount: the `Dockerfile`, the lock files `requirements/runtime.txt` and
  `requirements/dev.txt`, and the Rust workspace, whose compiled `hcad_fast` wheel lives in
  `site-packages`. The first run with new inputs, such as after a crate edit, a lock change or
  after merging one, builds that image, which takes a few minutes.
  Checkouts with the same inputs share it, as does the verify skill's `verify.sh`, and no checkout
  rebuilds another's. `scripts/dc image` prints its name. On the
  deployment host each full deploy removes the images older than 7 days that no container uses; a
  checkout that still needs one builds it again. Elsewhere old tags pile up, also those of the small image of
  `scripts/dc shell-tests`, which is tagged by a hash of `scripts/tests/Dockerfile`: list both kinds with
  `docker images --filter label=com.docker.compose.service=taxprotest-dev` and remove the ones no checkout
  uses.
  `TAXPROTEST_DEV_IMAGE` overrides the choice.
- **Own test database:** each `pytest` or `python -m pytest` run, and the guard tests in `gates`,
  gets a database named `taxprotest_<checkout>_<hash>_<pid>`: the checkout's directory name, cut short so the name
  plus Django's `test_` prefix stays within PostgreSQL's 63-character limit, a hash of the
  checkout's full path, and the process id. Any worktree name works, concurrent runs, even
  in one checkout, never share a test database, and no stale one is reused. Other commands,
  such as `scripts/dc python manage.py ...`, use the development database.

The development database starts empty and is shared by every checkout. Create its tables when a
command needs them:

```bash
scripts/dc python manage.py migrate
```

To work with live data, run the command in the running stack on purpose, for example
`docker compose exec web python manage.py ...`. Run a check or a measurement under a time limit
inside the container, as in `docker compose exec web timeout 60 python manage.py ...`: killing the
client, as an agent's tool does when it stops a command, leaves the command running there.

To time an import, or to show that a change to an import leaves every stored row as it was, read
[Measuring and comparing imports](MEASURING_IMPORTS.md).

To remove a development Postgres and its data, for example after a definition change or when
branches have left it with mismatched migrations, find its project and check that nothing is
using it:

```bash
docker ps -a --filter name=taxprotest-dc-
docker compose -p taxprotest-dc-<hash> down -v
```

## On Windows

Run the scripts in Git Bash. They work as this guide says, with these differences:

- **`scripts/mutants.py`:** call it with `python`, as in `python scripts/mutants.py - scripts/dc pytest ...`.
- **`scripts/worktree-done`:** it does not see a program that was started outside Git Bash and works in the
  worktree, such as an editor or PowerShell. Git then deletes the files but not the folder, and the script
  says what is left and how to finish.
- **`scripts/throwaway-stack`:** `answer` takes only `docker compose exec <service> <command...>`, as in the
  example under [Trying the real stack](#trying-the-real-stack). In `run`, give `docker` a path on this computer
  in the form `C:/...`. Its header says why.
- **`make`:** only the `Makefile` needs it, whose targets are short forms of `scripts/dc` and `docker compose`
  commands. Install it with `winget install -e --id ezwinports.make`, and open a new terminal.
- **Shell tests:** `scripts/dc shell-tests` runs them on Linux, as CI does, and is the fast way. It shows
  nothing about Git Bash: what a script does there needs `bash scripts/tests/<test>` too. Leave out
  `test_deploy.sh`, because `scripts/deploy.sh` runs only on the Linux server. Several tests then need `jq`.
  Install it with `winget install -e --id jqlang.jq`, and open a new terminal. A line that starts with `SKIP:`
  names a case that Windows cannot run.
- **Time:** in Git Bash the shell tests take far longer. On a busy computer `test_deploy.sh` took 17 minutes;
  `test_ci_wait.sh`, `test_ticket.sh` and `test_worktree_done.sh` a little over 4 minutes each; `test_dc.sh`,
  `test_mutants.sh`, `test_production_status.sh`, `test_setup.sh`, `test_throwaway_stack.sh` and
  `test_verify.sh` 2 to 3 minutes; `test_benchmark_etl_profiles.sh` 83 seconds; and each of the others less than a minute.
  With less going on they can take a quarter of that: `test_ci_wait.sh` then took 1 minute. On Linux none took
  more than about half a minute.

## Trying the real stack

`scripts/dc` runs single commands. To see what `web`, `worker` and `beat` do as they start, or to follow a
guide's `docker compose` commands, use a throwaway copy of the whole stack. Its header says what it
redirects and what it does not:

```bash
scripts/throwaway-stack create
scripts/throwaway-stack run docker compose up -d
scripts/throwaway-stack run 'timeout 300 bash -c "until docker compose exec -T worker python manage.py migrate --check; do sleep 2; done"'
scripts/throwaway-stack answer 'docker compose exec worker python manage.py createsuperuser' \
  'Username=admin' 'Email address:=' 'Password:=throwaway-Zq9' '(again):=throwaway-Zq9'
scripts/throwaway-stack remove
```

The third command waits for the migrations. `web` serves pages once its automatic import has ended,
whether it worked or failed.

The edited guide is in the copy that `create` prints: after another edit, copy the file there again. For an
import, put small synthetic source files under the copy's `counties/harris/var/extracted`.

## Updating a stack that is not production

A merge to `main` deploys to the server only. To bring the stack on another computer to the newest `main`:

```bash
scripts/update-local
```

It refuses on the deployment host, while an import runs, and when the main checkout is not a clean `main`. It
rebuilds the images each time, replaces `web`, `worker` and `beat`, and ends when the pages answer and `beat`
has stayed up for a minute.

## Creating a worktree

Create a worktree from the main checkout:

```bash
git worktree add --no-track .claude/worktrees/<name> -b <name> <base-branch>
```

Git and the image build ignore that directory. Keep to it: Claude Code asks the user before it enters
a worktree anywhere else, and no permission rule turns that off.

`--no-track` matters when `<base-branch>` is a remote ref such as `origin/main`: without it the
new branch tracks `main`, and a bare `git push` aims at it. Push a new branch with
`git push -u origin <name>`.

Then move your session into it, so that every later command and edit starts there and not in the
main checkout, which can be production. In Claude Code, call `EnterWorktree` with `path` set to the
worktree's full path. Call `ExitWorktree` with `action: "keep"` before you remove it:
`scripts/worktree-done` refuses while a shell is in the worktree.

## After the merge

Once the branch is in `main` and deployed, remove its worktree and both copies of the branch. From the
main checkout, whose copy of the script outlives the worktree:

```bash
scripts/worktree-done <name>
```

It changes nothing when a commit of the branch, here or on GitHub, is not in `origin/main`, when the
worktree holds uncommitted or ignored files, when it has a verify instance or a throwaway stack, or when a
process works in it, and says which. A session or terminal that was started in the worktree must end first.
For ignored files you do not need, add `--discard-ignored`, which deletes them.
Do not delete the branch by hand instead: `git branch -d` also deletes an unmerged branch once it has
been pushed.

Remove only your own worktree and branch, unless the user asks you to clean up more: another session can be
using one that looks finished.

`worktree-done` stops at Docker leftovers but does not remove them. The whole cleanup, in order:

1. **Containers and volumes**, from the worktree, for whichever you started:
   `.claude/skills/verify/scripts/verify.sh down` and `scripts/throwaway-stack remove`. Both delete their
   volumes too. Do this as soon as you have finished with them, not only after the merge.
2. **What you started by hand:** use `docker run --rm`, which also deletes the container's unnamed volumes.
   Otherwise remove the container with `docker rm -f -v <name>`, and a named volume with
   `docker volume rm <name>`.
3. **Extra worktrees**, such as one for a review, a triage or a `-base` comparison: `worktree-done` refuses a
   detached one, so after step 1 save any file you need and run `git worktree remove <path>`. Remove a
   review's worktree when the review ends, not after the merge.
4. **The branch's worktree:** `scripts/worktree-done <name>`.
5. **Check:** `git worktree list`, `docker ps -a` and `docker volume ls` show nothing more of yours. If
   `worktree-done` said what is left, finish with the command that it printed, which also deletes the
   branches. On Windows a plain `git worktree remove` can leave an empty directory under
   `.claude/worktrees/`: delete it with `rmdir`, which refuses one that holds files.

An abandoned branch gets the same cleanup, but `worktree-done` refuses unmerged commits. Ask the user before
you delete them.

Leave what is shared: the `taxprotest-dc-<hash>` Postgres with its volume, which every checkout uses, the dev
images, and the main stack (`taxprotest-web`, `-worker`, `-beat`, `-postgres`, `-redis` and the volumes
`taxprotest-django_pgdata` and `taxprotest-django_beat_schedule`). `docker system prune`,
`docker volume prune` and `docker container prune` do not know whose things they delete, so do not run them.

## Which tests to run

On Windows the full suite takes 13–20 minutes in Docker, because the checkout is a slow
bind mount, and longer when several agents share the machine. On the deployment host it took
7 minutes 18 seconds while other work kept the machine busy (December 2026). CI runs it on several
runners at once, on every branch push, so:

- **Implementer:** run the focused tests, then `scripts/dc gates` (`ruff`, `black`, the
  guard tests, `mypy`, and `makemigrations --check`). Push the ticket branch and read its CI run
  for the directory-wide and full-suite results, then cite the run id in the report, separately from
  the local results. Run a directory locally for failures CI cannot reproduce, such as a
  Windows-only bug. A builder of
  [several issues in one pull request](../agents/building-an-issue.md#several-issues-in-one-pull-request) does
  not push: the CI run of the integration branch covers its branch.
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

Run it, and `scripts/ticket`, as the last command of its call: with `; echo "exit $?"` behind it, a
background task ends as a success when CI failed.

It follows the exact commit and exits non-zero unless CI passed. It names the failed tests, shell checks
and lint, type and Rust errors; for any other failure it gives only the command that shows the log. For
a cancelled run it gives the reason that GitHub names, such as a job that ran out of time. It
stops at once when the commit has no run and is on no branch of origin. Except for `HEAD` it fetches from
origin first, so it knows a merge made on GitHub and `origin/main` is up to date. Wait on the newest
commit: a newer push to a branch other than `main` cancels the run in progress (a concurrency group
in `ci.yml`). With `--deploy` it also fails when the Deploy run skipped the deploy.

A merge usually has exactly the files its branch was tested with. When those files passed CI in
the last 24 hours, the run on `main` links to that run, skips its own jobs and succeeds in
seconds. A branch that is behind `main` when it is merged gets a full run instead. To run
everything anyway, re-run all jobs or start CI by hand on `main`.

CI deals the test files out to several runners, the shards, and each shard to four workers, each with its
own database. Tests must not share files or ports between modules. Repeat a failure that needs the workers
with `scripts/dc pytest -q -n 4 --dist loadfile`, and add `--shard <index>/<count>`, with the numbers in the
job's name, for the files of one shard. Each shard's log ends with its slowest files. A file is never divided, so move tests out of one that takes much
longer than the rest.

The job `Quality gates & test suite`, which branch protection requires, only answers for the jobs before it.
Add a new job of `ci.yml` to its `needs`, or its failure would not stop a merge.

A weekly workflow, `shuffled-tests.yml`, runs the files in a random order to catch tests that
leak state into later ones, and prints its seed. It uses one process, so the seed fixes the
order. Repeat it with `scripts/dc pytest -q $(scripts/shuffled-tests <seed>)`. A second job runs the
suite with the clock 180 days ahead, to catch tests that will fail from some date on. A new test can
reach its date before the next weekly run, so run one that uses dates that way before you push:
`scripts/dc pytest <file> -q --clock-ahead 180`.

A test that looks up an internet host, as `requests` and `urllib` do, fails, even where the code
under test hides the error. Fake the request.

For a developer on Windows, GitHub's runs are the only Linux ones. Behaviour that depends on the filesystem, such as
directory-listing order, can pass on Windows and fail there.

## Reviewing a branch

Review from a worktree detached at that branch, or from the branch's own worktree if it
has one (`git worktree list`). From the main checkout:

```bash
git worktree add --detach .claude/worktrees/<name> <branch>
```

`--detach` works when another worktree already holds `<branch>`, and `<branch>` can be a
fetched `origin/<branch>`.

The primary checkout stays on the branch its owner left it: a review that checks out
another ref there moves the owner's HEAD, and carries their uncommitted changes, off their
branch.
