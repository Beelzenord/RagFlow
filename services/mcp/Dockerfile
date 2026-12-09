FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY services/mcp/requirements.txt /app/requirements.txt
RUN pip install -r /app/requirements.txt

COPY services/mcp/app /app/app

# Not root: the connector is the one service reachable from the internet.
RUN useradd --system --uid 10001 mcp
USER mcp

EXPOSE 8003
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8003/healthz', timeout=2)"
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8003", "--proxy-headers", "--forwarded-allow-ips", "*"]
