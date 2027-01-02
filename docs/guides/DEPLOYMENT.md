# Deployment Guide

This project deploys automatically to a Linux production server via GitHub
Actions after CI passes for a push to `main`. The Deploy workflow runs only when
the CI run for that commit succeeds, and skips the deploy if `main` has already
moved to a newer commit, which deploys after its own CI run. The CI run takes
seconds when the same files already passed on the branch (`docs/guides/WORKTREES.md`).
The workflow SSHes
into the server, fetches only the target deployment module, and runs it. That
module owns the revision snapshot, checkout update, classification, rebuild, and
readiness verification.

## 1. Server prerequisites

The remote server must have:

- A recent Linux distribution (Ubuntu 22.04+ or equivalent)
- **Git** (`apt install git`)
- **Docker Engine** 24+ with the **Compose v2 plugin** (`docker compose`)
- An unprivileged user (`SERVER_USER`) that owns the project directory
  and can invoke `docker compose` without `sudo`

## 2. Grant non-root Docker access

The deploy user must be able to run `docker compose` without root. The
canonical way is to add the user to the `docker` group:

```bash
sudo usermod -aG docker "$SERVER_USER"
# log out and back in, or:
newgrp docker
```

Verify:

```bash
sudo -u "$SERVER_USER" docker compose version
```

> If the server uses **rootless Docker** (e.g. `dockerd-rootless`),
> grant access to the per-user socket (`DOCKER_HOST=unix:///run/user/<uid>/docker.sock`)
> instead. The deploy script does not require any specific mode; it
> just shells out to `docker compose`.

## 3. Generate a deploy SSH key

Generate an ed25519 key on the server (or anywhere; only the private key
matters):

```bash
ssh-keygen -t ed25519 -C "github-deploy" -f ~/.ssh/github_deploy -N ""
```

Authorize the public key for `SERVER_USER`:

```bash
ssh-copy-id -i ~/.ssh/github_deploy.pub "$SERVER_USER@$SERVER_HOST"
```

Test:

```bash
ssh -i ~/.ssh/github_deploy "$SERVER_USER@$SERVER_HOST" 'docker compose version && git --version'
```

The server's SSH host key will be picked up automatically by the workflow
via `ssh-keyscan`; no manual `known_hosts` editing required.

## 4. Register GitHub repository secrets

In the GitHub repository, navigate to
**Settings → Secrets and variables → Actions → New repository secret**
and create the following five secrets:

| Secret | Example value | Description |
|---|---|---|
| `SERVER_HOST` | `203.0.113.10` | Hostname or IP of the production server. |
| `SERVER_USER` | `deploy` | SSH user that owns `$PROJECT_PATH`. |
| `SERVER_PORT` | `22` | SSH port (use a non-default port if you changed it). |
| `SSH_PRIVATE_KEY` | *(full key including `-----BEGIN ...` and `-----END ...` lines)* | The private half of the key generated in step 3. |
| `PROJECT_PATH` | `/srv/taxprotest` | Absolute path to the project working tree on the server. The server's `.env` file must already exist at this path. |

### Optional: skip a specific push

Add `[skip deploy]` to the start of a commit message to bypass the
deploy for that commit without disabling the action. CI still runs.

## 5. First-time deployment

```bash
# On the server, as $SERVER_USER
git clone <repo-url> "$PROJECT_PATH"
cd "$PROJECT_PATH"
# Copy or create the .env file at $PROJECT_PATH/.env with the
# production secrets (POSTGRES_PASSWORD, DJANGO_SECRET_KEY, ALLOWED_HOSTS, etc.)
# and COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml. With the link below,
# plain `docker compose` commands then use the production definitions from the
# checkout root and from its subfolders. Without them they recreate the live postgres.
ln -s docker-compose.prod.yml docker-compose.override.yml

# The database volume is external, so Compose never deletes it. Create it once,
# named <Compose project>_pgdata; the project is the checkout's directory name
# in lower case.
docker volume create "$(basename "$PWD" | tr '[:upper:]' '[:lower:]')_pgdata"

# The reverse proxy's network, media_proxy, is external too and must exist before the
# first deploy. The proxy's own stack normally creates it. This creates it otherwise.
docker network inspect media_proxy > /dev/null 2>&1 || docker network create media_proxy

# Trigger a manual deploy by running the CI workflow on main from the GitHub
# Actions tab (workflow_dispatch); Deploy follows when it passes. Or push a
# commit to main.
```

