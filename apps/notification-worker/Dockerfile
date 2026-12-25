FROM python:3.12-slim-bookworm
WORKDIR /app
COPY worker.py mailer.py mail_template.py portal_links.py favicon.svg activity.py certificates.py delivery.py platform_health.py firewall_ca_shared.py ./
COPY *.kql ./
ENV PYTHONDONTWRITEBYTECODE=1
USER 10001
ENTRYPOINT ["python", "-B", "/app/worker.py"]
