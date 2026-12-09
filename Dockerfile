FROM nvidia/cuda:12.6.3-runtime-ubuntu24.04

ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1 \
    HF_HOME=/models/hf \
    EPUBCHECK_JAR=/opt/epubcheck/epubcheck.jar \
    PDF2EPUB_INBOX=/inbox PDF2EPUB_LIBRARY=/library PDF2EPUB_QUARANTINE=/quarantine \
    PDF2EPUB_WORK=/work PDF2EPUB_CSS=/app/reader.css

RUN apt-get update && apt-get install -y --no-install-recommends \
    python3 python3-pip python3.12-venv tesseract-ocr tesseract-ocr-chi-sim \
    pandoc openjdk-21-jre-headless ghostscript unpaper fontconfig \
    fonts-dejavu-core fonts-noto-cjk libgl1 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml reader.css ./
COPY src ./src
RUN python3 -m pip install --no-cache-dir --break-system-packages \
    --extra-index-url https://download.pytorch.org/whl/cu126 ".[extract]"

# The whole tools/ tree: EPUBCheck loads its sibling tools/lib/*.jar itself.
COPY tools /opt/epubcheck/

RUN useradd -m -u ${HOST_UID:-1000} p2e || true

ENTRYPOINT ["pdf2epub", "serve"]
