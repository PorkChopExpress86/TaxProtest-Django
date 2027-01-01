#!/usr/bin/env bash
# Drive import_hcad_jur_exempt (Harris) on this checkout's verify.sh instance.
#
#   harris-jurisdiction-import.sh stage VALUE TAXABLE [FAULT]
#                                       # a synthetic zip for the seeded subject: its appraised and
#                                       # taxable value in one taxing unit. FAULT spoils the zip:
#                                       #   damaged: it is not a zip
#                                       #   missing: it has no jur_value.txt
#                                       #   utf-16: jur_value.txt is saved as UTF-16
#                                       #   clash: it holds a file and a folder named jur_value.txt
#   harris-jurisdiction-import.sh import [flags]  # run the command, then print the state it left
#   harris-jurisdiction-import.sh state # rows, last operation, files on disk
#   harris-jurisdiction-import.sh reset # delete the synthetic sources
#
# VERIFY_YEAR picks the tax year (default 2026). Sources live in the container at
# /tmp/verify-harris-jurisdiction, never in the checkout's counties/harris/var/, which is a bind
# mount and can hold real downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
year="${VERIFY_YEAR:-2026}"
sources=/tmp/verify-harris-jurisdiction

usage() {
  sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  exit 2
}

manage() {
  "$here/verify.sh" exec env VERIFY_ARGS="${helper_args:-}" VERIFY_YEAR="$year" \
    HCAD_DOWNLOAD_DIR="$sources/downloads" HCAD_EXTRACT_DIR="$sources/extracted" \
    HCAD_LOG_DIR="$sources/logs" python manage.py "$@"
}

helper() {
  helper_args="$*" manage shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/harris_jurisdiction_import.py').read())"
}

case "${1:-}" in
  stage)
    [[ $# -le 4 && "${2:-}" =~ ^[0-9]+$ && "${3:-}" =~ ^[0-9]+$ ]] || usage
    [[ "${4:-}" =~ ^(damaged|missing|utf-16|clash)?$ ]] || usage
    helper "$@"
    ;;
  state)
    helper state
    ;;
  import)
    shift
    echo "--- import ${year} $*"
    status=0
    manage import_hcad_jur_exempt --tax-year "$year" "$@" || status=$?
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
