#!/usr/bin/env bash
# Drive the Harris property imports on this checkout's verify.sh instance.
#
#   harris-property-import.sh stage YEAR VALUE AREA [SOURCE...]
#                                       # synthetic zips for every seeded home the site can search. VALUE
#                                       # is the subject's market value and AREA its living area. SOURCE
#                                       # limits it to some of: property, building, gis
#   harris-property-import.sh import COMMAND [flags]
#                                       # run etl_pipeline run, import_all_data or import_building_data,
#                                       # then print the state it left. Its [INFO] lines go only to
#                                       # the log file it names
#   harris-property-import.sh interrupt HOW COMMAND [flags]
#                                       # the same, but stop the import while it holds the county
#                                       # writer. HOW is ctrl-c, lost (its database session ends first)
#                                       # or recovered (an operator then also recovers its writer).
#                                       # Shows the end of the output; the log file has the rest
#   harris-property-import.sh ends-before QUERY COMMAND [flags]
#                                       # the same, but end the import's database session just before
#                                       # its first query outside a transaction that contains QUERY
#   harris-property-import.sh recover   # recover the writer that a lost session leaves reserved
#   harris-property-import.sh apply [CANDIDATE]
#                                       # apply a held candidate as the admin operator, then print the
#                                       # state. CANDIDATE is an id or its start; default the newest
#   harris-property-import.sh state     # the subject, the published candidate, the last operation
#   harris-property-import.sh reset     # delete the synthetic sources and working copies
#
# "import", "interrupt" and "ends-before" add --skip-download, so nothing contacts HCAD.
# compose.verify.yml points the instance's HCAD directories at /tmp/verify-harris-property in the
# container, never at the checkout's counties/harris/var/, which is a bind mount and can hold real
# downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
sources=/tmp/verify-harris-property

usage() {
  sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

manage() {
  "$here/verify.sh" exec env VERIFY_ARGS="${helper_args:-}" VERIFY_QUERY="${query:-}" \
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
  recover)
    helper recover
    helper state
    ;;
  import | interrupt | ends-before)
    run=(manage) shown=+1
    if [ "$1" = interrupt ]; then
      [[ "${2:-}" =~ ^(ctrl-c|lost|recovered)$ ]] || usage
      run=(helper interrupt "$2") shown=2
      shift
    elif [ "$1" = ends-before ]; then
      [ -n "${2:-}" ] || usage
      query="$2" run=(helper ends-before) shown=5
      shift
    fi
    shift
    case "${1:-} ${2:-}" in
      "etl_pipeline run" | "import_all_data "* | "import_building_data "*) set -- "$@" --skip-download ;;
      *) usage ;;
    esac
    echo "--- ${run[*]:1}${query:+ '$query'} $*"
    status=0
    log="$(mktemp "${TMPDIR:-/tmp}/harris-property-import-XXXXXX.log")"
    "${run[@]}" "$@" >"$log" 2>&1 || status=$?
    grep -av '^\[INFO\]' "$log" | tail -n "$shown" || true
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
