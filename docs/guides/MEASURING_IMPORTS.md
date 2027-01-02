# Measuring and comparing imports

Use this to time a county import, or to show that a change to an import leaves every stored row as it
was. The commands run through `scripts/dc`. [Parallel checkouts](WORKTREES.md) describes that command,
and how to create and remove a worktree. Its part [On Windows](WORKTREES.md#on-windows) says what does
not work in Git Bash: the container path `/hcad` of the benchmark below is such a case.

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
