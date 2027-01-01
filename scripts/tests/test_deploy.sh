#!/usr/bin/env bash
# Focused behavior checks for scripts/deploy.sh. Runs with only Bash and fake
# git/docker executables; it never contacts a remote or Docker daemon.

set -euo pipefail

SCRIPT_DIRECTORY="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_SCRIPT="$(cd "$SCRIPT_DIRECTORY/.." && pwd)/deploy.sh"
DEPLOY_WORKFLOW="$(cd "$SCRIPT_DIRECTORY/../.." && pwd)/.github/workflows/deploy.yml"
TEST_ROOT="$(mktemp -d)"
readonly SOURCE_REVISION="1111111111111111111111111111111111111111"
readonly TARGET_REVISION="2222222222222222222222222222222222222222"

cleanup() {
    rm -rf "$TEST_ROOT"
}
trap cleanup EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

assert_file_contains() {
    local file="$1"
    local expected="$2"
    grep -Fqx "$expected" "$file" || fail "expected '$expected' in $file"
}

assert_file_does_not_contain() {
    local file="$1"
    local unexpected="$2"
    if grep -Fq "$unexpected" "$file"; then
        fail "did not expect '$unexpected' in $file"
    fi
}

assert_file_contains_text() {
    local file="$1"
    local expected="$2"
    grep -Fq "$expected" "$file" || fail "expected text '$expected' in $file"
}

prepare_case() {
    local case_name="$1"
    local changed_path="$2"
    local case_root="$TEST_ROOT/$case_name"

    CASE_PROJECT="$case_root/project"
    CASE_BIN="$case_root/bin"
    CASE_STATE="$case_root/state"
    CASE_LOG="$case_root/docker.log"
    CASE_READINESS_STATUS=0
    mkdir -p "$CASE_PROJECT/.git" "$CASE_PROJECT/scripts" "$CASE_BIN" "$CASE_STATE"
    cp "$SOURCE_SCRIPT" "$CASE_PROJECT/scripts/deploy.sh"
    chmod +x "$CASE_PROJECT/scripts/deploy.sh"
    : > "$CASE_PROJECT/docker-compose.yml"
    : > "$CASE_PROJECT/docker-compose.prod.yml"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_STATE/head"
    printf '%s\n' "$TARGET_REVISION" > "$CASE_STATE/target"
    printf '%s\n' "$changed_path" > "$CASE_STATE/changed-files"
    : > "$CASE_LOG"

    cat > "$CASE_BIN/git" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

state="${FAKE_GIT_STATE:?}"
case "$1" in
    fetch)
        exit 0
        ;;
    rev-parse)
        case "$2" in
            --is-inside-work-tree)
                echo true
                ;;
            --show-toplevel)
                printf '%s\n' "${PROJECT_PATH:?}"
                ;;
            HEAD)
                cat "$state/head"
                ;;
            origin/main)
                cat "$state/target"
                ;;
            *)
                exit 1
                ;;
        esac
        ;;
    cat-file)
        exit 0
        ;;
    merge-base)
        exit 0
        ;;
    diff)
        if [[ "$2" == "--quiet" || ( "$2" == "--cached" && "$3" == "--quiet" ) ]]; then
            exit 0
        fi
        if [[ "$2" == "--name-only" ]]; then
            [[ ! -e "$state/diff-fails" ]] || exit 128
            cat "$state/changed-files"
            # Like git, name a moved file's old path only when asked not to detect renames.
            if [[ "$3" == "--no-renames" && -e "$state/moved-from" ]]; then
                cat "$state/moved-from"
            fi
            exit 0
        fi
        exit 1
        ;;
    merge)
        cp "$state/target" "$state/head"
        ;;
    reset)
        cp "$state/target" "$state/head"
        ;;
    *)
        echo "unexpected fake git invocation: $*" >&2
        exit 1
        ;;
esac
EOF
    chmod +x "$CASE_BIN/git"

    cat > "$CASE_BIN/docker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

printf '%s\n' "$*" >> "${FAKE_DOCKER_LOG:?}"
if [[ "$1" == "compose" && "$2" == "version" ]]; then
    exit 0
fi
if [[ " $* " == *" check_running_imports "* ]]; then
    # Each check takes the next line of import-statuses; the last one repeats.
    # The worker answers only when worker-import-status exists.
    state="${FAKE_GIT_STATE:?}"
    if [[ " $* " == *" worker "* ]]; then
        exit "$(cat "$state/worker-import-status" 2>/dev/null || echo 1)"
    fi
    cat "$state/head" >> "$state/heads-at-import-check"
    [[ -e "$state/import-statuses" ]] || exit 0
    status="$(head -n 1 "$state/import-statuses")"
    if (($(wc -l < "$state/import-statuses") > 1)); then
        sed -i 1d "$state/import-statuses"
    fi
    exit "$status"
