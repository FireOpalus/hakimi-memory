FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/tmp

RUN groupadd -g 10001 hakimi && \
    useradd -u 10001 -g 10001 -M -s /usr/sbin/nologin hakimi

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src

ARG PIP_INDEX_URL
RUN pip install --no-cache-dir . && \
    mkdir -p /app/data && chown -R 10001:10001 /app/data

USER 10001:10001
EXPOSE 12150 12151

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:12150/v1/healthz', timeout=3)" || exit 1

CMD ["hakimi-memory"]
