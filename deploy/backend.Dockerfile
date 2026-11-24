FROM node:22-alpine AS codex
RUN npm install --prefix /opt/codex @openai/codex@0.164.0 \
    && find /opt/codex -type f -name codex -exec cp '{}' /codex ';' \
    && test -x /codex

FROM python:3.12.14-slim-bookworm
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
ARG WORKBENCH_UID=501
COPY --from=codex /codex /usr/local/bin/codex
RUN sed -i s,http://deb.debian.org,https://deb.debian.org,g /etc/apt/sources.list.d/debian.sources \
    && apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends bubblewrap libatomic1 \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /workbench
COPY backend/pyproject.toml /tmp/dependencies/pyproject.toml
RUN mkdir -p /tmp/dependencies/app && touch /tmp/dependencies/app/__init__.py \
    && pip install --no-cache-dir /tmp/dependencies
RUN printf 'Acquire::Retries "3";\n' > /etc/apt/apt.conf.d/80-workbench-retries \
    && playwright install --with-deps chromium \
    && codex --version \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid "$WORKBENCH_UID" --gid users --create-home workbench
RUN install -d -o workbench -g users /workbench/data/images \
    && install -d -m 0700 -o workbench -g users /workbench/data/.secrets
COPY backend /workbench/backend
COPY scripts /workbench/scripts
ENV PYTHONPATH=/workbench/backend DATA_DIR=/workbench/data
USER workbench
