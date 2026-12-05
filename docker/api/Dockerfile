FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv && uv sync --frozen --extra api --no-dev --no-editable
COPY src/ src/

FROM python:3.12-slim
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src
ENV PATH="/app/.venv/bin:$PATH"
ENV TIDELINE_ENV=prod
EXPOSE 8000
CMD ["uvicorn", "tideline.api.main:app", "--host", "0.0.0.0", "--port", "8000"]
