FROM nvidia/cuda:12.6.3-runtime-ubuntu24.04

ARG EPUBCHECK_VERSION=5.1.0
ARG HOST_UID=1000
ARG HOST_GID=1000

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 \
    HF_HOME=/models/hf \
    EPUBCHECK_JAR=/opt/epubcheck/epubcheck.jar \
    PDF2EPUB_INBOX=/inbox PDF2EPUB_LIBRARY=/library PDF2EPUB_QUARANTINE=/quarantine \
    PDF2EPUB_WORK=/work PDF2EPUB_CSS=/app/reader.css

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3.12-venv tesseract-ocr tesseract-ocr-chi-sim \
    pandoc openjdk-21-jre-headless ghostscript unpaper fontconfig \
    fonts-dejavu-core fonts-noto-cjk libgl1 curl unzip && rm -rf /var/lib/apt/lists/*

# Ubuntu 24.04 ships python3-wheel 0.42.0, which CVE-2026-24049 covers (fixed upstream in 0.46.2).
# Canonical's fix for 24.04 is an Ubuntu Pro / ESM package (0.42.0-2ubuntu0.1~esm1) that this base
# image cannot install, so the copy `pip-audit` inspects is replaced with a PyPI one instead of
# being excluded from the audit. Two obvious approaches do not work: a plain `pip install -U wheel`
# refuses to uninstall a debian package ("Cannot uninstall wheel 0.42.0, RECORD file not found" —
# the distro ships no RECORD), and purging python3-wheel also removes python3-pip, which depends on
# it. `--ignore-installed` puts the fixed copy in /usr/local, which shadows the distro copy: the
# check below is what proves that, because an overlay the audit still read as 0.42.0 would be worse
# than no attempt at all. Only the build-time `wheel` CLI needs this; pip vendors its own copy.
# Placed before the COPY layers so editing src/ does not re-run it.
RUN python3 -m pip install --no-cache-dir --break-system-packages --ignore-installed 'wheel>=0.46.2' \
    && python3 -c "import wheel; assert wheel.__version__ >= '0.46.2', wheel.__version__"

WORKDIR /app
COPY pyproject.toml reader.css ./
COPY src ./src
# TORCH_INDEX selects the PyTorch wheel index: default cu126 (CUDA, the CI-tested
# profile); pass an empty value for plain PyPI torch (CPU), or
# --build-arg TORCH_INDEX=https://download.pytorch.org/whl/rocm6.2 for AMD ROCm.
ARG TORCH_INDEX=https://download.pytorch.org/whl/cu126
RUN python3 -m pip install --no-cache-dir --break-system-packages \
    $( [ -n "$TORCH_INDEX" ] && printf -- '--extra-index-url %s' "$TORCH_INDEX" ) ".[extract]"

# rapidocr ships its OCR weights inside the wheel (dist-packages/rapidocr/
# models/*.pth) with mode 0644; the runtime user (USER below) is not root and
# could not read them, so every OCR escalation died on
# "[Errno 13] Permission denied: .../PP-OCRv6_det_small.pth" and the book was
# quarantined. Make the package's data dirs world-readable; pip writes them
# only here, so the widening is limited to bundled model data.
RUN chmod -R a+rX /usr/local/lib/python3.12/dist-packages/rapidocr

# EPUBCheck from the official release, not COPYed from the gitignored host tools/:
# the jar's MANIFEST Class-Path requires its sibling lib/*.jar, so both are
# unpacked and /opt/epubcheck/epubcheck.jar + /opt/epubcheck/lib/*.jar are kept.
RUN set -eux; \
    tmp="$(mktemp -d)"; \
    curl -fsSL -o "$tmp/epubcheck.zip" \
      "https://github.com/w3c/epubcheck/releases/download/v${EPUBCHECK_VERSION}/epubcheck-${EPUBCHECK_VERSION}.zip"; \
    unzip -q "$tmp/epubcheck.zip" \
      "epubcheck-${EPUBCHECK_VERSION}/epubcheck.jar" \
      "epubcheck-${EPUBCHECK_VERSION}/lib/*" \
      -d "$tmp/unpack"; \
    mkdir -p /opt/epubcheck; \
    mv "$tmp/unpack/epubcheck-${EPUBCHECK_VERSION}/epubcheck.jar" /opt/epubcheck/epubcheck.jar; \
    mv "$tmp/unpack/epubcheck-${EPUBCHECK_VERSION}/lib" /opt/epubcheck/lib; \
    rm -rf "$tmp"

# Build fails here if the bundle is broken, so a missing gate is a build error
# instead of a conversion that silently publishes unvalidated books.
RUN java -jar /opt/epubcheck/epubcheck.jar --version

# Run as an unprivileged user matching the host's (build.args HOST_UID/HOST_GID).
# /models holds the named volume: docker copies the image's ownership on first
# mount, so HF_HOME=/models/hf must be p2e-owned for docling/EasyOCR to download.
# Ubuntu 24.04 ships a 'ubuntu' user at uid 1000 (and optionally a group at
# GID 1000 when HOST_GID is passed), so reuse those names when they collide
# instead of failing groupadd/useradd; ownership is remounted via the chowns.
RUN if getent group ${HOST_GID} >/dev/null; then \
        group_name="$(getent group ${HOST_GID} | cut -d: -f1)"; \
    elif getent group p2e >/dev/null; then \
        groupadd -g ${HOST_GID} p2e; group_name=p2e; \
    else \
        groupadd -g ${HOST_GID} p2e; group_name=p2e; \
    fi \
    && if id -u ${HOST_UID} >/dev/null 2>&1; then \
        user_name="$(id -un ${HOST_UID})"; \
    elif id -u p2e >/dev/null 2>&1; then \
        useradd -m -u ${HOST_UID} -g ${group_name} p2e; user_name=p2e; \
    else \
        useradd -m -u ${HOST_UID} -g ${group_name} p2e; user_name=p2e; \
    fi \
    && mkdir -p /models/hf \
    && chown -R ${user_name}:${group_name} /models \
    && mkdir -p /inbox /library /quarantine /work \
    && chown ${user_name}:${group_name} /inbox /library /quarantine /work

USER ${HOST_UID}:${HOST_GID}

# CMD, not ENTRYPOINT, so `docker compose exec pdf2epub pdf2epub convert ...` works.
CMD ["pdf2epub", "serve"]
