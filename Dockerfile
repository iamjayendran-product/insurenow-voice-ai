# One image for both processes (the API and the agent worker); compose picks the command.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY evals ./evals
COPY web ./web
COPY deploy ./deploy
RUN uv sync --frozen --no-dev

# One-time model downloads (VAD and turn detector) baked into the image.
RUN uv run python -m insurenow.worker download-files

# The SQLite file lives on a mounted volume at /data (compose volume or Railway volume), never in
# the image. No VOLUME instruction: Railway refuses it and mounts its own.
ENV DB_PATH=/data/insurenow.db
EXPOSE 8000
CMD ["uv", "run", "uvicorn", "--factory", "insurenow.api:app_factory", "--host", "0.0.0.0", "--port", "8000"]
