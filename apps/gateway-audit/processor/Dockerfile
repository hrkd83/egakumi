FROM python:3.12-slim-bookworm
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt \
    && useradd --uid 10001 --create-home auditindex
COPY --chown=auditindex:auditindex index_archive.py parallel_job.py capture_request.py response_items.py request_history.py history_store.py ./
USER auditindex
CMD ["python", "-I", "-B", "/app/index_archive.py", "run"]
