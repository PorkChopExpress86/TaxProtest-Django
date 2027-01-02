# Setup Guide - TaxProtest-Django

Complete installation and configuration guide for setting up the TaxProtest-Django application.

## Table of Contents

- [Quick Start](#quick-start)
- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Configuration](#configuration)
- [Docker Services](#docker-services)
- [Initial Data Import](#initial-data-import)
- [Production Deployment](#production-deployment)
- [Troubleshooting](#troubleshooting)

## Quick Start
To set up the project for development, run the setup script:
```bash
./scripts/setup.sh
```
It creates `.env`, builds and starts the containers, waits until they have run the migrations, and
offers to create a superuser. It ends with an error when the start or the migrations fail. On an empty
database the first start also downloads and imports the Harris data, and the site answers only once
that import has ended. Follow it with `docker compose logs -f web`. That first import is published
without a review, so search then finds its homes.

If the first import fails, the site starts without Harris homes, and `docker compose logs web` shows the
reason. The next start of `web` tries again, unless a candidate waits or the county writer must be recovered
first: see [Import Issues](#import-issues).

To set up a server, see [First-time deployment](DEPLOYMENT.md#5-first-time-deployment) instead.


## Prerequisites

### Required Software

**Docker & Docker Compose:**
```bash
# Install Docker (Ubuntu/Debian)
curl -fsSL https://get.docker.com -o get-docker.sh
sudo sh get-docker.sh
sudo usermod -aG docker $USER

# Install Docker Compose
sudo apt-get install docker-compose-plugin

# Verify installation
docker --version
docker compose version
```

**For MacOS:**
- Install Docker Desktop from https://www.docker.com/products/docker-desktop

**For Windows:**
- Install Docker Desktop from https://www.docker.com/products/docker-desktop
- Enable WSL2 backend
- Run the `scripts/` commands in Git Bash, and write `python` where this guide says `python3`.
  [What differs on Windows](WORKTREES.md#on-windows) lists the scripts that do not work there yet
- Check the memory that Docker's virtual machine has, which can be much less than the computer's:
  `docker info --format '{{.MemTotal}}'` prints it in bytes. To raise it with the WSL2 backend, set
  `memory=12GB`, for example, under `[wsl2]` in `%UserProfile%\.wslconfig`, quit Docker Desktop, run
  `wsl --shutdown` and start Docker Desktop again. With another backend the limit is in Docker Desktop
  under Settings > Resources. Both ways stop all running containers
- A virtual environment is optional and serves only the editor: run `pip install -r requirements/dev.txt`
  in one made with standard Python, not the free-threaded build (`3.15t`). Run the tests and code
  checks in Docker with `scripts/dc`. It has a database of its own: the Django commands in this guide run
  in the started containers with `docker compose exec web`

### System Requirements

- **RAM:** 4GB minimum, 8GB recommended, for Docker itself. For the memory and disk of a full Brazoria
  import, see [BRAZORIA.md](BRAZORIA.md)
- **Disk Space:** 10GB minimum, 20GB recommended
- **CPU:** 2+ cores recommended
- **OS:** Linux, macOS, or Windows 10/11 with WSL2

## Installation

### 1. Clone Repository

```bash
git clone https://github.com/PorkChopExpress86/TaxProtest-Django.git
cd TaxProtest-Django
```

### 2. Create Environment File

```bash
python3 scripts/env_setup.py
```

`scripts/env_setup.py` copies `.env.example` to `.env` when there is none, and generates
`DJANGO_SECRET_KEY` and `POSTGRES_PASSWORD` wherever they are missing, blank or still
`change-me`. Other values and comments are kept, the file is written with mode 0600, and no
secret is printed. It is safe to run at any time.

To replace the generated secrets, for example after one leaks:

```bash
python3 scripts/env_setup.py --rotate                     # both
python3 scripts/env_setup.py --rotate POSTGRES_PASSWORD   # just one
# Production stack: always name both files
python3 scripts/env_setup.py -f docker-compose.yml -f docker-compose.prod.yml --rotate
```

Never pass `docker-compose.prod.yml` alone: Compose rejects it without the base file. The script then
prints Compose's error and stops, with `.env` and the database unchanged.

Postgres reads `POSTGRES_PASSWORD` only when it creates the `pgdata` volume, so rotation
first changes the database role's password (the `postgres` service must be running) and
leaves `.env` unchanged if that fails. It then recreates the running app services, including
those that keep restarting, so they use the new values. A new `DJANGO_SECRET_KEY` signs everyone out. Pass `--no-restart` to
print the recreate command instead. The Django admin password is stored in the database:
change it with `docker compose exec web python manage.py changepassword <username>`.

If `.env` is missing but the `pgdata` volume exists, the script creates no `.env`, because a new password
might not match the database's. It then says how to go on.

**Required `.env` variables** (Compose refuses to start without `POSTGRES_PASSWORD`; without
`DJANGO_SECRET_KEY` it only warns, and the containers stop with an error):
```bash
DJANGO_SECRET_KEY=<your-generated-key-here>
POSTGRES_PASSWORD=<set-a-strong-postgres-password>
```

`POSTGRES_USER` and `POSTGRES_DB` default to `taxprotest`. `docker-compose.yml` builds `DATABASE_URL` (host `postgres`) and the Celery broker/result URLs (`redis://redis:6379/0`) from these values, so you do not set them in `.env`. See `.env.example` for the remaining optional settings, including `DEBUG` and `ALLOWED_HOSTS`.

### 3. Build and Start Services

```bash
# Build Docker containers
docker compose build

# Start all services
docker compose up -d

# View logs
docker compose logs -f
```

Services will start on:
- **Django:** http://localhost:8020
- **PostgreSQL:** 127.0.0.1:6385
- **Redis:** 127.0.0.1:6379

PostgreSQL and Redis are there soon. On an empty database this start also begins the first Harris
import, and Django answers only once that import has ended: see [Quick Start](#quick-start).

### 4. Wait for the Migrations and Create a Superuser

The containers run the database migrations as they start, so only wait for them. This check changes
nothing. It exits 0 once every migration has run; until then it fails, so repeat it:

```bash
docker compose exec web python manage.py migrate --check && echo "Migrations have run"
```

Then create a superuser for admin access:

```bash
docker compose exec web python manage.py createsuperuser
```

### 5. Verify Installation

Once the first import has ended, visit http://localhost:8020 - you should see the property search page.
Until then the site does not answer, which is expected on a first start. If the import succeeded,
search finds its homes. If it failed, see [Import Issues](#import-issues).

> [!TIP]
> **Alternative: Automated Setup**
> For development, you can run `./scripts/setup.sh` from the project root instead of steps 2 to 4.
> Both ways start the same import.
> To set up a server, see [First-time deployment](DEPLOYMENT.md#5-first-time-deployment).


## Configuration

### Django Settings

Edit `taxprotest/settings.py` for advanced configuration:

**Database:** `settings.py` defaults to SQLite and switches to PostgreSQL when `DATABASE_URL` is set. Compose sets it for every service, so the database is configured through `.env` (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`) rather than by editing `settings.py`.

**Celery:**
```python
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://redis:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", CELERY_BROKER_URL)
```

The schedule timezone (`America/Chicago`) is set in `taxprotest/celery.py`.

**Cache:** `CACHE_URL`, by default `redis://redis:6379/1`. `web` counts requests and failed admin logins there:
see [Request limits and the admin login lockout](DEPLOYMENT.md#request-limits-and-the-admin-login-lockout).

**Static Files:**
```python
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
```

### Celery Beat Schedule

Edit `taxprotest/celery.py` to customize automated task schedules:

```python
app.conf.beat_schedule = {
    # Monthly building data import
    'download-and-import-building-data-monthly': {
        'task': 'counties.harris.tasks_new.run_etl_pipeline',
        'kwargs': {'scope': 'building-only', 'strict': True},
        'schedule': crontab(
            day_of_week='tuesday',
            day_of_month='8-14',  # 2nd Tuesday
            hour=2,
            minute=0,
        ),
        'options': {'expires': 3600 * 12},
    },
    # Annual GIS update
    'download-and-import-gis-data-annually': {
        'task': 'counties.harris.tasks_new.run_etl_pipeline',
        'kwargs': {'scope': 'gis-only', 'strict': True},
        'schedule': crontab(
            month_of_year='1',  # January
            day_of_month='15',
            hour=3,
            minute=0,
        ),
        'options': {'expires': 3600 * 24},
    },
    # Weekly check for newer HCAD property files; it warns in Django admin and loads nothing
    'check-hcad-sources-weekly': {
        'task': 'counties.harris.tasks_new.check_hcad_sources',
        'schedule': crontab(
            day_of_week='monday',
            hour=6,
            minute=0,
        ),
        'options': {'expires': 3600 * 24},
    },
    # Weekly check for other BCAD files and tax rates than ours; it warns in the same way
    'check-bcad-sources-weekly': {
        'task': 'counties.brazos.tasks.check_bcad_sources',
        'schedule': crontab(
            day_of_week='monday',
            hour=6,
            minute=0,
        ),
        'options': {'expires': 3600 * 24},
    },
    # Weekly check for other Brazoria files than ours; it warns in the same way
    'check-brazoria-sources-weekly': {
        'task': 'counties.brazoria.tasks.check_brazoria_sources',
        'schedule': crontab(
            day_of_week='monday',
            hour=6,
            minute=0,
        ),
        'options': {'expires': 3600 * 24},
    },
    # Monthly removal of old import files, one entry for each county
    'clean-up-harris-import-sources-monthly': {
        'task': 'counties.common.tasks.cleanup_import_sources',
        'kwargs': {'county': 'harris'},
        'schedule': crontab(
            day_of_month='1',
            hour=4,
            minute=0,
        ),
        'options': {'expires': 3600 * 12},
    },
    'clean-up-brazos-import-sources-monthly': {
        'task': 'counties.common.tasks.cleanup_import_sources',
        'kwargs': {'county': 'brazos'},
        'schedule': crontab(
            day_of_month='1',
            hour=4,
            minute=0,
        ),
        'options': {'expires': 3600 * 12},
    },
    'clean-up-brazoria-import-sources-monthly': {
        'task': 'counties.common.tasks.cleanup_import_sources',
        'kwargs': {'county': 'brazoria'},
        'schedule': crontab(
            day_of_month='1',
            hour=4,
            minute=0,
        ),
        'options': {'expires': 3600 * 12},
    },
}
```

Beat keeps when it last sent each task in `/var/lib/celerybeat/celerybeat-schedule`, in the Docker volume
`beat_schedule`. `docker compose down` and a rebuild keep the volume, so a task that fell due while the
containers were down is sent at the next start. With a new, empty volume such a task waits for its next
turn. A beat that runs without Compose keeps the file in `taxprotest/var/`, unless
`CELERY_BEAT_SCHEDULE_FILENAME` names another place.

## Docker Services

### Service Overview

**web** - Django application
- Host port: 8020 (container port 8000)
- Depends on: postgres, redis
- Runs: migrations, `collectstatic`, a data check, then gunicorn (via `scripts/entrypoint.sh`)

**postgres** - PostgreSQL database
- Host port: 127.0.0.1:6385 (container port 5432)
- Data: Persisted in Docker volume `pgdata`
- User and password: `POSTGRES_USER` / `POSTGRES_PASSWORD` from `.env`

**redis** - Message broker
- Host port: 127.0.0.1:6379
- Used by: Celery for task queuing (database 0), and `web` to count requests and failed admin logins
  (database 1)

**worker** - Celery worker
- Processes: Background tasks
- Depends on: postgres, redis

**beat** - Celery Beat scheduler
- Schedules: Automated periodic tasks
- Data: When it last sent each task, in Docker volume `beat_schedule`, which `docker compose down` keeps
- Depends on: postgres, redis

### Managing Services

```bash
# Start all services
docker compose up -d

# Start specific services
docker compose up -d web postgres redis

# Stop all services
docker compose down

# Stop and remove volumes. Development only: this deletes the database, and beat's record of when
# each task last ran.
docker compose down -v

# View logs
docker compose logs -f web
docker compose logs -f worker
docker compose logs -f beat

# Restart a service
docker compose restart web

# Rebuild containers
docker compose up --build

# Check service status
docker compose ps
```

### Resource Limits

`docker-compose.yml` sets no resource limits. To add them:

```yaml
services:
  web:
    mem_limit: 2g
    cpus: '1.0'
  
  worker:
    mem_limit: 4g
    cpus: '2.0'
```

## Initial Data Import

On a new install, `web` starts the first Harris import by itself, as [Quick Start](#quick-start) says. So
wait for it, and then validate it.

### Step 1: Wait for the Automatic Import

```bash
docker compose logs -f web
```

The import has ended when the log says `Starting web server...`. The lines before that say how it ended.
If it failed, see [Import Issues](#import-issues).

### Step 2: Approve and Apply an Import That Is Held

The first import has no published homes to lose, so it is published at once: go on with step 3. A later
import whose comparison with the published homes needs a review
([ADR-0010](../adr/0010-property-publication-reviews-coverage-loss.md)) ends `awaiting_review` and publishes
nothing until you approve and apply it.

The `worker` container must be running, because it carries out both actions. Log in to Django admin at
http://localhost:8020/admin/ as a superuser
([step 4](#4-wait-for-the-migrations-and-create-a-superuser) creates one), and open "Import candidates".
The column "Next step" links to the page that does it:

1. **Approve it** with "Review and approve": choose "Approve coverage exception" in the form at the end of
   the page. This publishes nothing yet.
2. **Then apply it** with "Apply (publish)". This publishes it.

Each action runs as an import operation of its own. How it ended shows there, under "Imports" in Django
admin: wait until the approval has ended before you apply. An import that ended `blocked` cannot be
applied: treat it as one that failed.

### Step 3: Validate the Published Dataset

```bash
docker compose exec web python manage.py validate_data
```

This checks published rows only, so after a first import that failed it fails with "PropertyRecord table is
empty". Validation enforces the residential-only, data-ready contract:
- residential properties only
- active residential building records present
- bedroom and bathroom counts populated
- GIS coordinate coverage within tolerance (a house without coordinates stays searchable)

### Later Full Imports

```bash
docker compose exec web python manage.py import_all_data
```

This is not a step of a new install. If the first import failed, this command tries again without a
restart: see [Import Issues](#import-issues). While the candidate of an earlier import can still be
published, this makes a second candidate, and only one of the two can be published.

The command is refused while another Harris import runs. A later import is published at once only when its
candidate qualifies. One that ends `awaiting_review` must be approved and applied, as step 2 says:
see [Review before publishing](DATABASE.md#review-before-publishing-harris). Which year it loads is under
[Which year an import loads](DATABASE.md#which-year-an-import-loads-harris).

### Clean Up Older Mixed/Incomplete Rows (Older Databases Only)

```bash
# Preview cleanup
docker compose exec web python manage.py reconcile_property_data

# Apply cleanup to legacy mixed/incomplete rows
docker compose exec web python manage.py reconcile_property_data --apply
```

A new install does not need this. Use it when upgrading an older database that may still contain non-residential rows or residential records missing building or room-count data. `--apply` deletes those rows. Missing GIS data does not make a row incomplete.

### Import Progress Monitoring

```bash
# Watch the automatic import
docker compose logs -f web

# Watch imports that Celery runs
docker compose logs -f worker

# Count the published rows
docker compose exec web python manage.py shell -c "
from counties.harris.models import PropertyRecord, BuildingDetail, ExtraFeature
print(f'Properties: {PropertyRecord.objects.count():,}')
print(f'Buildings: {BuildingDetail.objects.count():,}')
print(f'Features: {ExtraFeature.objects.count():,}')
"
```

The counts show the result of an import, not its progress: they stay as they are until a candidate is
published. The `worker` log shows that a review or an apply ended or failed. "Imports" in Django admin has
its stored result, warnings and errors.

## Production Deployment

### Security Checklist

- [ ] Set `DEBUG=False` in `.env`
- [ ] Generate strong `DJANGO_SECRET_KEY`
- [ ] Configure `ALLOWED_HOSTS` and `CSRF_TRUSTED_ORIGINS` properly
- [ ] Use HTTPS (configure nginx/reverse proxy)
- [ ] Set up proper database backups
- [ ] Use strong PostgreSQL password
- [ ] Enable firewall rules
- [ ] Set up monitoring and logging
- [ ] Configure CORS if needed
- [ ] Review Django security settings

### Production Settings

There is no separate production settings file: `taxprotest/settings.py` reads these from `.env`.

```bash
DEBUG=0
# Keep 127.0.0.1: the readiness check in scripts/deploy.sh requests that host.
ALLOWED_HOSTS=yourdomain.com,www.yourdomain.com,localhost,127.0.0.1
CSRF_TRUSTED_ORIGINS=https://yourdomain.com,https://www.yourdomain.com
USE_X_FORWARDED_HOST=1
ENABLE_SECURE_PROXY_SSL_HEADER=1
FORCE_SECURE_COOKIES=1
```

Let the proxy redirect HTTP to HTTPS, as the Nginx example below does, and send any HSTS header. Or set
`ENABLE_SECURE_SETTINGS=1`: the app then redirects HTTP to HTTPS itself, except for the readiness check of
`scripts/deploy.sh`, and sends HSTS headers. Browsers remember those for a week, or for
`SECURE_HSTS_SECONDS`, and use only HTTPS for the site until then. The proxy must then send
`X-Forwarded-Proto`, and `ENABLE_SECURE_PROXY_SSL_HEADER=1` must be set: without both, every page redirects
forever.

See [Reverse Proxy & Domain Configuration](DEPLOYMENT.md#8-reverse-proxy--domain-configuration) for the
headers that the proxy must send, and
[Request limits and the admin login lockout](DEPLOYMENT.md#request-limits-and-the-admin-login-lockout) for how
many requests one visitor can send and when the admin login refuses a username. Behind a proxy all visitors
count as one until `TRUST_X_REAL_IP=1` is set. `docker-compose.prod.yml` sets it. With `docker-compose.yml`
alone, add it to `.env` only when nobody can reach port 8020 around the proxy: that file opens the port on every
network interface.

### Nginx Configuration Example

```nginx
server {
    listen 80;
    server_name yourdomain.com;
    return 301 https://$server_name$request_uri;
}

server {
    listen 443 ssl http2;
    server_name yourdomain.com;
    
    ssl_certificate /path/to/cert.pem;
    ssl_certificate_key /path/to/key.pem;
    
    location / {
        proxy_pass http://localhost:8020;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header X-Forwarded-Host $host;
    }
    
    location /static/ {
        # staticfiles/ is generated by collectstatic when the web container starts
        # Mount or copy from the web container, e.g. /path/to/staticfiles/
        alias /path/to/staticfiles/;
    }
}
```

### Database Backups

```bash
# Backup database
docker compose exec postgres pg_dump -U taxprotest taxprotest > backup_$(date +%Y%m%d).sql

# Restore database
docker compose exec -T postgres psql -U taxprotest taxprotest < backup_20251016.sql

# Automated daily backups (crontab). Create the backups/ folder first.
0 3 * * * cd /path/to/project && docker compose exec postgres pg_dump -U taxprotest taxprotest > backups/backup_$(date +\%Y\%m\%d).sql
```

## Troubleshooting

### Docker Issues

**Containers won't start:**
```bash
# Check Docker daemon
sudo systemctl status docker

# Check logs
docker compose logs

# Rebuild from scratch. Development only: `down -v` deletes the database, and beat's record of when
# each task last ran.
docker compose down -v
docker compose build --no-cache
docker compose up
```

After `down -v`, the next start imports the Harris data again, and the site answers only once that import
has ended: see [Quick Start](#quick-start).

**Permission denied:**
```bash
# Add user to docker group
sudo usermod -aG docker $USER
newgrp docker
```

### Database Issues

**Connection refused:**
```bash
# Check PostgreSQL is running
docker compose ps postgres

# Check logs
docker compose logs postgres

# Restart database
docker compose restart postgres
```

**Migrations fail:**
```bash
# Start again with an empty database. Development only: `down -v` deletes the database, and beat's
# record of when each task last ran.
docker compose down -v
docker compose up -d
```

The containers run the migrations as they start. `web` then imports the Harris data again, and the
site answers only once that import has ended.

### Import Issues

**Import stuck/slow:**
- Check disk space: `df -h`
- Check memory: `docker stats`
- Increase Docker memory limit
- Check network connection (for downloads)

**Import fails with errors:**
```bash
# The automatic import of a first start reports here
docker compose logs web

# Imports that Celery runs report here
docker compose logs worker

# Check disk space
df -h

# Verify downloaded files. Each import downloads into its own folder under .imports/
ls -lhR counties/harris/var/downloads/.imports/
```

After a first import that failed, the site runs without Harris homes. Once the cause is gone, try again in
one of two ways:

```bash
# Start web again, which imports again. The site answers once that import has ended.
docker compose restart web

# Or import while the site runs
docker compose exec web python manage.py import_all_data
```

If an import, an approval or an apply is refused with `Recovery required`, and again with the same id when
you try again, or the `web` log says `Recover the county writer`, an import operation stopped without
releasing the county writer. It was killed, for example, or `web` was stopped, or the database restarted.
The message has the id of that operation, in the `web` log as part of the recovery link. As a superuser,
open the operation with that id under "Imports" in Django admin and choose "Recover county writer". Go by
the id, because what was refused is listed there too, but only that operation has the link. Then try again.

A first import that failed or was stopped while it was being published leaves a candidate that is `prepared`.
`web` does not import again while that candidate waits: apply it, as
[step 2](#step-2-approve-and-apply-an-import-that-is-held) says, instead of importing again. If the
candidate is `awaiting_review`, approve it first.

If HCAD has not posted the year's files yet, see
[Which year an import loads](DATABASE.md#which-year-an-import-loads-harris).

For a later full import that failed, run `import_all_data` again. `import_building_data` loads buildings
only, and no property values.

### Performance Issues

**Web server slow:**
- Add database indexes if needed
- Check for missing data imports

**Worker memory issues:**
```yaml
# Set a worker memory limit in docker-compose.yml
worker:
  mem_limit: 4g
```

### Common Errors

**"No module named ..."**
```bash
# Rebuild containers
docker compose up --build
```

**"OperationalError: FATAL: database does not exist"**
```bash
# Create database
docker compose exec postgres createdb -U taxprotest taxprotest
```

Containers that started without the database keep restarting until it exists, and then run the
migrations. That can take up to about a minute, because Docker waits longer after each failed start.
Containers that were already running when the database was lost do not restart by themselves: run
`docker compose restart web worker beat`. `web` then imports the Harris data, and the site answers
only once that import has ended.

**"Port already in use"**
```bash
# Change port in docker-compose.yml
ports:
  - "8001:8000"  # Use port 8001 instead of 8020
```

## Getting Help

- Check [DATABASE.md](DATABASE.md) for data import issues
- Check [GIS.md](GIS.md) for location/mapping issues
- View logs: `docker compose logs -f`
- Check Django admin: http://localhost:8020/admin/
- Review the HCAD documentation in [docs/hcad_docs](../hcad_docs/HCAD_DATA_REFERENCE.md)

---

**Setup complete! 🎉** Once the first import has ended, visit http://localhost:8020 and search for a home.
