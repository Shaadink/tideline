FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv && uv sync --frozen --extra api --no-dev --no-editable
COPY src/ src/

FROM python:3.12-slim
RUN groupadd -r tideline && useradd -r -g tideline -d /app -s /sbin/nologin tideline
WORKDIR /app
COPY --from=builder --chown=tideline:tideline /app/.venv /app/.venv
COPY --from=builder --chown=tideline:tideline /app/src /app/src
ENV PATH="/app/.venv/bin:$PATH"
ENV TIDELINE_ENV=prod
ENV PYTHONDONTWRITEBYTECODE=1
USER tideline
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')"
CMD ["uvicorn", "tideline.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
