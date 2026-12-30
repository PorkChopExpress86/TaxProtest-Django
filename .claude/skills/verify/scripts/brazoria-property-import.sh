#!/usr/bin/env bash
# Drive the Brazoria property imports on this checkout's verify.sh instance.
#
#   brazoria-property-import.sh stage YEAR VALUE AREA [SOURCE...]
#                                       # synthetic zips for every seeded home. VALUE is the subject's
#                                       # assessed value and AREA its living area, both whole numbers.
#                                       # SOURCE limits it to one of: cad, gis
#   brazoria-property-import.sh import COMMAND [flags]
#                                       # run refresh_brazoria_annual, load_brazoria_cad or
#                                       # load_brazoria_gis, then print the state it left
#   brazoria-property-import.sh apply [CANDIDATE]
#                                       # apply a held candidate as the admin operator, after approving
#                                       # it when it waits for a review, then print the state.
#                                       # CANDIDATE is an id or its start; default the newest
#   brazoria-property-import.sh state   # the subject, the published snapshot, the last operation
#   brazoria-property-import.sh reset   # delete the synthetic sources and working copies
#
# "import" adds --skip-download, so nothing contacts BCAD. compose.verify.yml points the instance's
# BRAZORIA directories at /tmp/verify-brazoria-property in the container, never at the checkout's
# counties/brazoria/var/, which is a bind mount and can hold real downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sources=/tmp/verify-brazoria-property

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

manage() {
  "$here/verify.sh" exec env VERIFY_ARGS="${helper_args:-}" python manage.py "$@"
}

helper() {
  helper_args="$*" manage shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/brazoria_property_import.py').read())"
}

case "${1:-}" in
  stage)
    [[ $# -ge 4 && "$2" =~ ^20[0-9][0-9]$ && "$3 $4" =~ ^[0-9]+\ [0-9]+$ ]] || usage
    for source in "${@:5}"; do
      [[ "$source" =~ ^(cad|gis)$ ]] || usage
    done
    helper "$@"
    ;;
  state)
    helper state
    ;;
  import)
    shift
    [[ "${1:-}" =~ ^(refresh_brazoria_annual|load_brazoria_cad|load_brazoria_gis)$ ]] || usage
    set -- "$@" --skip-download
    echo "--- $*"
    status=0
    log="$(mktemp "${TMPDIR:-/tmp}/brazoria-property-import-XXXXXX.log")"
    manage "$@" >"$log" 2>&1 || status=$?
    tail -n 4 "$log"
    echo "log       $log"
    echo "exit      $status"
    helper state
    exit "$status"
    ;;
  apply)
    [[ $# -le 2 && "${2:-}" =~ ^[0-9a-f-]*$ ]] || usage
    "$here/verify.sh" seed-admin >/dev/null
    status=0
    helper "$@" || status=$?
    helper state
    exit "$status"
    ;;
  reset)
    "$here/verify.sh" exec rm -rf "$sources"
    ;;
  *)
    usage
    ;;
esac
