#!/usr/bin/env sh
set -eu

SCRIPT_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)"
SPEC_DIR="$SCRIPT_DIR/../spec"
JAR="${TLA2TOOLS_JAR:-$HOME/.local/share/tla2tools/tla2tools.jar}"

if [ ! -f "$JAR" ]; then
    echo "error: tla2tools.jar not found at $JAR (set TLA2TOOLS_JAR to override)" >&2
    exit 2
fi

if ! command -v java >/dev/null 2>&1; then
    echo "error: java is required to run TLC" >&2
    exit 2
fi

TMP_META="$(mktemp -d)"
trap 'rm -rf "$TMP_META"' EXIT

java -XX:+UseParallelGC -cp "$JAR" tlc2.TLC \
    -workers auto \
    -noGenerateSpecTE \
    -metadir "$TMP_META" \
    -config "$SPEC_DIR/CandidateLifecycle.cfg" \
    "$SPEC_DIR/CandidateLifecycle.tla"
