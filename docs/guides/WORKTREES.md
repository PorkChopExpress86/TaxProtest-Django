# Parallel checkouts

Use this when several checkouts run project commands at once: git worktrees, or parallel
agents each working one ticket.

## Running commands

Run every dev-container command through the checkout's own wrapper:

```bash
scripts/dc pytest counties/brazos/tests/test_views.py -q              # one file
scripts/dc pytest counties/brazos/tests -q -n 4 --dist loadfile       # all tests of a county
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
- **Own test database:** each `pytest` or `python -m pytest` run gets a database named
  `taxprotest_<checkout>_<hash>_<pid>`: the checkout's directory name, cut short so the name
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
  nothing about Git Bash: what a script does there needs `bash scripts/tests/<test>` too. Several tests then
  need `jq`. Install it with `winget install -e --id jqlang.jq`, and open a new terminal. A line that starts
  with `SKIP:` names a case that Windows cannot run.
- **Time:** in Git Bash the shell tests take far longer. On a busy computer `test_deploy.sh` took 17 minutes;
  `test_ci_wait.sh`, `test_ticket.sh` and `test_worktree_done.sh` a little over 4 minutes each; `test_dc.sh`,
  `test_production_status.sh`, `test_setup.sh`, `test_throwaway_stack.sh` and `test_verify.sh` 2 to 3 minutes;
  `test_benchmark_etl_profiles.sh` 83 seconds; and each of the others less than a minute. With less going on they
  can take a quarter of that: `test_ci_wait.sh` then took 1 minute. On Linux none took more than 30 seconds.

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

## Harris ETL benchmark

`scripts/benchmark_harris_etl.py` copies its table definitions from the development database, so
run `migrate` first. `TAXPROTEST_DC_FSYNC=on` times writes against a Postgres that waits for the
disk, as production's does. `TAXPROTEST_HCAD_EXTRACT` mounts a directory of extracted HCAD sources
read-only at `/hcad`:

```bash
export TAXPROTEST_DC_FSYNC=on
scripts/dc python manage.py migrate
TAXPROTEST_HCAD_EXTRACT=/path/to/extracted \
  scripts/dc python - --extract-dir /hcad < scripts/benchmark_harris_etl.py
```

The live database is not involved, but the machine's CPU and disk still are: on the deployment
host a full-size run can slow the site.

## Measuring an import

`scripts/measure_imports/` holds one command for each county, which runs a real import command on real files
and prints its time by group and the peak memory of its process. Use it to compare two versions of an import.
It creates a database of its own on the development Postgres, so it takes no writer of the live site, and
drops it at the end.

`TAXPROTEST_IMPORT_SOURCES` names a folder that holds the zips, which `scripts/dc` mounts read-only. An import
keeps its zips in `counties/<county>/var/downloads/.imports/<operation id>/`, and for Harris they are in
`counties/harris/var/downloads/` too. On Windows write the path as `E:/...`.

```bash
export TAXPROTEST_DC_FSYNC=on
export TAXPROTEST_IMPORT_SOURCES=/path/to/zips
scripts/dc python scripts/measure_imports/harris.py property --year 2026
scripts/dc python scripts/measure_imports/harris.py history --start-year 2022 --end-year 2026
scripts/dc python scripts/measure_imports/harris.py exemptions --year 2026 --start-from <database>
scripts/dc python scripts/measure_imports/brazos.py property --year 2026
scripts/dc python scripts/measure_imports/brazos.py history --start-year 2022 --end-year 2026
scripts/dc python scripts/measure_imports/brazoria.py property --year 2026
scripts/dc python scripts/measure_imports/brazoria.py history --start-year 2022 --end-year 2026
```

- **Files:** `--help` after the import's name says which zips it needs. Harris's history needs a folder for each
  year, such as `2025/Real_acct_owner.zip` and `2025/Hearing_files.zip`. A year without a hearing zip loads its
  certified values. The Brazos and Brazoria history imports load every account, because an empty database has no
  published homes.
- **Harris exemptions** load only the accounts of published homes, as in production, so they start from a
  database that a property import filled: run that one with `--keep-database <database>` first. Or pass
  `--all-accounts`.
- **Run it alone.** Look at `docker ps` and `docker stats` first, start nothing beside it, and write down the
  commit, the computer and what else ran.
- **Where the files are:** the command copies the zips to `.scratch/` in the checkout, which is on the same
  disk as the `var/` folders that a real import uses. With Docker Desktop that is a folder shared from Windows,
  whose slow reads are a large part of an import's time there. `--work-dir` puts them elsewhere, for example
  `--work-dir //tmp` in Git Bash for the container's own disk. Compare only runs with the same place.
