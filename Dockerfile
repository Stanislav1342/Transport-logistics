FROM python:3.12-slim

ARG INSTALL_CHROMIUM=1

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SERVER_MODE=1 \
    PORTAL_DATA_DIR=/data \
    ML_REMOTE_MODE=1 \
    TRUST_PROXY_HEADERS=1 \
    BROWSER_PATH=/usr/bin/chromium

WORKDIR /app

RUN if [ "$INSTALL_CHROMIUM" = "1" ]; then \
        apt-get update && apt-get install -y --no-install-recommends \
            chromium \
            fonts-dejavu-core \
            fonts-liberation \
        && rm -rf /var/lib/apt/lists/*; \
    fi

COPY requirements-server.txt /app/requirements-server.txt
RUN pip install --no-cache-dir -r /app/requirements-server.txt

COPY server.py /app/server.py
COPY core /app/core
COPY opt /app/opt
COPY apt /app/apt
COPY monitoring /app/monitoring
COPY templates /app/templates
COPY static /app/static

RUN groupadd -g 10001 appuser && useradd -u 10001 -g 10001 -m appuser \
    && mkdir -p /data \
    && chown -R appuser:appuser /app /data

USER appuser
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)"

CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