fi
if [[ " $* " == *" exec "* ]]; then
    exit "${FAKE_READINESS_STATUS:-0}"
fi
if [[ "$*" == "image prune "* && -e "${FAKE_GIT_STATE:?}/prune-fails" ]]; then
    exit 1
fi
exit 0
EOF
    chmod +x "$CASE_BIN/docker"

    cat > "$CASE_BIN/sleep" <<'EOF'
#!/usr/bin/env bash
exit 0
EOF
    chmod +x "$CASE_BIN/sleep"
}

run_deploy() {
    PATH="$CASE_BIN:$PATH" \
        PROJECT_PATH="$CASE_PROJECT" \
        FAKE_GIT_STATE="$CASE_STATE" \
        FAKE_DOCKER_LOG="$CASE_LOG" \
        FAKE_READINESS_STATUS="$CASE_READINESS_STATUS" \
        bash < "$CASE_PROJECT/scripts/deploy.sh"
}

test_missing_state_forces_full_rebuild() {
    prepare_case "missing-state" "docs/release-notes.md"
    run_deploy

    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml exec -T web python -c from urllib.request import urlopen; response = urlopen(\"http://127.0.0.1:8000/readiness/\", timeout=5); raise SystemExit(0 if response.status == 200 else 1)"
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml exec -T web python manage.py check_deployment_readiness"
    assert_file_contains "$CASE_LOG" "image prune -f"
    assert_file_contains "$CASE_LOG" "image prune -af --filter label=com.docker.compose.service=taxprotest-dev --filter until=168h"
    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
}

test_docs_only_change_skips_rebuild_and_advances_state() {
    prepare_case "skip" "docs/release-notes.md"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_does_not_contain "$CASE_LOG" " up -d --build"
    assert_file_does_not_contain "$CASE_LOG" " exec -T web "
    assert_file_does_not_contain "$CASE_LOG" "prune"
    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
}

test_a_change_to_only_tests_skips_rebuild() {
    local changed_path
    for changed_path in "conftest.py" "counties/conftest.py" "tests/test_smoke.py" \
        "taxprotest/tests/test_views.py" "counties/harris/etl_pipeline/tests/test_etl_pipeline.py" \
        "counties/harris/tests/test_condition.py" \
        "counties/common/tests/persisted_evidence/harris_checked_binding.json" "scripts/tests/test_dc.sh"; do
        prepare_case "tests-${changed_path//\//-}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

        run_deploy

        assert_file_does_not_contain "$CASE_LOG" " up -d --build"
        assert_file_contains "$CASE_STATE/head" "$TARGET_REVISION"
        assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
    done
}

# Neither the first nor the last changed path may decide alone.
test_a_runtime_file_among_tests_forces_full_rebuild() {
    prepare_case "runtime-among-tests" \
        $'conftest.py\ncounties/harris/models.py\ncounties/harris/tests/test_condition.py'
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
}

test_a_failed_clean_up_does_not_fail_a_deploy() {
    prepare_case "failed-clean-up" "templates/base.html"
    touch "$CASE_STATE/prune-fails"
    run_deploy 2> "$CASE_STATE/errors" || fail "a failed clean-up failed the deploy"

    assert_file_contains_text "$CASE_STATE/errors" "could not remove dangling images"
    assert_file_contains_text "$CASE_STATE/errors" "could not remove old development images"
    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
}

test_former_partial_path_now_forces_full_rebuild() {
    prepare_case "former-partial" "counties/harris/etl_pipeline/orchestrator.py"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    assert_file_does_not_contain "$CASE_LOG" " up -d --build etl"
}

test_failed_diff_forces_full_rebuild() {
    prepare_case "failed-diff" "docs/release-notes.md"
    touch "$CASE_STATE/diff-fails"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
}

test_runtime_file_moved_to_a_skippable_path_forces_full_rebuild() {
    prepare_case "moved-file" "counties/harris/tests/helpers.py"
    printf '%s\n' "counties/harris/helpers.py" > "$CASE_STATE/moved-from"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
}

test_no_change_is_a_no_op() {
    prepare_case "no-change" "docs/ignored.md"
    printf '%s\n' "$TARGET_REVISION" > "$CASE_STATE/head"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$TARGET_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

    run_deploy

    assert_file_contains "$CASE_LOG" "compose version"
    assert_file_does_not_contain "$CASE_LOG" " up -d --build"
    assert_file_does_not_contain "$CASE_LOG" " exec -T web "
}

test_readiness_failure_keeps_prior_state() {
    prepare_case "readiness-failure" "taxprotest/settings.py"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"
    sed -i 's/readonly READINESS_ATTEMPTS=180/readonly READINESS_ATTEMPTS=1/' "$CASE_PROJECT/scripts/deploy.sh"
    CASE_READINESS_STATUS=1

    if run_deploy; then
        fail "expected readiness failure"
    fi

    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$SOURCE_REVISION"
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    # The image that ran before is then dangling, and is the way back.
    assert_file_does_not_contain "$CASE_LOG" "prune"
}

test_workflow_runs_the_target_revision_deployment_module() {
    [[ -f "$DEPLOY_WORKFLOW" ]] || fail "deployment workflow not found"

    assert_file_contains_text "$DEPLOY_WORKFLOW" \
        'git fetch --quiet origin main && mkdir -p .deploy-state && git show origin/main:scripts/deploy.sh > .deploy-state/target-deploy.sh && bash .deploy-state/target-deploy.sh && rm -f .deploy-state/target-deploy.sh'
}

test_crates_change_forces_full_rebuild() {
    local changed_path
    for changed_path in "crates/hcad_fast/src/lib.rs" "Cargo.toml" "Cargo.lock"; do
        prepare_case "rust-${changed_path//\//-}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

        run_deploy

        assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    done
}

test_lock_change_forces_full_rebuild() {
    local changed_path
    for changed_path in "requirements/runtime.txt" "requirements/dev.txt"; do
        prepare_case "lock-${changed_path//\//-}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

        run_deploy

        assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    done
}

test_developer_tooling_change_skips_rebuild() {
    local changed_path
    for changed_path in "scripts/dc" "scripts/ci-wait" "scripts/shuffled-tests" "scripts/lock-requirements" \
        "scripts/mutants.py" "scripts/ticket" "scripts/worktree-done" "scripts/throwaway-stack" \
        "scripts/production-status" "scripts/update-local" \
        "scripts/measure_imports/brazos.py" \
        "scripts/tests/test_dc.sh" "docker-compose.dc.yml" "Makefile" ".pre-commit-config.yaml" \
        ".claude/skills/verify/scripts/verify.sh" "crates/hcad_fast/README.md"; do
        prepare_case "tooling-${changed_path//\//-}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

        run_deploy

        assert_file_does_not_contain "$CASE_LOG" " up -d --build"
        assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
    done
}

# Paths that the stack or the image build uses, and names that only resemble tooling or tests.
test_runtime_script_or_compose_change_forces_full_rebuild() {
    local changed_path
    for changed_path in "scripts/deploy.sh" "scripts/entrypoint.sh" "scripts/dc-helper.py" \
        "docker-compose.yml" "docker-compose.prod.yml" "Dockerfile" "counties/harris/models.py" \
        "counties/harris/migrations/0001_initial.py" "taxprotest/settings.py" "templates/base.html" \
        "static/css/site.css" "counties/harris/contests/rules.py" "counties/harris/tests.py" \
        "counties/harris/not_conftest.py"; do
        prepare_case "runtime-${changed_path//\//-}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"

        run_deploy

        assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    done
}

# A new script is a tool or part of the stack, and only its author knows which. Without this, a
# forgotten tool restarts the live site each time it changes. A folder counts as one script, written "name/".
test_every_script_is_skipped_or_listed_as_rebuilding() {
    # The containers or the deploy itself run the first line. No container runs the others: they can move to
    # SKIP_PATTERNS when somebody decides so.
    local rebuilding=" deploy.sh entrypoint.sh
        bw_backup.py env_setup.py install-docker-ce.sh migrate_runtime_artifacts.py
        restart-openai-desktop.ps1 setup.sh "
    local script changed_path skipped
    rebuilding="$(tr -s ' \n' ' ' <<< "$rebuilding")"
    for script in $rebuilding; do
        [[ -e "$SCRIPT_DIRECTORY/../$script" ]] || fail "scripts/$script is listed but does not exist"
    done
    while IFS= read -r script; do
        changed_path="scripts/$script"
        if [[ "$script" == */ ]]; then changed_path+="any_file.py"; fi
        prepare_case "script-${script%/}" "$changed_path"
        mkdir -p "$CASE_PROJECT/.deploy-state"
        printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"
        run_deploy
        skipped=true
        if grep -Fq " up -d --build" "$CASE_LOG"; then skipped=false; fi
        case "$rebuilding:$skipped" in
            *" $script "*:true) fail "scripts/$script is listed as rebuilding, but a change to it is skipped" ;;
            *" $script "*:false | *:true) ;;
            *) fail "a change to scripts/$script restarts production: add it to SKIP_PATTERNS in scripts/deploy.sh, or to this test's list" ;;
        esac
    done < <(find "$SCRIPT_DIRECTORY/.." -mindepth 1 -maxdepth 1 ! -name __pycache__ \
        \( -type d -printf '%f/\n' -o -type f -printf '%f\n' \) | sort)
}

