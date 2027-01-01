#!/usr/bin/env bash
# Throwaway verification instance of this checkout: own Compose project, own
# postgres volume, seeded data, Django runserver on a port of its own and a Celery worker.
#
# `up` takes the first free port from 18020, or VERIFY_PORT, and prints it. The other commands find it.
#
#   .claude/skills/verify/scripts/verify.sh up         # migrate, seed, serve; waits until usable
#   .claude/skills/verify/scripts/verify.sh doctor     # read-only: is this instance worth driving?
#   .claude/skills/verify/scripts/verify.sh seed-history   # add assessment history to the Harris and Brazos subjects
#   .claude/skills/verify/scripts/verify.sh seed-tax [<market> <taxed> <unit value>...]
#                                                      # add tax rows to the Harris subject
#   .claude/skills/verify/scripts/verify.sh seed-admin # add an admin user and print its login
#   .claude/skills/verify/scripts/verify.sh evidence <name>   # make and print an evidence directory
#   .claude/skills/verify/scripts/verify.sh url        # print the address of this checkout's instance
#   .claude/skills/verify/scripts/verify.sh logs       # seed, runserver and worker output
#   .claude/skills/verify/scripts/verify.sh exec <command...>    # run a command in the instance's app container
#   .claude/skills/verify/scripts/verify.sh down       # remove this instance and its database; keeps evidence
set -euo pipefail

skill_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
root="$(cd "$skill_dir/../../.." && pwd)"
# The Windows form (C:/...), which docker needs where `exec` below turns off Git Bash's conversion.
if command -v cygpath >/dev/null; then
  skill_dir="$(cygpath -m "$skill_dir")"
  root="$(cygpath -m "$root")"
fi
# scripts/worktree-done finds a running instance by this project name: change both together.
slug="$(basename "$root" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9\n' '-')"
project="tpverify-${slug}"
first_port=18020

# Fixed throwaway credentials: shell values win over any .env, so the main
# checkout's real settings never reach this instance.
export POSTGRES_USER=taxprotest POSTGRES_PASSWORD=verify POSTGRES_DB=taxprotest
export DJANGO_SECRET_KEY=verify-only-not-a-secret

compose() {
  docker compose -p "$project" --project-directory "$root" \
    -f "$root/docker-compose.yml" -f "$skill_dir/compose.verify.yml" \
    --profile devtools "$@"
}

use_port() {
  port="$1"
  base_url="http://127.0.0.1:${port}"
  export VERIFY_PORT="$port"
}

# The port this checkout's running instance has, or nothing.
published_port() {
  compose port taxprotest-dev 8000 2>/dev/null | sed -n 's/^127\.0\.0\.1:\([1-9][0-9]*\)$/\1/p' || true
}

# Start the containers. Returns 1 when another process has the port, and exits for any other failure.
start() {
  local output
  output="$(mktemp)"
  if compose up -d postgres redis taxprotest-dev 2>&1 | tee "$output"; then
    rm -f "$output"
    return 0
  fi
  if grep -qiE 'port is already allocated|address already in use|ports are not available' "$output"; then
    rm -f "$output"
    return 1
  fi
  rm -f "$output"
  exit 1
}

# Start them on the first free port. Another checkout can take a port that was free a moment ago, and
# has it for a while before its server answers.
start_on_free_port() {
  local candidate
  for ((candidate = first_port; candidate < first_port + 100; candidate++)); do
    use_port "$candidate"
    [ "$(http_status "$base_url/healthz/")" = 000 ] || continue
    if start; then return; fi
  done
  echo "No free port from $first_port to $((candidate - 1)). Set VERIFY_PORT to one." >&2
  exit 1
}

http_status() {
  curl -s -o /dev/null -w '%{http_code}' --max-time 5 "$1" || true
}

expect_200() {
  if [ "$1" = 200 ]; then
    echo "ok    $2 200"
  else
    echo "FAIL  $2 $1"
    return 1
  fi
}

