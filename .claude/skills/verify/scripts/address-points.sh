#!/usr/bin/env bash
# Drive enrich_brazos_address_points on this checkout's verify.sh instance.
#
#   address-points.sh stage            # take the position and living area of three seeded homes
#   address-points.sh stage-no-layer   # take the position of every home, as load_brazos_cad leaves them
#   address-points.sh run [flags]      # run the command, then print the state it left
#   address-points.sh state            # the three homes, placed homes, last operation, audit rows
#
# VERIFY_YEAR picks --year (default 2025, the seeded one). VERIFY_DOWN=points or VERIFY_DOWN=geocoder makes
# that service fail. Both services are the stand-ins of the command's own tests, inside the container: no
# request leaves it.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
year="${VERIFY_YEAR:-2025}"

helper() {
  "$here/verify.sh" exec env VERIFY_ACTION="$1" VERIFY_FLAGS="${*:2}" VERIFY_DOWN="${VERIFY_DOWN:-}" \
    python manage.py shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/address_points.py').read())"
}

case "${1:-}" in
  stage | stage-no-layer | state)
    helper "$1"
    ;;
  run)
    shift
    echo "--- run ${year} $*"
    status=0
    helper run --year "$year" "$@" || status=$?
    echo "exit      $status"
    helper state
    exit "$status"
    ;;
  *)
    sed -n '2,11p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
