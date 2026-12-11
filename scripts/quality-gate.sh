#!/usr/bin/env bash
# quality-gate.sh — one reproducible command for the checks this repo gates on:
# the test suite, ruff, and a dependency vulnerability scan (pip-audit).
#
# Environment (pick one; both run the same tests):
#   --venv   the host .venv from ./scripts/dev-setup.sh — fast, and what CI's `unit` job mirrors
#   --image  the pdf2epub container image — the environment books are actually converted in,
#            so a break that only appears with docling + torch + pandoc shows up here.
#            This is CI's `integration` job, plus the audits.
# Defaults to --venv when .venv exists, otherwise --image when the image exists.
#
# Checks:
#   pytest       the whole suite; QUALITY_GATE_TESTS overrides the target, e.g.
#                QUALITY_GATE_TESTS='-k llm_repair' for a fast loop (--skip-tests to skip)
#   ruff         opt-in (--lint): CI's `unit` job already runs it on every push
#   pip-audit    on by default (--no-audit to skip). Two modes, and both run inside the
#                environment under test, so the interpreter that resolves the audit is the
#                one you are shipping:
#                  --audit-deps  the versions this project pins for a user, read from
#                                uv.lock via `uv export --frozen` and looked up without
#                                installing anything. This is the mode worth running before
#                                a release, and it matches CI's dependency scan.
#                  (default)     the environment you are actually running. The image has
#                                ~250 packages, so the first run takes minutes and reports
#                                findings you may not be able to fix until the base image
#                                updates; a transient OSV timeout is not a code failure.
#                uv and pip-audit are installed into the gate's own venv, never into the
#                environment under test. The HTTP cache goes under that venv's directory
#                (--cache-dir): pip-audit refuses a ~/.cache that is group-writable, which
#                is the case on some developer machines.
#   bandit       opt-in (--bandit). LOW severity is noisy here — mostly B108 /tmp paths in
#                the pipeline's scratch dirs. QUALITY_GATE_BANDIT_SEV=-lll narrows it to
#                MEDIUM and above.
#
# Usage:
#   ./scripts/quality-gate.sh [--venv|--image] [--lint] [--bandit]
#                             [--audit-deps] [--no-audit] [--skip-tests]
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

MODE=""
LINT=0
BANDIT=0
AUDIT=1
AUDIT_DEPS=0
SKIP_TESTS=0
BANDIT_SEV="${QUALITY_GATE_BANDIT_SEV:--ll}"
IMAGE="${QUALITY_GATE_IMAGE:-pdf2epub-pdf2epub:latest}"
TEST_TARGET="${QUALITY_GATE_TESTS:-tests}"

while [ $# -gt 0 ]; do
    case "$1" in
        --venv) MODE=venv ;;
        --image) MODE=image ;;
        --lint) LINT=1 ;;
        --bandit) BANDIT=1 ;;
        --audit-deps) AUDIT_DEPS=1 ;;
        --no-audit) AUDIT=0 ;;
        --skip-tests) SKIP_TESTS=1 ;;
        -h | --help) sed -n '2,37p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) printf 'unknown option: %s (see --help)\n' "$1" >&2; exit 2 ;;
    esac
    shift
done

if [ -z "$MODE" ]; then
    if [ -x "$ROOT/.venv/bin/python" ]; then
        MODE=venv
    elif docker image inspect "$IMAGE" >/dev/null 2>&1; then
        MODE=image
    else
        echo "no environment: run ./scripts/dev-setup.sh first, or build the image with" >&2
        echo "  docker build -t $IMAGE ." >&2
        exit 1
    fi
fi

step() { printf '\n==> %s\n' "$1"; }

VENV="$ROOT/.venv"
# The gate's own tools (pytest when the environment lacks it, pip-audit, bandit) live in a venv
# of their own, so the gate never adds a package to the environment under test. In --image mode
# those venvs have to survive between docker runs: one `docker run` is one throwaway container,
# so a package installed inside one call is gone in the next. The state directory is therefore
# mounted writable into every container.
#
# Each environment gets its own state directory. A venv records the interpreter that created it
# in `bin/python` and in every generated script's shebang, so one directory shared between host
# and container produces a venv that names a path the other side does not have: the container
# fails with "cannot execute: required file not found", the host with ModuleNotFoundError.
# Both images here happen to run Python 3.12.3, which makes the collision easy to miss.
GATE_HOME="${TMPDIR:-/tmp}/pdf2epub-gate"
if [ "$MODE" = image ]; then GATE_HOME="${TMPDIR:-/tmp}/pdf2epub-gate-image"; fi
mkdir -p "$GATE_HOME"
GATE_VENV=""          # where pytest lives if the environment has none
AUDIT_VENV=""         # where pip-audit and bandit live
GATE_MOUNT="/opt/pdf2epub-gate"
AUDIT_CACHE=""   # set with the venv paths below: it must name the path inside the active environment
AUDIT_MOUNT=""   # ditto: where uv.lock's exported requirements can be written
if [ "$MODE" = venv ]; then
    [ -x "$VENV/bin/python" ] || { echo "missing $VENV — run ./scripts/dev-setup.sh" >&2; exit 1; }
    PY="$VENV/bin/python"
    BOOTSTRAP_PY="$PY"
    GATE_VENV="$GATE_HOME/venv"
    AUDIT_VENV="$GATE_HOME/audit-venv"
    AUDIT_CACHE="$GATE_HOME/cache"
    AUDIT_MOUNT="$GATE_HOME"
    step "environment: host venv ($("$PY" -V 2>&1))"
