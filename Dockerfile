# The kernel alone: a deployment adds its templates on top and names them in SPEC_PATHS.
# One image for the API, the scheduler and the admin scripts; ECS picks the command.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY kernel kernel
COPY db db
COPY scripts scripts
COPY web web

RUN useradd --system --uid 10001 appuser
USER appuser

EXPOSE 8010
# TLS ends at the load balancer; trust its forwarded headers.
CMD ["uvicorn", "kernel.main:app", "--host", "0.0.0.0", "--port", "8010", "--proxy-headers", "--forwarded-allow-ips", "*"]
