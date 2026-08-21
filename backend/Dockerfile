FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app/backend
ENV STRATEGY_CONFIG_PATH=/app/config/strategy.demo.yaml

COPY backend /app/backend
COPY config /app/config
WORKDIR /app/backend
RUN pip install --no-cache-dir .

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
