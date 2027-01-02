---
name: verify
description: Launch a throwaway, seeded instance of the TaxProtest-Django web app (Harris, Brazos and Brazoria property search, comparables, protest report, CSV/PDF exports, import admin) and drive it in a browser or over HTTP to prove a change works the way a user sees it. Use after changing views, templates, adapters, similarity, exports or anything a page renders, after changing the Harris or Brazos history import, a Harris or Brazoria property import, the Harris jurisdiction import or the Brazos address-point enrichment, after changing how Django admin queues, reviews or applies an import, or when asked to verify, demo or screenshot the app.
---

# Verify TaxProtest-Django

The user surface is the Django web site: one shared set of pages per county (Harris at `/`,
Brazos at `/brazos/`, Brazoria at `/brazoria/`), rendered from `templates/counties/`. Operators have two more surfaces. Django admin is driven like the public pages, with its own recipe,
[`features/import-admin.md`](features/import-admin.md). The other is management commands. For a change to one, launch the instance the same way, then follow its recipe in
[`commands/`](commands/) in place of the Drive section:

- [`import_brazos_assessment_history`](commands/brazos-history-import.md)
- [`import_assessment_history`](commands/harris-history-import.md) (Harris)
- [`etl_pipeline run`, `import_all_data`, `import_building_data`](commands/harris-property-import.md)
  (Harris property, building and parcel files, also an import that is interrupted)
- [`refresh_brazoria_annual`, `load_brazoria_cad`, `load_brazoria_gis`](commands/brazoria-property-import.md)
- [`import_hcad_jur_exempt`](commands/harris-jurisdiction-import.md) (Harris)
- [`enrich_brazos_address_points`](commands/brazos-address-points.md)

Everything runs through one helper, from the checkout root, in Bash (Git Bash on Windows):

```bash
.claude/skills/verify/scripts/verify.sh up        # migrate, seed, serve; prints READY <url>
.claude/skills/verify/scripts/verify.sh doctor    # read-only health check of that instance
.claude/skills/verify/scripts/verify.sh seed-history   # adds assessment history to the Harris and Brazos subjects
.claude/skills/verify/scripts/verify.sh seed-tax   # adds a source year and tax rows to the Harris subject
.claude/skills/verify/scripts/verify.sh seed-admin   # adds an admin user and prints its login
.claude/skills/verify/scripts/verify.sh evidence <name>   # creates and prints an evidence directory
.claude/skills/verify/scripts/verify.sh url       # prints the address of this checkout's instance
.claude/skills/verify/scripts/verify.sh logs [N]  # last N lines of seed, runserver and worker output
.claude/skills/verify/scripts/verify.sh exec <command...>   # runs a command in the app container
.claude/skills/verify/scripts/verify.sh down      # removes the instance and its database
```

From PowerShell, prefix with `bash`.

## Isolation: never drive the main stack

The user's long-running stack (`taxprotest-web` on port 8020, `taxprotest-postgres`) holds real
imported county data. Never point a browser at `:8020`, never `docker compose up` from the
repo's own compose file, never stop `taxprotest-*` containers.

`verify.sh` runs a separate Compose project named `tpverify-<checkout-dir>`, with
`compose.verify.yml` layered on `docker-compose.yml`. It has its own postgres container and volume
and its own redis, neither with a published port, and fixed throwaway credentials that override any
`.env`. One container serves this checkout's source with Django `runserver` on a port of its own on
`127.0.0.1` and runs a Celery worker for the tasks that admin pages queue.

This instance does not run `scripts/entrypoint.sh`. For what the containers do as they start, or a guide's
`docker compose` commands, use `scripts/throwaway-stack` instead; its header has the commands.