else
    docker image inspect "$IMAGE" >/dev/null \
        || { echo "missing image $IMAGE — docker build -t $IMAGE ." >&2; exit 1; }
    BOOTSTRAP_PY="python3"
    PY="$GATE_MOUNT/venv/bin/python"
    GATE_VENV="$GATE_MOUNT/venv"
    AUDIT_VENV="$GATE_MOUNT/audit-venv"
    AUDIT_CACHE="$GATE_MOUNT/cache"
    AUDIT_MOUNT="$GATE_MOUNT"
    step "environment: $IMAGE (gate tools in $GATE_HOME)"
fi

# Run a shell command in the active environment: on this host for --venv, in a fresh container
# for --image. The repo is mounted read-only and byte-code is disabled, so no check writes into
# the working tree; the state directory is mounted writable at $GATE_MOUNT.
in_env() {
    if [ "$MODE" = venv ]; then
        ( cd "$ROOT" && bash -c "$1" )
    else
        docker run --rm \
            -v "$ROOT:/src:ro" \
            -v "$GATE_HOME:$GATE_MOUNT" \
            -w /src \
            -e PYTHONPATH=/src/src \
            -e PYTHONDONTWRITEBYTECODE=1 \
            -e PIP_DISABLE_PIP_VERSION_CHECK=1 \
            -e PIP_BREAK_SYSTEM_PACKAGES=1 \
            "$IMAGE" bash -c "$1"
    fi
}