- **Disk space:** it stops before it starts when a disk lacks room for the copies, the unpacked files or the
  database, and says how much is needed and free. With Docker Desktop the database is on Docker's virtual disk,
  whose free space can be more than Windows has: check that drive yourself.
- **`--keep-database <name>`** keeps the filled database, with the record of its operation, also when the import
  failed. `scripts/dc python scripts/measure_imports/harness.py list` shows the kept ones, and `drop <name>` in
  place of `list` drops one. Use the same `TAXPROTEST_DC_FSYNC` for both, because each value has a server of its
  own. `--allow-fsync-off` runs on the faster server when you need only the database and not the times.
- **An interrupted run** can leave its database, which `list` shows, and its folder `.scratch/measure-*`.

The groups:

| Group | What it covers |
| --- | --- |
| Reading and checking the files | Up to the load, without copying, unpacking and reading map files. For Harris, history has only its digests here, because it reads the files while it stores them. |
| First staged write to last index built | From the start of the load to its last write or index. The load reads the files again, so that time is in it. For history it is the time spent storing, summed over the years. |
| Reading the map files | Every reading of the layer, the one within the load too, and the temporary copy that they read. |
| Whole import | The command from start to end, without starting Python and Django. The two lines below it are the parts that no other group has. |
| Peak resident memory | Taken by the kernel for the import's process. `tracemalloc` cannot see what Rust allocates. |

The marks that divide the time are names of functions, listed in the county's file. A run whose import no longer
has such a function, or never reaches it, fails and prints no numbers. A change that moves work to another
function therefore changes the marks with it.

To measure an older commit, copy `scripts/dc` and `scripts/measure_imports` into a worktree of it. Take the
folder from a commit whose marks name functions that the older code has.

## Comparing two versions of an import

`scripts/compare_imports.py` shows whether a change to an import leaves every stored row as it was. Each version
runs the same import on the same files, in a database of its own, and the script compares the two databases:
the rows, their order, and the operations with their counts, warnings, errors and evidence. Its docstring says
what it matches rows by and what it leaves out.

The old version runs in a second worktree at the commit before the change. A commit without
`scripts/measure_imports` gets it, and the `scripts/dc` that belongs to it, from the new one:

```bash
git worktree add --detach .claude/worktrees/<name>-old <commit before the change>
cp -r .claude/worktrees/<name>/scripts/{dc,measure_imports} .claude/worktrees/<name>-old/scripts/
```

Fill the two databases. The commands and the files they need are those of "Measuring an import" above. Here
the times do not matter, so the faster server will do:

```bash
export TAXPROTEST_IMPORT_SOURCES=/path/to/zips
.claude/worktrees/<name>-old/scripts/dc python scripts/measure_imports/brazoria.py \
  property --year 2026 --allow-fsync-off --keep-database compare_old
.claude/worktrees/<name>/scripts/dc python scripts/measure_imports/brazoria.py \
  property --year 2026 --allow-fsync-off --keep-database compare_new
```

Compare them with the script of the new worktree, then remove what you created:

```bash
.claude/worktrees/<name>/scripts/dc python scripts/compare_imports.py brazoria property compare_old compare_new
.claude/worktrees/<name>/scripts/dc python scripts/measure_imports/harness.py drop compare_old
.claude/worktrees/<name>/scripts/dc python scripts/measure_imports/harness.py drop compare_new
git worktree remove --force .claude/worktrees/<name>-old
```

- **Result:** it exits 0 only when nothing differs. Otherwise it exits 1, gives the number of differences for each
  table and a few examples (`--examples <n>` for more), and says how many it left out. It exits 2 when it could
  not compare. Examples from real files can show owners' names: do not paste them into an issue.
- **Other imports:** `history` after the county, or `exemptions` for Harris, in place of `property`.
- **An empty table** that this import should have filled counts as a difference, because nothing was compared. When
  the files hold no such row, as small test files can, name the table with `--empty <table>`.
- **Two refusals:** when both versions must refuse the files, add `--refused`. It then compares the message, and
  whatever else is stored.
- **A held candidate:** its staged rows are compared too, so there is no need to approve it.
- **Databases filled in another way** work as well: give their names, or URLs. Run `migrate` with the code of the
  version that fills the database, and set `DATABASE_URL` for it, because `scripts/dc` gives only pytest runs a
  database of their own.
- **A new table or column** is reported until it is in both databases. List a new table in `TABLES`, or in
  `NOT_COMPARED` with the reason. A test fails when a model is in neither.

## Which tests to run

On Windows the full suite takes 13–20 minutes in Docker, because the checkout is a slow
bind mount, and longer when several agents share the machine. On the deployment host it took
7 minutes 18 seconds while other work kept the machine busy (December 2026). CI runs it on several
runners at once, on every branch push, so:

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
