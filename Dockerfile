FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /srv/root

RUN apt update && apt install --no-install-recommends -y \
    git curl build-essential=12.12 \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml poetry.lock ./
RUN pip install -U pip poetry==2.2.1
RUN poetry config virtualenvs.create false
# Without the development tools. Installing those replaces packages that Poetry
# is using at that moment, which breaks the build.
RUN poetry install --no-root --only main

RUN apt update && \
    apt install -y default-mysql-client redis-tools

# rosu-pp-py built from rosu-pp's unreleased `pp-update` branch (0b0382bd).
# Replace with a regular dependency once a release includes these changes.
COPY vendor/ /tmp/vendor/
RUN pip install --no-deps /tmp/vendor/*.whl && rm -rf /tmp/vendor

# NOTE: done last to avoid re-run of previous steps
COPY . .

ENTRYPOINT [ "scripts/start_server.sh" ]
