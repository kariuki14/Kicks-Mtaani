FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir --retries 5 --timeout 60 -r requirements.txt

COPY . .

RUN useradd -r -u 1000 -m -s /bin/bash appuser 2>/dev/null || true
RUN mkdir -p /app/app/uploads && chown -R appuser:appuser /app/app/uploads

USER appuser

EXPOSE 8000

CMD ["sh", "-c", "alembic upgrade head && exec uvicorn app.main:app --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips='*'"]
