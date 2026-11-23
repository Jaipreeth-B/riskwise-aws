FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

RUN useradd --create-home riskwise && mkdir -p /srv/var && chown -R riskwise /srv
USER riskwise

EXPOSE 8080
# Behind CloudFront + ALB: trust X-Forwarded-* so the app sees the real scheme and client IP.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*"]
