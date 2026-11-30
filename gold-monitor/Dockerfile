FROM python:3.12-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8060 \
    WEB_HOST=0.0.0.0

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8060 10000

CMD ["sh", "-c", "gunicorn -w 1 -b 0.0.0.0:${PORT:-8060} app.web.routes:app"]