doctor() {
  local ok=0 container mount
  container="$(compose ps -q taxprotest-dev 2>/dev/null | head -1)"
  if [ -z "$container" ]; then
    echo "FAIL  no running taxprotest-dev container in project $project (run: verify.sh up)"
    return 1
  fi
  echo "ok    project $project, container ${container:0:12}"

  mount="$(docker inspect -f '{{range .Mounts}}{{if eq .Destination "/app"}}{{.Source}}{{end}}{{end}}' "$container")"
  echo "info  /app is mounted from $mount (expected this checkout: $root)"

  if [ "$(compose port taxprotest-dev 8000 2>/dev/null)" = "127.0.0.1:${port}" ]; then
    echo "ok    port ${port} belongs to this instance"
  else
    echo "FAIL  port ${port} is not published by this instance"; ok=1
  fi

  local health index similar
  health="$(http_status "$base_url/healthz/")"
  index="$(http_status "$base_url/")"
  similar="$(http_status "$base_url/similar/HT0000000001/")"
  expect_200 "$health" "/healthz/ (database reachable)" || ok=1
  expect_200 "$index" "/" || ok=1
  expect_200 "$similar" "/similar/HT0000000001/ (seeded subject)" || ok=1
  if compose exec -T taxprotest-dev celery -A taxprotest inspect ping --timeout 5 >/dev/null 2>&1; then
    echo "ok    the Celery worker answers"
  else
    echo "FAIL  the Celery worker does not answer, so admin tasks stay queued (see: verify.sh logs)"; ok=1
  fi
  git -C "$root" log -1 --format='info  checkout HEAD %h %s' || true
  return "$ok"
}

# Read before a port is exported, because `up` alone chooses one.
asked_port="${VERIFY_PORT:-}"
case "${1:-}" in
  up | doctor | url) running_port="$(published_port)" ;;
  *) running_port="" ;;
esac
use_port "${asked_port:-${running_port:-$first_port}}"

case "${1:-}" in
  up)
    if [ -n "$asked_port" ] && [ "$(http_status "$base_url/healthz/")" != 000 ] && [ -z "$(compose ps -q taxprotest-dev 2>/dev/null)" ]; then
      echo "Port ${port} already answers and is not this instance. Set VERIFY_PORT to a free port." >&2
      exit 1
    fi
    # The image for this checkout's Dockerfile, locks and crates/, built here when it is missing.
    TAXPROTEST_DEV_IMAGE="$("$root/scripts/dc" image)"
    export TAXPROTEST_DEV_IMAGE
    if [ -n "$asked_port$running_port" ]; then
      start || exit 1
    else
      start_on_free_port
    fi
    echo "Waiting for migrate + seed + runserver on $base_url (minutes on a Windows bind mount) ..."
    deadline=$((SECONDS + 900))
    while [ "$SECONDS" -lt "$deadline" ]; do
      if [ "$(http_status "$base_url/similar/HT0000000001/")" = 200 ]; then
        echo "READY $base_url"
        exit 0
      fi
      if [ -z "$(compose ps -q --status running taxprotest-dev 2>/dev/null)" ]; then
        echo "taxprotest-dev exited before becoming ready:" >&2
        compose logs --tail 40 taxprotest-dev >&2
        exit 1
      fi
      sleep 2
    done
    echo "Timed out waiting for $base_url" >&2
    compose logs --tail 40 taxprotest-dev >&2
    exit 1
    ;;
  doctor)
    doctor
    ;;
  seed-history)
    compose exec -T taxprotest-dev python manage.py shell -v 0 -c \
      "exec(open('/app/.claude/skills/verify/scripts/seed_history.py').read())"
    ;;
  seed-tax)
    values=("${@:2}")
    if [ "${#values[@]}" -eq 0 ]; then values=(500000 500000 500000 500000); fi
    if [ "${#values[@]}" -lt 3 ]; then
      echo "usage: verify.sh seed-tax [<market> <taxed> <unit value>...]" >&2
      exit 2
    fi
    compose exec -T -e VERIFY_TAX_VALUES="${values[*]}" taxprotest-dev \
      python manage.py shell -v 0 -c \
      "exec(open('/app/.claude/skills/verify/scripts/seed_tax.py').read())"
    ;;
  seed-admin)
    compose exec -T taxprotest-dev python manage.py shell -v 0 -c \
      "exec(open('/app/.claude/skills/verify/scripts/seed_admin.py').read())"
    ;;
  evidence)
    name="${2:?usage: verify.sh evidence <name>}"
    # Under the main checkout, so that removing a worktree does not delete its proofs.
    git_dir="$(git -C "$root" rev-parse --path-format=absolute --git-common-dir)"
    dir="$(dirname "$git_dir")/.scratch/verify/$(date -u +%Y%m%dT%H%M%SZ)-${name}"
    mkdir -p "$dir"
    echo "$dir"
    ;;
  logs)
    compose logs --tail "${2:-80}" taxprotest-dev
    ;;
  exec)
    # Otherwise Git Bash on Windows rewrites a container path, also in NAME=/path, to a Windows one.
    MSYS_NO_PATHCONV=1 compose exec -T taxprotest-dev "${@:2}"
    ;;
  down)
    compose down -v --remove-orphans
    ;;
  url)
    # Never a default: another checkout's instance can be there.
    if [ -z "$running_port" ]; then
      echo "No running instance of this checkout. Run: verify.sh up" >&2
      exit 1
    fi
    echo "http://127.0.0.1:$running_port"
    ;;
  *)
    sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