- The request limits of the public pages are off here. To see them, give `up` `SEARCH_REQUESTS_PER_MINUTE`,
  `REPORT_REQUESTS_PER_MINUTE` or `EXPORT_REQUESTS_PER_MINUTE`, as in
  `REPORT_REQUESTS_PER_MINUTE=30 .claude/skills/verify/scripts/verify.sh up`. It passes on none of the other
  variables in
  [`docs/guides/DEPLOYMENT.md`](../../../docs/guides/DEPLOYMENT.md#request-limits-and-the-admin-login-lockout).
  The lockout of the admin login is on.
- Several checkouts (worktrees) can each run one instance at the same time. `up` takes the first free
  port from 18020, and the other commands find it. The recipes write 18020: use the address that `up`
  or `url` prints. To choose the port yourself, set `VERIFY_PORT` for `up`.
- One checkout has one instance. If `doctor` already passes when you start, another agent may
  be driving it. Use another checkout rather than double-driving, and never `down` an instance
  you did not `up`.

## Launch

```bash
.claude/skills/verify/scripts/verify.sh up
```

- `up` runs the image `scripts/dc` uses, which is named for this checkout's `Dockerfile`, locks and
  `crates/`, and builds it when it is missing. After a change to one of those, run `up` again. Other
  source code is bind-mounted and needs no new image. `TAXPROTEST_DEV_IMAGE` overrides the choice;
  pass the same value to every `up`.
- `up` is slow on Windows, because Python reads every file over the Docker Desktop bind mount.
  Measured from an empty database with the image already built: 352 s (about 1 minute of
  imports, 1½ of migrations, 2 of seeding and reloader start). Building a missing image
  adds 3–4 minutes. Run it in the background there; it waits up to 15 minutes.
- On Linux `up` takes under a minute once Docker has the image layers cached. Run it in the
  foreground and chain `doctor`.
- The container runs `migrate`, then `scripts/seed.py`, then `runserver`. Seeding happens only
  on an empty database. The Celery worker starts beside `runserver`.
- **Ready** means `verify.sh up` printed `READY` and the address. The script waits until
  `/similar/HT0000000001/` returns 200. That page needs migrations applied, seed rows present
  and the server answering, so it is a stronger signal than `/healthz/`.
- If it exits early, it prints the container log tail. A failed migration or seed error is a
  real finding about the checkout: report it, don't work around it.
- Code changes are picked up live: `/app` is a bind mount of the checkout, and `runserver`
  and the worker autoreload. Rerun `up` only after changing dependencies, the Dockerfile or `crates/`. For
  migrations you need re-applied from scratch, or a changed seed, run `down` first.

### Seed data

`scripts/seed.py` calls the similarity golden-test builders in
`counties/common/tests/similarity_scenarios.py` for Harris and Brazos: owners `Owner <key>`, street
`Golden St`. For Brazoria it calls `seed_neighbourhood` in `counties/brazoria/tests/test_pages.py`: owners
`TARGET OWNER` and `COMP …`, street `MAIN ST`. Every row is synthetic.

| County | Subject | Rows | What is deliberately excluded |
|---|---|---|---|
| Harris | `HT0000000001` at `001 Golden St`, ZIP 77040 | 11 `PropertyRecord`s (`HT…`, `HC0000000001`–`06`, `HX0000000001`–`04`) | `HX0000000002` (not data-ready) and `HX0000000003` (not residential) never appear in search; `HX0000000001` (too small), `HX0000000004` (outside radius) and `HC0000000006` (score too low) never appear as comparables |
| Brazos | `BT0000000001` | `BT…`, `BC…`, `BX…` props in one completed 2025 snapshot, except `BX0000000002`, which is of 2024 | `BX0000000002` never appears in search; the scenario's ineligible and out-of-radius props never appear as comparables |
| Brazoria | `000000010013` at `100 MAIN ST`, ZIP 77515 | 6 homes in one completed 2025 snapshot: the subject, `000000020001`–`03`, `000000030001` and `000000030002` | `000000030001` (outside radius) and `000000030002` (no coordinates) never appear as comparables |

The seed has **no** assessment history, tax-unit rates, exemptions or recorded Harris source year.
Pages that depend on those show their "unavailable" notices. That is the expected state, not a
bug. For a change to Harris or Brazos history, run `verify.sh seed-history`; for one to the Harris tax figures, the
cap explanation or anything that needs a source year, run `verify.sh seed-tax`. What they add is listed
in [`features/protest-report.md`](features/protest-report.md). A change that needs any other rows
needs a seed change, which goes in `scripts/seed.py`.

## Doctor

Run this first, and again whenever anything looks off:

```bash
.claude/skills/verify/scripts/verify.sh doctor
```

It checks that this project's `taxprotest-dev` container is running, that its port is
published by that container (not someone else's server), that `/healthz/` (database) and `/`
return 200, that the seeded subject resolves, and that the Celery worker answers. It also prints the `/app` mount source and the
checkout HEAD, so you can confirm the instance serves the code you think it does. Exit code 0
means worth driving.

## Drive

**Browser** (the user path): use the Playwright MCP tools (`browser_navigate`, `browser_type`,
`browser_click`, `browser_snapshot`, `browser_take_screenshot`). The in-app browser pane
(`mcp__Claude_Browser__*`) works too for reading and clicking.

- Target elements with Playwright role selectors built from the accessible names this repo
  renders, e.g. `role=textbox[name="Street Name"]`, `role=button[name="Search Properties"]`,
  `role=link[name="⚖ Protest Analysis"]`, `role=combobox[name="Min Match Score"]`.
- Snapshot refs (`e46`) go stale after the first paint, because Tailwind loads from
  `cdn.tailwindcss.com` and restyles the page. A fill against a ref from the first snapshot
  can time out. Role selectors don't have this problem.
- Tailwind comes from that CDN, so the browser needs internet access. Without it the pages still
  work but look unstyled.
- Playwright may only write files under the checkout the session started in, normally the main
  one, where `verify.sh evidence` makes its directory. Pass `filename` as the full path it
  printed, plus the file's name. If Playwright refuses that path, save under its own checkout and
  move the file.

**HTTP** (exports, PDFs, status codes): `curl -s -D - http://127.0.0.1:18020/<path>`. Use it
for files a user downloads and for asserting response codes. It does not replace driving the
page for anything a user sees.

The feature map in [`features/README.md`](features/README.md) has one recipe per user-facing
feature. Read the matching file before driving.

## Evidence

```bash
dir="$(.claude/skills/verify/scripts/verify.sh evidence harris-search)"
```

Put everything for one proof in that directory, `.scratch/verify/<UTC>-<name>/` in the main
checkout, which git ignores. Name it after the feature and the change.

- **Exercise the real user path.** Type into the form and click its buttons, then follow the
  links on the page. Don't call views, adapters or the ORM directly, and don't build URLs the
  UI wouldn't produce, except to check a response code.
- **Capture the action and the result.** Save an accessibility snapshot
  (`browser_snapshot` with `filename`) and a full-page screenshot both before and after the
  interaction. Record the URL the page landed on, which carries the submitted query.
- **Check side effects.** Exports and PDFs are files: save the body with
  `curl -o "$dir/<name>.csv"` along with its headers (`-D "$dir/<name>.headers"`), then
  assert the content type and the rows. The public pages read data and never write it, so they
  have no database side effects to check. Admin tasks do: check `Imports` and the public page.
- **Use negative cases from the seed.** A proof that rows appear is stronger when it also shows
  the excluded rows (table above) are absent.
- **Before and after.** To show the old behaviour, run the same steps on an instance of the base commit:
  `git worktree add --detach ../<name>-base origin/main` from your worktree, then
  `../<name>-base/.claude/skills/verify/scripts/verify.sh up`. Your changes stay in place meanwhile.
  Afterwards run its `verify.sh down`, then `git worktree remove ../<name>-base`.
- **No mocks**, with one exception. The instance is the real app against a real Postgres, and only the
  data is synthetic. In `address-points.sh`, stand-ins also answer for the two public services.
- Playwright also writes snapshots and console logs to `.playwright-mcp/` in the checkout.
  Treat it as harness scratch, not evidence; git ignores it.

## Cleanup

```bash
.claude/skills/verify/scripts/verify.sh down
```

`down` removes only this project's containers, network and postgres volume (`down -v` on
`tpverify-<checkout>`). It never touches `taxprotest-*` containers. Proofs survive it, and
removing the worktree too, in the main checkout's `.scratch/verify/`. Close the Playwright browser
(`browser_close`) when done. Never kill containers or processes by name. Leave the image: `scripts/dc`
and other checkouts use it too.