# venv -m builder, written once so the container can call it too (a shell function defined here
# would not exist inside `docker run bash -c`). A stamp file decides whether the directory is the
# venv this run wants: checking for a file we wrote is honest, where testing for "some python
# version" and installing into an unknown venv would not be.
cat > "$GATE_HOME/mkvenv.sh" <<'EOS'
#!/usr/bin/env bash
# mkvenv.sh <python> <target-venv-dir> <profile> [package ...]
# <profile> is a short token naming what the venv is for ("gate", "audit"); it is recorded in
# <target>.stamp together with the interpreter version, and a mismatch means a rebuild. Any
# remaining arguments are packages installed into the fresh venv.
set -euo pipefail
PY="$1"; TARGET="$2"; PROFILE="$3"; shift 3
VERSION="$("$PY" -V 2>&1)"
STAMP="$TARGET.stamp"
if [ -f "$STAMP" ] && [ "$(cat "$STAMP")" = "$PROFILE $VERSION" ]; then exit 0; fi
rm -rf "$TARGET"
"$PY" -m venv --system-site-packages "$TARGET"
"$TARGET/bin/pip" install --quiet -U pip
[ $# -gt 0 ] && "$TARGET/bin/pip" install --quiet "$@"
printf '%s %s' "$PROFILE" "$VERSION" > "$STAMP"
EOS
chmod +x "$GATE_HOME/mkvenv.sh"
# The path the active environment sees for that script: the same file, addressed as the host
# sees it under --venv and as the container sees it under --image.
MKVENV="$GATE_HOME/mkvenv.sh"
if [ "$MODE" = image ]; then MKVENV="$GATE_MOUNT/mkvenv.sh"; fi

# $1 is the venv directory, $2 the profile token, $3 the packages to install (quoted together).
# Every venv is created with --system-site-packages so it stays small: the gate venv adds only
# the dev extras on top of the packages the environment already has.
make_venv() {
    in_env "$MKVENV $BOOTSTRAP_PY $1 $2 $3" || {
        printf 'could not create %s\nRun: rm -rf %s\n' "$1" "$(dirname "$1")" >&2
        exit 1
    }
}
if [ "$MODE" = image ]; then
    # The worker image installs `.[extract]`, not `.[dev]`, so pytest, ruff and PyMuPDF are missing
    # from its system site-packages and the suite cannot even be collected without them. They are
    # installed by name (below) rather than by reinstalling the project's extras: the checkout is
    # mounted read-only, so `pip install '.[dev]'` cannot write src/pdf2epub.egg-info and fails
    # with "Cannot update time stamp of directory". `pdf2epub` itself comes from PYTHONPATH=/src/src.
    make_venv "$GATE_VENV" gate ""
fi

# pytest and ruff are dev deps, so they are already in the venv; anything the gate still needs
# goes into the gate venv rather than the environment under test.
ensure_dev() {
    local module="$1" package="$2"
    if in_env "$PY -c 'import ${module}' >/dev/null 2>&1"; then
        return 0
    fi
    echo "    installing $package into the gate environment"
    if [ "$MODE" = venv ]; then
        "$VENV/bin/pip" install --quiet "$package"
    else
        in_env "$GATE_VENV/bin/pip install --quiet $package"
    fi
}

# Tools that are not dev dependencies: pip-audit and bandit.
make_audit_venv() { make_venv "$AUDIT_VENV" audit "pip-audit uv"; }

FAILED=""
note_failure() { FAILED="$FAILED $1"; printf '\n!!! FAILED: %s\n' "$1"; }

# --- 1. tests ----------------------------------------------------------------
if [ "$SKIP_TESTS" = 1 ]; then
    step "1/3 tests: skipped (--skip-tests)"
else
    # conftest.py imports fitz at module scope, so PyMuPDF is needed to collect the suite at all;
    # in --image mode the image does not carry it (it is a dev-only dependency) and it lands in
    # the gate venv, where --system-site-packages lets it satisfy the tests' `import fitz`.
    ensure_dev fitz pymupdf
    ensure_dev pytest pytest
    step "1/3 tests: $TEST_TARGET"
    # -p no:cacheprovider: the image mount is read-only.
    if ! in_env "$PY -m pytest -q -p no:cacheprovider $TEST_TARGET"; then
        note_failure tests
    fi
fi

# --- 2. ruff -----------------------------------------------------------------
if [ "$LINT" = 1 ]; then
    ensure_dev ruff ruff
    step "2/3 ruff check src tests"
    if ! in_env "$PY -m ruff check src tests"; then
        note_failure ruff
    fi
else
    step "2/3 ruff: skipped (CI runs it on every push; pass --lint to run it here)"
fi

# --- 3. dependency audit -----------------------------------------------------
if [ "$AUDIT" = 1 ]; then
    make_audit_venv
    if [ "$AUDIT_DEPS" = 1 ]; then
        # The lock is audited inside the active environment: its python resolves the
        # environment pip-audit runs on, and uv --frozen reads uv.lock from the mount.
        step "3/3 pip-audit: the versions this project pins (uv.lock)"
        [ -x "$AUDIT_VENV/bin/uv" ] || { echo "uv missing from $AUDIT_VENV — rm -rf it and re-run" >&2; note_failure "pip-audit (pinned)"; }
        REQS="$AUDIT_MOUNT/requirements.txt"
        REQS_HOST="$GATE_HOME/requirements.txt"
        # uv.lock includes pdf2epub itself, which `uv export` writes as the editable path
        # requirement `-e .`. pip-audit would try to build it from the working directory —
        # read-only under --image, so the build dies on "Cannot update time stamp of
        # directory 'src/pdf2epub.egg-info'" — and our own code is not a third-party
        # dependency anyway, so the local package is dropped from the list.
        # shellcheck disable=SC2029  # $REQS is this script's path, meant for the inner command
        if ! in_env "$AUDIT_VENV/bin/uv export --no-hashes --frozen --all-extras -q -o $REQS.tmp \
                && grep -vE '^(-e |file:|\./|\.\[)' \"$REQS.tmp\" > \"$REQS\" && rm -f \"$REQS.tmp\""; then
            note_failure "pip-audit (pinned)"
        fi
        COUNT="$(grep -c '==' "$REQS_HOST" 2>/dev/null || echo 0)"
        if [ "$COUNT" -lt 10 ]; then
            echo "    uv export produced $COUNT pinned distributions — refusing to call that a pass" >&2
            note_failure "pip-audit (pinned)"
        else
            echo "    $COUNT third-party pinned distributions, no downloads"
            if ! in_env "$AUDIT_VENV/bin/pip-audit --no-deps --progress-spinner off --timeout 60 \
                    --cache-dir $AUDIT_CACHE -r $REQS"; then
                note_failure "pip-audit (pinned)"
            fi
        fi
        rm -f "$REQS_HOST"
    else
        step "3/3 pip-audit: the $MODE environment you are running"
        if ! in_env "$AUDIT_VENV/bin/pip-audit --progress-spinner off --timeout 60 --cache-dir $AUDIT_CACHE"; then
            note_failure "pip-audit (environment)"
        fi
    fi
else
    step "3/3 pip-audit: skipped (--no-audit)"
fi

# --- optional: bandit --------------------------------------------------------
if [ "$BANDIT" = 1 ]; then
    make_audit_venv
    step "bandit $BANDIT_SEV (src)"
    if in_env "$AUDIT_VENV/bin/pip install --quiet bandit && \
        $AUDIT_VENV/bin/bandit $BANDIT_SEV -q -f custom -r src"; then
        echo "    no issues at this severity"
    else
        note_failure bandit
    fi
fi

step "result"
if [ -n "$FAILED" ]; then
    echo "failing checks:$FAILED"
    exit 1
fi
echo "all requested checks passed"
