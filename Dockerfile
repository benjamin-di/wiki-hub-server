# syntax=docker/dockerfile:1.7
FROM ghcr.io/astral-sh/uv:0.9.26@sha256:9a23023be68b2ed09750ae636228e903a54a05ea56ed03a934d00fe9fbeded4b AS uv
FROM python:3.12.14-slim-trixie@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f AS deps-manifest
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-emit-project --no-header --no-annotate -o /requirements.txt

FROM python:3.12.14-slim-trixie@sha256:f77ac9e44ae96ef2c90b8053ea08c31f8be030f824196b0ae4db6d462c84e51f

RUN apt-get update \
    && apt-get install -y --no-install-recommends git git-lfs poppler-utils tesseract-ocr tesseract-ocr-eng tesseract-ocr-deu tesseract-ocr-por ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1001 wiki && useradd -u 1001 -g 1001 -M wiki \
    && mkdir /data /workspaces && chown 1001:1001 /data /workspaces
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy
COPY --from=deps-manifest /requirements.txt /tmp/requirements.txt
# The pinned pillow-heif wheels bundle libheif and its HEVC decoder.
# Installing exported third-party requirements keeps /opt/venv cached across version bumps and README edits.
RUN --mount=type=cache,target=/root/.cache/uv uv venv /opt/venv \
    && uv pip install --python /opt/venv/bin/python --require-hashes --no-deps \
       --compile-bytecode --only-binary pillow-heif -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
ARG VERSION
ARG VCS_REF
RUN python src/wiki_hub/build_identity.py "$VERSION" "$VCS_REF"
# The cache mount keeps built wheels across builds and keys the project wheel on pyproject.toml, not on the
# stamped identity file, so the project is always rebuilt here without rewriting third-party venv files.
RUN --mount=type=cache,target=/root/.cache/uv uv pip install --python /opt/venv/bin/python \
    --no-deps --reinstall-package wiki-hub --compile-bytecode .

ARG BUILD_DATE=unknown
ARG SOURCE_URL=unknown
LABEL org.opencontainers.image.title="wiki-hub" \
      org.opencontainers.image.description="Git-backed knowledge collections" \
      org.opencontainers.image.source="${SOURCE_URL}" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${VCS_REF}" \
      org.opencontainers.image.created="${BUILD_DATE}"
ENV PATH="/opt/venv/bin:$PATH" PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/data
USER 1001:1001
EXPOSE 8000
ENTRYPOINT ["wiki-hub"]
