# The CMS with Litestream in one image: see docker-entrypoint.sh and compose.yaml.
FROM litestream/litestream:0.5.18@sha256:513bff62a88fc0c86c73d27333c41c54c89fe890a7c32a551600adff9309b11b AS litestream

FROM python:3.12-slim-bookworm
COPY --from=ghcr.io/astral-sh/uv:0.11.7 /uv /bin/uv
COPY --from=litestream /usr/local/bin/litestream /usr/local/bin/litestream

WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PATH=/app/.venv/bin:$PATH
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY . .
RUN uv sync --frozen --no-dev

COPY litestream.yml /etc/litestream.yml
ENV DATABASE_URL=sqlite:////data/cms.db
VOLUME /data
EXPOSE 8000
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