prepare_import_case() {
    prepare_case "$1" "counties/harris/etl_pipeline/orchestrator.py"
    mkdir -p "$CASE_PROJECT/.deploy-state"
    printf '%s\n' "$SOURCE_REVISION" > "$CASE_PROJECT/.deploy-state/last-complete-revision"
    shift
    printf '%s\n' "$@" > "$CASE_STATE/import-statuses"
}

assert_deploy_stops() {
    if run_deploy 2> "$CASE_STATE/errors"; then
        fail "expected the deploy to stop"
    fi
    assert_file_contains_text "$CASE_STATE/errors" "a running import did not end in time"
    assert_file_contains "$CASE_STATE/head" "$SOURCE_REVISION"
    assert_file_does_not_contain "$CASE_LOG" " up -d --build"
}

count_import_checks() {
    grep -c " exec -T web python manage.py check_running_imports$" "$CASE_LOG" || true
}

test_deploy_waits_for_a_running_import_before_changing_the_checkout() {
    prepare_import_case "import-ends" 3 3 0

    run_deploy

    [[ "$(count_import_checks)" == 3 ]] || fail "expected three import checks"
    [[ "$(sort -u "$CASE_STATE/heads-at-import-check")" == "$SOURCE_REVISION" ]] ||
        fail "the checkout changed while an import was running"
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$TARGET_REVISION"
}

