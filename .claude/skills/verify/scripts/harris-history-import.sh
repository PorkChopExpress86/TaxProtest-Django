#!/usr/bin/env bash
# Drive import_assessment_history (Harris) on this checkout's verify.sh instance.
#
#   harris-history-import.sh stage PROPERTY HEARING [FAULT]
#                                       # synthetic zips for the seeded subject. PROPERTY is its value
#                                       # in the property file, HEARING its final hearing value,
#                                       # or "none" for no hearing zip. FAULT spoils the hearing zip:
#                                       #   subfolder, capitals: its file is there, not as named
#                                       #   missing: it holds only another file
#                                       #   damaged: it is not a zip
#   harris-history-import.sh import [flags]  # run the command, then print the state it left
#   harris-history-import.sh state      # rows, last operation, files on disk
#   harris-history-import.sh forget     # delete the year's stored rows
#   harris-history-import.sh reset      # delete the synthetic sources and working copies
#
# VERIFY_YEAR picks the year (default 2026). Sources live in the container at
# /tmp/verify-harris-history, never in the checkout's counties/harris/var/, which is a bind
# mount and can hold real downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
year="${VERIFY_YEAR:-2026}"
sources=/tmp/verify-harris-history

usage() {
  sed -n '2,19p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

manage() {
  "$here/verify.sh" exec env VERIFY_ARGS="${helper_args:-}" VERIFY_YEAR="$year" \
    HCAD_DOWNLOAD_DIR="$sources/downloads" HCAD_EXTRACT_DIR="$sources/extracted" \
    HCAD_LOG_DIR="$sources/logs" python manage.py "$@"
}

helper() {
  helper_args="$*" manage shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/harris_history_import.py').read())"
}

case "${1:-}" in
  stage)
    [[ "${2:-}" =~ ^[0-9]+$ && "${3:-}" =~ ^([0-9]+|none)$ ]] || usage
    [[ "${4:-}" =~ ^(|subfolder|capitals|missing|damaged)$ && $# -le 4 ]] || usage
    [[ "$3" != none || -z "${4:-}" ]] || usage
    helper "$@"
    ;;
  state | forget)
    helper "$1"
    ;;
  import)
    shift
    echo "--- import ${year} $*"
    status=0
    manage import_assessment_history --start-year "$year" --end-year "$year" \
      --skip-download "$@" || status=$?
    echo "exit      $status"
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
