FROM python:3.14-slim-bookworm AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    XDG_CACHE_HOME=/app/.cache

WORKDIR /app

# Dependencies install against a stub package, so the ~400 MB spaCy model layer
# is only rebuilt when pyproject.toml changes.
COPY pyproject.toml .
RUN mkdir -p src/arc \
    && touch src/arc/__init__.py \
    && python -m pip install --upgrade pip \
    && python -m pip install . \
    && rm -rf src \
    && mkdir .cache \
    && chown 1000:1000 .cache

FROM base AS production

COPY src ./src
COPY scripts ./scripts
# Documents of the demo skills. Read only when APP_ENV is development.
COPY demo/knowledge ./demo/knowledge
RUN python -m pip install --no-deps .

USER 1000:1000
EXPOSE 8000
CMD ["uvicorn", "arc.main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS test

RUN mkdir -p src/arc \
    && touch src/arc/__init__.py \
    && python -m pip install ".[dev]" \
    && rm -rf src

COPY src ./src
COPY tests ./tests
COPY scripts ./scripts
COPY demo/knowledge ./demo/knowledge
COPY .env.example ./
# Recorded durations that balance the CI shards.
COPY .test_durations* ./
RUN python -m pip install --no-deps . \
    && chown -R 1000:1000 /app

USER 1000:1000
CMD ["python", "-m", "pytest", "-q"]
