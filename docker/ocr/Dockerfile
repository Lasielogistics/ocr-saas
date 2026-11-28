# Inbox watcher: uploads scans dropped in /data/ocr/pending to the OCR API.
FROM python:3.12-slim
WORKDIR /app
RUN pip install --no-cache-dir requests==2.32.3 psycopg2-binary==2.9.10
COPY inbox_watcher.py .
CMD ["python", "-u", "inbox_watcher.py"]
