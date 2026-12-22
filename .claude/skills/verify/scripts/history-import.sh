#!/usr/bin/env bash
# Drive import_brazos_assessment_history on this checkout's verify.sh instance.
#
#   history-import.sh stage            # a good synthetic archive for the seeded subject
#   history-import.sh stage-dated      # the same, its file named as BCAD's 2025 export names it
#   history-import.sh stage-new-layout # a reissue: a later date, in a subfolder, assessed 200000
#   history-import.sh stage-no-entity-file # a good zip without an entity file
#   history-import.sh stage-bad-zip    # an archive that is not a zip
#   history-import.sh stage-bad-data   # a zip whose compressed data is corrupt
#   history-import.sh import [flags]   # run the command, then print the state it left
#   history-import.sh state            # rows, coverage, last operation, files on disk
#   history-import.sh reset            # delete the synthetic sources and working copies
#
# VERIFY_YEAR picks the certified year (default 2025). Sources live in the container at
# /tmp/verify-history, never in the checkout's counties/brazos/var/, which is a bind mount
# and can hold real downloads.
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
year="${VERIFY_YEAR:-2025}"
sources=/tmp/verify-history

manage() {
  "$here/verify.sh" exec env VERIFY_ACTION="${action:-}" VERIFY_YEAR="$year" \
    BCAD_DOWNLOAD_DIR="$sources/downloads" BCAD_EXTRACT_DIR="$sources/extracted" \
    python manage.py "$@"
}

helper() {
  action="$1" manage shell -v 0 -c \
    "exec(open('/app/.claude/skills/verify/scripts/history_import.py').read())"
}

case "${1:-}" in
  stage | stage-dated | stage-new-layout | stage-no-entity-file | stage-bad-zip | stage-bad-data | state)
    helper "$1"
    ;;
  import)
    shift
    echo "--- import ${year} $*"
    status=0
    manage import_brazos_assessment_history --start-year "$year" --end-year "$year" \
      --skip-download "$@" || status=$?
    echo "exit      $status"
    helper state
    exit "$status"
    ;;
  reset)
    "$here/verify.sh" exec rm -rf "$sources"
    ;;
  *)
    sed -n '2,17p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
    exit 2
    ;;
esac
