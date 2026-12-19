FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app

ARG INSTALL_FINBERT=false
COPY requirements.txt requirements-ml.txt ./
RUN pip install -r requirements.txt \
 && if [ "$INSTALL_FINBERT" = "true" ]; then pip install -r requirements-ml.txt; fi

COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
COPY infrastructure-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh && useradd --create-home --uid 10001 appuser && mkdir -p /data && chown -R appuser /data /app
USER appuser

ENV DATA_DIR=/data
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --retries=5 CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8000/api/health', timeout=4).status==200 else 1)"
ENTRYPOINT ["/entrypoint.sh"]
