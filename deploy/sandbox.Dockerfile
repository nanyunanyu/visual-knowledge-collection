FROM python:3.12.14-slim-bookworm
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
ARG SANDBOX_UID=502
WORKDIR /sandbox
RUN sed -i s,http://deb.debian.org,https://deb.debian.org,g /etc/apt/sources.list.d/debian.sources \
    && printf 'Acquire::Retries "3";\n' > /etc/apt/apt.conf.d/80-sandbox-retries \
    && apt-get -o Acquire::Retries=3 update && apt-get -o Acquire::Retries=3 install -y --no-install-recommends libatomic1 \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir \
       "fastapi>=0.115,<1" \
       "uvicorn[standard]>=0.34,<1" \
       "httpx>=0.28,<1" \
       "Pillow>=11,<13" \
       "certifi" \
       "beautifulsoup4>=4.12,<5" \
       "lxml>=5,<7" \
       "playwright>=1.49,<2"
RUN playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid "$SANDBOX_UID" --gid users --create-home sandbox
COPY backend/sandbox_runner /sandbox/sandbox_runner
ENV PYTHONPATH=/sandbox
USER sandbox
CMD ["uvicorn", "sandbox_runner.server:app", "--host", "0.0.0.0", "--port", "8090"]
