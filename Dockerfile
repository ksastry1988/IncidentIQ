FROM python:3.12-slim AS base

WORKDIR /app

COPY pyproject.toml ./
COPY app ./app
COPY migrations ./migrations
COPY alembic.ini ./

# Test image (`docker build --target test`): dev dependencies plus the tests.
FROM base AS test
COPY tests ./tests
RUN pip install --no-cache-dir -e ".[dev]"
CMD ["pytest", "--cov=app", "--cov-report=term-missing"]

# Runtime image (default target).
FROM base AS runtime
RUN pip install --no-cache-dir .
EXPOSE 8000
CMD ["uvicorn", "app.main:app_factory", "--factory", "--host", "0.0.0.0", "--port", "8000"]