On an empty database, the first start of `web` imports the Harris data before the site answers. Follow
it on the server with `docker compose logs -f web`; the import has ended when the log says
`Starting web server...`. The site then starts even if the import failed: see
[Import Issues](SETUP.md#import-issues).

The first deploy can therefore time out while the import goes on. That does not stop the import. Once
the import has ended, run the CI workflow on `main` by hand, as the
[Troubleshooting](#7-troubleshooting) row on a running import says, so that the deploy is recorded as
complete.

The first import is published without a review, so search finds its homes once it has ended. Create a
superuser for Django admin, which later imports can need: see [Data imports](../../README.md#data-imports).

```bash
docker compose exec web python manage.py createsuperuser
```

## 6. What `scripts/deploy.sh` actually does

1. Verifies `git` and `docker compose` are available; exits hard if not.
2. Reads `.deploy-state/last-complete-revision`, the last
   deployment-complete revision, then fetches `origin/main` as the target.
   The first run, an invalid marker, or non-linear history selects **FULL**.
3. Captures that revision pair before changing the checkout. When the pair needs
   a **FULL** deploy (step 5), it first asks the running site for a running import
   with `python manage.py check_running_imports`. A full deploy would replace the
   code under that import and kill its container, so it waits up to 10 minutes for
   the import to end, then fails with nothing changed. When neither the web nor the
   worker container can answer and no import was seen, the deploy goes ahead with a
   warning, because it may be the one that repairs the site. An import that starts after this check is still cut off.
   Then it fast-forwards a clean checkout to the target or resets it hard to the target when it cannot
   fast-forward cleanly.
4. Re-executes the target revision's `scripts/deploy.sh` with the captured
   revision pair, so a deployment-policy change takes effect in the deployment
   that delivers it. The Action starts from the fetched target module for the
   same reason, including during this rollout's bootstrap.
5. Classifies the pair as one of:
    - **FULL** — any changed path that SKIP does not cover, such as `docker-compose.yml`,
      `docker-compose.prod.yml`, `Dockerfile`, anything in `requirements/`,
      `taxprotest/settings.py`, Django migrations, `counties/harris/models.py`,
      `counties/brazos/models.py`, templates, or static files. ETL and parser code is
      FULL too, because the long-lived processes can import it.
    - **SKIP** — every changed path matches `SKIP_PATTERNS` in `scripts/deploy.sh`.
      No container restart. `SKIP_PATTERNS` covers `docs/`, Markdown files anywhere,
      every `tests/` folder and `conftest.py` at any depth, `.github/`, `.claude/`,
      `.agents/`, `LICENSE`, `.pre-commit-config.yaml`, the `var/` directories, and the
      developer tooling it names (such as `scripts/dc` and the `Makefile`). Any other
      path is **FULL**, including root configuration such as `pytest.ini`, `mypy.ini`,
      `pyproject.toml`, `.env.example` and `.gitignore`. Only paths count, not contents:
      a change to nothing but a comment in a runtime file is **FULL**.
6. For **FULL**, runs `docker compose up -d --build`, waits for the web
   process to return success from `/readiness/`, runs `check_deployment_readiness`
   in it (core tables, unapplied migrations, Celery beat tasks and static files),
   then removes dangling images, and development images that are older than 7 days and that no
   container uses. When only that clean-up fails, the deploy warns and succeeds.
7. Writes the target revision to the marker only after **FULL** passes
   both readiness checks or **SKIP** completes. A build or readiness failure leaves
   the prior marker in place for safe recovery on the next run. After a readiness
   failure the new containers are already running.

Migrations and `collectstatic` are intentionally **not** run here;
`scripts/entrypoint.sh` runs both when the web container starts. The image also
holds a `collectstatic` result, but production mounts the checkout over `/app`,
which hides it.

A path that `SKIP_PATTERNS` does not match is **FULL**, which is
deliberate: an unrecognised path is assumed to matter. `deploy.sh` itself is
one of those, so editing the deployment module triggers a full rebuild. A
failure to list the changed files also selects **FULL**, and a moved file counts
under its old path as well as its new one.

### Seeing the state of production

`scripts/production-status` prints the open candidates, a running import, what each county has published, its
tax rates, and whether the pages answer. On the server it asks the site directly. Elsewhere it starts the
workflow **Production status**, which uses the same secrets to run `.github/scripts/report-production` on the
server. You can also start that workflow from the Actions tab. Its log is public, so the script prints no error
text, and nothing may be added to it that names an owner, an account or an address.

The workflow runs the script of the deployed checkout, so a change to it counts once it is deployed. If
`authorized_keys` on the server limits the deploy key to known commands, allow this one too, exactly as it is
here with your `$PROJECT_PATH`, beside the commands that `deploy.yml` sends:

```bash
cd '$PROJECT_PATH' && bash .github/scripts/report-production
```

## 7. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `Permission denied` running `docker compose` on the server | `$SERVER_USER` not in the `docker` group | `sudo usermod -aG docker $SERVER_USER` and re-login |
| Workflow fails at `Validate SSH connectivity` | Wrong host/port/key/secret | Re-check secrets; re-test `ssh -i ~/.ssh/github_deploy -p $PORT $USER@$HOST` from a workstation |
| `scripts/production-status` says that its run `ended with failure`, or the workflow **Production status** fails, and the log of that run says `command refused` | The server limits the deploy key to known commands, and the one of this workflow is not among them | Allow that command ([Seeing the state of production](#seeing-the-state-of-production)) |
| Checkout is reset during a deploy | The checkout has local commits, tracked edits, or non-linear history | Expected recovery behavior: the deployment module resets tracked Git content to the fetched target. Keep server configuration in ignored files such as `.env`. |
| First deploy performs a full rebuild | No deployment-complete revision exists yet | Expected bootstrap behavior; successful completion creates `.deploy-state/last-complete-revision`. |
| Deploy times out waiting for `/readiness/` | The first import into an empty database is still running ([First-time deployment](#5-first-time-deployment)), or the web process, database, or Redis did not become ready | Inspect `docker compose logs web postgres redis`. If the first import is running, let it end, then run the CI workflow on `main` by hand, as the next row says. The recorded deployment-complete revision stays as it was, so the next deploy retries safely. After a first deploy that failed there is none yet, and the next deploy is a full one again. |
| Deploy fails with `a running import did not end in time; nothing was changed` | An import ran for longer than the 10 minutes a deploy waits | When the import has ended (`docker compose exec web python manage.py check_running_imports`), run the CI workflow on `main` by hand (`workflow_dispatch`); Deploy follows when it passes. Re-running the failed Deploy run deploys nothing once `main` has moved on. Neither deploys while the newest commit on `main` starts with `[skip deploy]` |
| First deploy fails with `set -euo pipefail` and a cryptic line | `docker compose` plugin missing on the server | Install Compose v2: `apt install docker-compose-plugin` |
| Workflow fails instantly (0s) with "This run likely failed because of a workflow file issue" and no job is created | The workflow references a context where it is not allowed — `secrets` in `jobs.<id>.name`, for example. Schema validation happens before any job exists, so there are no step logs to read | Validate the file; keep `secrets.*` to `steps`, `env`, and `with` |
| `Set up SSH key` hangs the full `ssh-keyscan` timeout, then fails | Nothing reached the server's SSH port from the public internet. Testing from your own LAN proves little — most routers hairpin internal traffic on a path that outside traffic never takes | Test from off-network (phone on cellular). Check for a second NAT (ISP modem in front of the router) and for CGNAT |
| Public site 502s after a rebuild while `curl 127.0.0.1:8020` works | The web container is not on the reverse proxy's network. nginx-proxy-manager resolves the upstream **by container name**, so `container_name: taxprotest-web` and the `media_proxy` network membership in `docker-compose.prod.yml` are both load-bearing | Both are declared in compose; a one-off `docker network connect` does **not** survive recreation |
| `/admin/` returns 500 with `Missing staticfiles manifest entry` while public pages work | `staticfiles/staticfiles.json` is missing from the checkout, or web started before it was written | `docker compose exec web python manage.py collectstatic --noinput`, then `docker compose restart web`; if it recurs, look for the `collectstatic` warning in the web log |
| The built image is tens of GB | Something large is in the build context. A recursive `chown -R /app` then doubles it into a second layer | Check `du -sh /app/*` inside the image (`docker run --rm --entrypoint sh <image> -c '...'`) and exclude it in `.dockerignore`; prefer `COPY --chown` over a later `chown -R` |

### A note on the prod compose override

`docker-compose.prod.yml` overrides `docker-compose.yml` **by service key**. A key
that does not exist in the base file adds a *new* service instead of overriding
one — which is how this project once ran two PostgreSQL containers against the
same `pgdata` volume simultaneously. List-valued fields (`ports`, `volumes`)
also *merge* rather than replace, so anything meant to be removed in production
needs an explicit `!override`.

After changing either compose file, check what actually renders before deploying:

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml config --services
```

---

## 8. Reverse Proxy & Domain Configuration

When deploying behind an external reverse proxy (e.g. Nginx, Nginx Proxy Manager, Traefik, Caddy):

### Network & Port Bindings
- Compose exposes the web service on host port `8020` and binds the container to port `8000`.
- In production (`docker-compose.prod.yml`), the web container connects to an external network (e.g. `media_proxy`) with fixed `container_name: taxprotest-web` so upstream proxies can route to `http://taxprotest-web:8000` or `http://127.0.0.1:8020`.

### Environment Settings (`.env`)
```bash
ALLOWED_HOSTS=property.yourdomain.com,localhost,127.0.0.1
CSRF_TRUSTED_ORIGINS=https://property.yourdomain.com
USE_X_FORWARDED_HOST=1
ENABLE_SECURE_PROXY_SSL_HEADER=1
FORCE_SECURE_COOKIES=1
```

`docker-compose.prod.yml` also sets `TRUST_X_REAL_IP=1`, unless `.env` has another value: see
[Request limits and the admin login lockout](#request-limits-and-the-admin-login-lockout).

### Logs
In production, web, worker and beat log to the host's systemd journal, so their logs outlive the
container. `docker compose logs web` shows the current container's; for earlier ones:
```bash
journalctl CONTAINER_NAME=taxprotest-web --since "2 hours ago"
```

### Proxy Headers
Ensure the reverse proxy forwards the protocol and host headers:
```nginx
proxy_set_header Host $host;
proxy_set_header X-Real-IP $remote_addr;
proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
proxy_set_header X-Forwarded-Proto $scheme;
proxy_set_header X-Forwarded-Host $host;
```

`X-Real-IP` must be the visitor's address, and the proxy must replace what a visitor sent there. The
[request limits](#request-limits-and-the-admin-login-lockout) count by it when `TRUST_X_REAL_IP=1`. Without
both, every visitor counts as one, because all requests reach `web` from the address of the proxy.

### Request limits and the admin login lockout

One visitor can send this many requests in a minute, counted over all three counties. What comes after that
gets the status 429 with `Retry-After` until the next minute of the clock. `/healthz/`, `/readiness/`, the
About page, static files and Django admin have no such limit.

| Variable in `.env` | Default | Pages |
|---|---|---|
| `SEARCH_REQUESTS_PER_MINUTE` | 60 | Property search |
| `REPORT_REQUESTS_PER_MINUTE` | 30 | Comparables, the protest report, and its CSV and PDF files, all together |
| `EXPORT_REQUESTS_PER_MINUTE` | 5 | CSV export of the search results |

The admin login refuses a username from one address after failed attempts, also with the right password. It
says the same whether or not the username exists. A successful login clears the failures before it.

| Variable in `.env` | Default | Meaning |
|---|---|---|
| `ADMIN_LOGIN_FAILURES` | 5 | This many failed attempts start a lockout |
| `ADMIN_LOGIN_FAILURE_MINUTES` | 15 | They count when they are within this time |
| `ADMIN_LOGIN_LOCKOUT_MINUTES` | 15 | How long the lockout lasts after the last of them |

None of these needs to be in `.env`. `0` for a number of requests or failures switches that limit off. After a
change, run `docker compose up -d web`, which recreates `web`. To end every lockout at once:

```bash
docker compose exec web python manage.py shell -c "from django.core.cache import cache; cache.clear()"
```

**Who a visitor is.** With `TRUST_X_REAL_IP=1`, which is the default of `docker-compose.prod.yml` only, the
address in `X-Real-IP`; an IPv6 address counts for its whole /64 network. Without it, or when the header holds
no address, the address of the connection. Keep it off where somebody can reach port 8000 or 8020 without
passing the proxy, because they could name any address. `X-Forwarded-For` is never used.

**Where it is counted.** All workers of `web` count together in Redis, at `CACHE_URL`. Compose sets that to
database 1 of the `redis` service, because Celery's queue is in database 0 and emptying the cache empties its
whole database. When Redis does not answer, requests and logins go through without a limit, and the log of `web`
has the warning `Redis does not answer`. Each worker then tries Redis again after 30 seconds.

To check on the server that visitors are told apart, look at the counters of the last two minutes. Each line
ends with an address and the number of the minute. More than one visitor but only the proxy's private address
means that `TRUST_X_REAL_IP` is not on in `web` (`docker compose exec web printenv TRUST_X_REAL_IP` prints what
it has), or that `X-Real-IP` does not arrive or holds more than an address:

```bash
docker compose exec redis redis-cli -n 1 --scan --pattern '*requests:*'
```

---

## 9. Updating Python packages

`requirements/` holds two hand-edited lists and the lock generated from each. Images install only
the exact versions and hashes in the locks, so a rebuild changes no package until a lock does.

| List (edit this) | Lock (generated) | Installed in |
|---|---|---|
| `runtime.in`: what the application needs | `runtime.txt` | production and development images |
| `dev.in`: test, lint and type tools | `dev.txt`, which repeats every runtime package at the same version | development image |

Dependabot opens one pull request a month that updates both locks, except `black`, `ruff` and
major Django versions. The maintainer merges it. **Merging an update deploys it to production**
with a full rebuild, so time it as a release.

### Changing a lock by hand

Edit the `.in` file if the list or a version limit changes, then run the lock command and commit
everything in `requirements/`:

```bash
scripts/dc scripts/lock-requirements                            # after editing an .in file
scripts/dc scripts/lock-requirements --upgrade-package <name>   # a newer version of one package
scripts/dc scripts/lock-requirements --upgrade                  # newer versions of everything
```

`docker compose run --rm taxprotest-dev scripts/lock-requirements` works too. Without an option,
the command keeps every locked version the lists still allow. The next `scripts/dc` command builds
a development image from the new locks. If `uv` itself was upgraded, run the command once more
then: CI checks the locks with the new version.

CI fails when a lock does not match its list. It also imports, in the production image, every
package the application uses, so one listed only in `dev.in` by mistake fails there.

### Rules

- **`black` and `ruff`** are pinned exactly in `dev.in`. Change the pin and the matching `rev` in
  `.pre-commit-config.yaml` together, then run the lock command. `test_precommit_versions.py`
  fails if only one moves.
- **`geopandas`, `shapely`, `pyproj`, `numpy` and `pandas`** can change what an import computes.
  Before merging an update to one, load the same GIS archive with the old and the new version and
  compare the coordinates and counts. If stored evidence changes, the merge follows the release
  rule in ADR-0024: no candidate of that county may be awaiting review or approved, and held
  candidates are prepared again afterwards. An approved one that is marked `out of date` does not count,
  because it can never be published.

### When a bad lock stops the development image from building

The lock command runs in that image, so restore the last good locks first:

```bash
git restore --source=origin/main requirements/runtime.txt requirements/dev.txt
```

`scripts/dc` then uses the image it built from those locks. Correct the `.in` file and run the lock
command again. Do the same if the command fails after writing only one of the two locks.

---

## 10. Updating the base images

Each external `FROM` image in the `Dockerfile`, and the one in `scripts/tests/Dockerfile`, is named by an exact version tag and a digest, such as
`python:3.14.11-slim-trixie@sha256:...`. A rebuild uses the same Python, Rust and Debian release until
a commit changes the line. The Debian packages installed with `apt-get` are not locked and still move
with each uncached build. CI keeps its development image in GitHub's registry as `taxprotest-dev` and
reuses it until the UTC day ends or a file that goes into it changes. A job that gets none from there
builds its own (`.github/scripts/dev-image`). The stored images are public, as the repository is.
`postgres` and `redis` in `docker-compose.yml` are not pinned: changing the
Postgres image recreates the live database container.

Dependabot opens one pull request a month that updates the images in both files, tags and digests together. The
maintainer merges it. **Merging an update deploys it to production** with a full rebuild and a
restart of the site, so time it as a release.

### Before merging an update

- CI must pass. It builds the production image and imports `hcad_fast` in it, and
  `test_base_image_pins.py` fails if an image has no digest, the images are not on the same Debian
  release, the Python tag does not name the version its digest runs, or `scripts/tests/Dockerfile` names
  another Python image than the `Dockerfile`.
- Dependabot never proposes a new Python minor version or a new Debian release. Those are upgrades
  made by hand, below.
- Dependabot may not report an image that was rebuilt with Debian security fixes under the same version
  tag. To take one without waiting for the next Python or Rust release, follow the steps below, keep the
  tag and change only the digest.

### Changing an image by hand

1. Find the digest of the new tag. This prints the digest of the multi-platform index, which is the
   one to use; `docker images --digests` shows the same one after a `docker pull`:

   ```bash
   docker buildx imagetools inspect python:3.14.11-slim-trixie --format '{{.Manifest.Digest}}'
   ```

2. Change the tag **and** the digest on the `FROM` line. Docker ignores the tag when there is a digest,
   so a new tag alone changes nothing. For the Python image, make the same change in
   `scripts/tests/Dockerfile`, also when only the digest changes.
3. Check that both images still have the same Debian release and glibc. `hcad_fast` is built in the Rust
   image and runs in the Python image, and may not load if the Rust image has the newer glibc:

   ```bash
   grep -oE '[a-z]+:\S+@sha256:[0-9a-f]+' Dockerfile | while read -r image; do
     docker run --rm --entrypoint sh "$image" -c '. /etc/os-release; echo "$PRETTY_NAME"; ldd --version | head -1' </dev/null
   done
   ```

4. Run the tests with `scripts/dc`, which builds a development image from the new `Dockerfile`, and
   `scripts/dc shell-tests`, which builds its own from the other one.

A new **Debian release** changes the two external `FROM` lines of the `Dockerfile` and the one in
`scripts/tests/Dockerfile` in one commit. A new **Python minor version** also
changes `python_version` in `mypy.ini`, `--python-version` in `scripts/lock-requirements`, the
`python-version` of the Rust checks in `.github/workflows/ci.yml`, and the package locks (section 9).

To go back, revert the commit that changed the images.
