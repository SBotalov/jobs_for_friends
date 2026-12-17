FROM python:3.13.18-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.16 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/venv UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app app
RUN uv sync --frozen --no-dev

FROM build AS build-test
RUN uv sync --frozen

# The code belongs to root and the app runs as a normal user, so it can't change itself. age encrypts the backups.
FROM python:3.13.18-slim AS base
RUN apt-get update && apt-get install -y --no-install-recommends age && rm -rf /var/lib/apt/lists/*
RUN useradd --uid 1000 --no-create-home app && install -d -o app -g app /app/.local
ENV PATH=/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY alembic.ini pyproject.toml ./
COPY migrations migrations
COPY app app
USER app

FROM base AS test
COPY --from=build-test /venv /venv
COPY tests tests
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS app
COPY --from=build /venv /venv
