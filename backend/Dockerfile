# The official image from AWS's mirror: Docker Hub rate-limits anonymous pulls.
FROM public.ecr.aws/docker/library/python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes -r requirements.txt

# Amazon's CA bundle, so the database connection can verify the RDS certificate (DB_SSLMODE=verify-full).
ADD --chmod=644 https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem /etc/ssl/rds-ca.pem

COPY app ./app

RUN useradd --create-home riskwise && mkdir -p /srv/var && chown -R riskwise /srv
USER riskwise

EXPOSE 8080
# Behind CloudFront + ALB: trust X-Forwarded-* so the app sees the real scheme and client IP.
# The app writes its own access log: uvicorn's would include query strings, and with them OAuth codes.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080", "--proxy-headers", "--forwarded-allow-ips", "*", "--no-access-log", "--ws-max-size", "65536"]
