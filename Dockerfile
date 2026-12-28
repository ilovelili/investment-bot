FROM python:3.12-slim
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:0.13.1 /uv /bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
RUN useradd --system trading
COPY --chown=trading:trading trading ./trading
COPY --chown=trading:trading scripts/daily_briefing.py ./scripts/daily_briefing.py
COPY docs/strategy ./docs/strategy
USER trading
ARG RELEASED_AT
ENV RELEASED_AT=$RELEASED_AT
