# Headless capture of terminal empty-receiving / gate schedules (see capture.py).
FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 fonts-noto-cjk && pip install --no-cache-dir "playwright>=1.55,<2" psycopg2-binary==2.9.10 pymupdf==1.25.5 requests==2.32.3 tzdata \
 && playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
# Decrypts the passwords saved on the Terminal logins page (portals.py).
RUN pip install --no-cache-dir cryptography==44.0.0
CMD ["python", "capture.py", "--loop"]
