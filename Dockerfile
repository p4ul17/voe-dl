FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    VOE_DL_HOST=0.0.0.0 \
    VOE_DL_PORT=8080 \
    VOE_DL_OUTPUT_DIR=/downloads \
    VOE_DL_DATA_DIR=/data \
    VOE_DL_TEMP_DIR=/data/tmp \
    VOE_DL_MAX_CONCURRENT=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY voe_dl ./voe_dl
RUN pip install --no-cache-dir . \
    && mkdir -p /data /data/tmp /downloads

WORKDIR /data
VOLUME ["/downloads", "/data"]
EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%d/api/health' % int(os.environ.get('VOE_DL_PORT', '8080')), timeout=3)"

CMD ["voe-dl-web"]
