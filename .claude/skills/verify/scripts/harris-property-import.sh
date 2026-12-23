#!/usr/bin/env bash
# Drive the Harris property imports on this checkout's verify.sh instance.
#
#   harris-property-import.sh stage YEAR VALUE AREA [SOURCE...]
#                                       # synthetic zips for every seeded home the site can search. VALUE
#                                       # is the subject's market value and AREA its living area. SOURCE
#                                       # limits it to some of: property, building, gis
#   harris-property-import.sh import COMMAND [flags]
#                                       # run etl_pipeline run, import_all_data, import_building_data or
#                                       # load_hcad_real_acct, then print the state it left. Its
#                                       # [INFO] lines go only to the log file it names
#   harris-property-import.sh apply [CANDIDATE]
#                                       # apply a held candidate as the admin operator, then print the
#                                       # state. CANDIDATE is an id or its start; default the newest
#   harris-property-import.sh state     # the subject, the published candidate, the last operation
#   harris-property-import.sh reset     # delete the synthetic sources and working copies
#
# "import" adds --skip-download, so nothing contacts HCAD. compose.verify.yml points the instance's
# HCAD directories at /tmp/verify-harris-property in the container, never at the checkout's
# counties/harris/var/, which is a bind mount and can hold real downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sources=/tmp/verify-harris-property
log="${TMPDIR:-/tmp}/harris-property-import-$(basename "$(cd "$here/../../../.." && pwd)").log"

usage() {
  sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

manage() {
  "$here/verify.sh" exec env VERIFY_ARGS="${helper_args:-}" \
    ${ETL_DATA_YEAR:+ETL_DATA_YEAR="$ETL_DATA_YEAR"} \
    python manage.py "$@"
}

helper() {
  helper_args="$*" manage shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/harris_property_import.py').read())"
}

case "${1:-}" in
  stage)
    [[ $# -ge 4 && "$2" =~ ^20[0-9][0-9]$ && "$3 $4" =~ ^[0-9]+\ [0-9]+$ ]] || usage
    for source in "${@:5}"; do
      [[ "$source" =~ ^(property|building|gis)$ ]] || usage
    done
    helper "$@"
    ;;
  state)
    helper state
    ;;
  import)
    shift
    case "${1:-} ${2:-}" in
      "etl_pipeline run" | "import_all_data "* | "import_building_data "*) set -- "$@" --skip-download ;;
      "load_hcad_real_acct "*) ;;
      *) usage ;;
    esac
    echo "--- $*"
    status=0
    manage "$@" >"$log" 2>&1 || status=$?
    grep -v '^\[INFO\]' "$log" || true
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
