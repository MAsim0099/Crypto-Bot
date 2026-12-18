FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --system bot \
    && useradd --system --gid bot --home-dir /app bot \
    && mkdir -p /app/futures_state /app/futures_logs \
    && chown -R bot:bot /app

COPY --chown=bot:bot bot ./bot
COPY --chown=bot:bot futures_bot ./futures_bot
COPY --chown=bot:bot run_futures.py ./run_futures.py

USER bot
CMD ["python", "run_futures.py", "doctor"]
