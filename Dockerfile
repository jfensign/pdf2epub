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

WORKDIR /app
COPY pyproject.toml reader.css ./
COPY src ./src
RUN python3 -m pip install --no-cache-dir --break-system-packages \
    --extra-index-url https://download.pytorch.org/whl/cu126 ".[extract]"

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
RUN groupadd -g ${HOST_GID} p2e \
    && useradd -m -u ${HOST_UID} -g ${HOST_GID} p2e \
    && mkdir -p /models/hf \
    && chown -R p2e:p2e /models \
    && mkdir -p /inbox /library /quarantine /work \
    && chown p2e:p2e /inbox /library /quarantine /work

USER p2e

# CMD, not ENTRYPOINT, so `docker compose exec pdf2epub pdf2epub convert ...` works.
CMD ["pdf2epub", "serve"]
