#!/usr/bin/env bash
# dev-setup.sh — idempotent developer environment setup for pdf2epub.
#
# What it does (safe to re-run):
#   1. Creates a Python venv at pdf2epub/.venv (Python >= 3.12).
#   2. Installs a CPU-only torch wheel so host unit tests run without a GPU.
#   3. Installs the package editable with [dev,extract] extras (docling, pytest, ruff).
#   4. Prints (does NOT run) the apt-get line for the system tools the
#      integration route needs (tesseract, pandoc, java for EPUBCheck, etc.).
#   5. Downloads EPUBCheck 5.1.0 into tools/ (epubcheck.jar plus its lib/ tree)
#      if missing, then smoke-checks the bundle with java.
#   6. Creates the bind-mount directories and the eval-corpus directory.
#
# Usage: ./scripts/dev-setup.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VENV="$ROOT/.venv"
EPUBCHECK_VERSION="5.1.0"
EPUBCHECK_URL="https://github.com/w3c/epubcheck/releases/download/v${EPUBCHECK_VERSION}/epubcheck-${EPUBCHECK_VERSION}.zip"

echo "==> [1/6] Python venv at $VENV"
if [ ! -d "$VENV" ]; then
    python3 -m venv "$VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"
python -m pip install --quiet --upgrade pip

echo "==> [2/6] CPU-only torch wheel (host unit tests run without GPU)"
# Installed before the extras so pip does not pull the CUDA build via docling.
pip install --quiet torch --index-url https://download.pytorch.org/whl/cpu

echo "==> [3/6] Editable install with dev + extract extras"
pip install --quiet -e ".[dev,extract]"

echo "==> [4/6] System packages (NOT installed automatically — run this manually):"
echo "    sudo apt-get install -y tesseract-ocr tesseract-ocr-chi-sim pandoc openjdk-21-jre-headless ghostscript unpaper"

echo "==> [5/6] EPUBCheck ${EPUBCHECK_VERSION} -> tools/epubcheck.jar + tools/lib/*.jar"
mkdir -p tools
# Re-run must self-heal a pre-wave jar-only install: the jar alone is present
# but its MANIFEST Class-Path siblings under tools/lib/ are not, so the gate
# dies on "Could not find ... jar required for class path". Treat "jar but no
# lib jar" as not-installed and re-extract.
if [ ! -f tools/epubcheck.jar ] || ! compgen -G 'tools/lib/*.jar' > /dev/null; then
    # The jar's MANIFEST Class-Path lists its sibling lib/*.jar, so unpacking the
    # jar alone yields a gate that dies on "Could not find ... jar required for
    # class path". Unpack the jar AND lib/, keeping lib/ next to the jar.
    tmp="$(mktemp -d)"
    if curl -fsSL -o "$tmp/epubcheck.zip" "$EPUBCHECK_URL" \
        && unzip -o "$tmp/epubcheck.zip" \
             "epubcheck-${EPUBCHECK_VERSION}/epubcheck.jar" \
             "epubcheck-${EPUBCHECK_VERSION}/lib/*" \
             -d "$tmp/unpack"; then
        mv "$tmp/unpack/epubcheck-${EPUBCHECK_VERSION}/epubcheck.jar" tools/epubcheck.jar
        mkdir -p tools/lib
        cp "$tmp/unpack/epubcheck-${EPUBCHECK_VERSION}"/lib/*.jar tools/lib/
        echo "    installed tools/epubcheck.jar + tools/lib/*.jar"
    else
        echo "    warn: EPUBCheck download/extract failed; the gate will report 'unavailable'"
    fi
    rm -rf "$tmp"
else
    echo "    already present, skipping"
fi

# Smoke-check what actually landed: --version only succeeds when lib/ sits next
# to the jar, so this catches a half-installed bundle instead of shipping it.
if command -v java >/dev/null 2>&1; then
    if ver="$(java -jar tools/epubcheck.jar --version 2>&1)"; then
        echo "    smoke check ok: $(printf '%s\n' "$ver" | head -1)"
    else
        echo "    warn: EPUBCheck smoke check failed; the gate will report 'unavailable':"
        printf '%s\n' "$ver" | head -3 | sed 's/^/      /'
    fi
else
    echo "    warn: java not on PATH; cannot smoke-check EPUBCheck"
fi

echo "==> [6/6] Bind-mount directories"
mkdir -p inbox library quarantine work tests/corpus
if [ ! -f tests/corpus/README.md ]; then
    cat > tests/corpus/README.md <<'EOF'
# Evaluation corpus

Drop 2-5 real-world PDFs here (text books, scanned pages, image-heavy layout).
These files are gitignored and are used by integration tests as ground-truth
inputs. Never commit them; never synthesize them.
EOF
fi

echo
echo "dev-setup complete. Next:"
echo "  source $VENV/bin/activate"
echo "  python -m pytest tests/          # host unit tests (no GPU)"
