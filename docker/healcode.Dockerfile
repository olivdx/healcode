FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/* \
    && pip install poetry==2.4.1

WORKDIR /app

# Dependencies first (cached layer); the source is copied afterwards.
COPY pyproject.toml poetry.lock ./
RUN poetry install --only main --no-root

COPY . .
RUN poetry install --only main

RUN useradd --create-home --uid 10001 healcode \
    && mkdir -p /app/var/workspaces \
    && chown -R healcode:healcode /app/var
USER healcode

EXPOSE 8000
CMD ["uvicorn", "healcode.api.app:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
