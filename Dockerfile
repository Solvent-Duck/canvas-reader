FROM python:3.12-slim-bookworm@sha256:782412e85d0f0984994c290652577d4018aff08145c85b262bb63dc0c7522254 AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_LINK_MODE=copy
RUN apt-get update && apt-get install -y --no-install-recommends \
    poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd \
    libreoffice-writer libreoffice-impress libreoffice-calc fonts-dejavu-core libseccomp2 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.11.6@sha256:b1e699368d24c57cda93c338a57a8c5a119009ba809305cc8e86986d4a006754 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN uv sync --frozen --no-dev
ENV PATH="/app/.venv/bin:$PATH"
RUN groupadd --gid 10001 reader && useradd --uid 10001 --gid reader --create-home reader \
    && mkdir -p /data/oauth /tmp/canvas-reader-cache && chown -R reader:reader /data /tmp/canvas-reader-cache

FROM base AS test
RUN uv sync --frozen
COPY tests ./tests
COPY scripts ./scripts
USER reader
CMD ["pytest", "-q"]

FROM base AS runtime
COPY scripts ./scripts
COPY docs ./docs
USER reader
EXPOSE 8000
CMD ["python", "scripts/entrypoint.py"]
