FROM mcr.microsoft.com/azure-powershell:16.5.0-debian-12@sha256:07d348ee7c1fc06ef3291abcd6c3e6e6c20968490427016d9a724add1ff8d408
LABEL org.opencontainers.image.source="https://github.com/hrkd83/egakumi"

RUN apt-get update \
    && apt-get install --yes --no-install-recommends ca-certificates openssl python-is-python3 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --no-log-init ca-worker
WORKDIR /app
COPY firewall_ca_worker.py firewall_ca_shared.py firewall_ca_apply.py firewall_ca_crypto.ps1 gateway_payload.py ./
ENV PYTHONDONTWRITEBYTECODE=1 DOTNET_CLI_TELEMETRY_OPTOUT=1 POWERSHELL_TELEMETRY_OPTOUT=1
USER 10001
ENTRYPOINT ["python", "-B", "/app/firewall_ca_worker.py"]
