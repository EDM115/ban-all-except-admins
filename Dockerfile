FROM python:3.14-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-cache --no-python-downloads

FROM python:3.14-slim
WORKDIR /app
COPY --from=build /app/.venv .venv
COPY bot.py moderation.py ./
USER 10001:10001
CMD ["/app/.venv/bin/python", "-B", "-u", "bot.py"]
