# One image for API and UI (different command). No credentials, models or data are baked in.
FROM python:3.13-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.txt requirements-ui.txt ./
RUN pip install -r requirements-ui.txt
COPY engine ./engine
COPY ui ./ui
COPY prompts ./prompts
COPY domains ./domains
RUN useradd --system --uid 10001 --no-create-home app && mkdir /data && chown app /data
USER 10001
ENV APP_DOMAIN=enterprisex APP_DB_PATH=/data/app.db APP_PROMPT_ENV=prod
EXPOSE 8000 8501
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/readyz',timeout=2).status==200 else 1)"
CMD ["uvicorn", "engine.api:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
