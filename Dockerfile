FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd --system trading
COPY --chown=trading:trading trading ./trading
COPY --chown=trading:trading scripts/daily_briefing.py ./scripts/daily_briefing.py
USER trading
