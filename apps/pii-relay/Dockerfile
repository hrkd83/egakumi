FROM python:3.12-slim AS packages
# オンライン取得時だけビルド用の信頼ストアを参照する。実行イメージには渡さない。
COPY requirements.txt *.whl /packages/
RUN --mount=type=secret,id=build_ca \
    set -eu; \
    if ls /packages/*.whl >/dev/null 2>&1; then export PIP_NO_INDEX=1; \
    elif [ -f /run/secrets/build_ca ]; then export PIP_CERT=/run/secrets/build_ca; fi; \
    python -B -m pip install --no-cache-dir --only-binary=:all: --prefix=/install --find-links=/packages -r /packages/requirements.txt

FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY --from=packages /install/ /usr/local/
COPY --chown=10001:10001 pii_relay/ ./pii_relay/
USER 10001:10001
EXPOSE 8080
CMD ["python", "-B", "-m", "pii_relay.server"]