test_an_import_that_does_not_end_stops_the_deploy() {
    prepare_import_case "import-goes-on" 3
    assert_deploy_stops
    assert_file_contains "$CASE_PROJECT/.deploy-state/last-complete-revision" "$SOURCE_REVISION"
}

# Only the missing deployment state makes this docs-only change a full rebuild.
test_a_forced_full_rebuild_waits_too() {
    prepare_case "forced-import" "docs/release-notes.md"
    echo 3 > "$CASE_STATE/import-statuses"
    assert_deploy_stops
}

test_a_failed_check_does_not_end_the_wait_for_an_import_that_was_seen() {
    prepare_import_case "import-seen" 3 1
    assert_deploy_stops

    prepare_import_case "import-seen-ends" 3 1 0
    run_deploy
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
}

test_the_worker_answers_when_web_is_down() {
    prepare_import_case "web-down" 1
    echo 3 > "$CASE_STATE/worker-import-status"
    assert_deploy_stops
}

# A site that is down, or runs a revision without the command, still gets its deploy.
test_a_check_that_cannot_answer_does_not_stop_the_deploy() {
    prepare_import_case "import-unknown" 1

    run_deploy 2> "$CASE_STATE/errors"

    [[ "$(count_import_checks)" == 1 ]] || fail "expected one import check"
    assert_file_contains_text "$CASE_STATE/errors" "cannot tell whether an import is running"
    assert_file_contains "$CASE_LOG" "compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build"
}

test_missing_state_forces_full_rebuild
test_docs_only_change_skips_rebuild_and_advances_state
test_a_change_to_only_tests_skips_rebuild
test_a_runtime_file_among_tests_forces_full_rebuild
test_a_failed_clean_up_does_not_fail_a_deploy
test_former_partial_path_now_forces_full_rebuild
test_failed_diff_forces_full_rebuild
test_runtime_file_moved_to_a_skippable_path_forces_full_rebuild
test_no_change_is_a_no_op
test_readiness_failure_keeps_prior_state
test_workflow_runs_the_target_revision_deployment_module
test_crates_change_forces_full_rebuild
test_lock_change_forces_full_rebuild
test_developer_tooling_change_skips_rebuild
test_runtime_script_or_compose_change_forces_full_rebuild
test_every_script_is_skipped_or_listed_as_rebuilding
test_deploy_waits_for_a_running_import_before_changing_the_checkout
test_an_import_that_does_not_end_stops_the_deploy
test_a_forced_full_rebuild_waits_too
test_a_failed_check_does_not_end_the_wait_for_an_import_that_was_seen
test_the_worker_answers_when_web_is_down
test_a_check_that_cannot_answer_does_not_stop_the_deploy
echo "PASS: deployment module behavior"
