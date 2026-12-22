# Production Cloud Dockerfile for Pro IPTV (Firestore-backed + FastAPI + Playwright)
# Works at $0/month on Hugging Face Spaces (2 vCPU, 16 GB RAM, port 7860, no credit card),
# Render, Koyeb, Railway, or Oracle Cloud Always Free.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_BACKEND=firestore \
    TZ=Asia/Jerusalem \
    HOST=0.0.0.0 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

# Install minimal system tools + tzdata (for accurate scheduler timezone) + libatomic1 (Playwright node driver)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libatomic1 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Install Python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --upgrade pip \
    && pip install --no-cache-dir -r requirements.txt

# Install Playwright Chromium + OS libs (world-readable for non-root HF Spaces UID 1000)
RUN playwright install --with-deps chromium \
    && chmod -R 755 /ms-playwright

# Copy application code (excludes local SQLite & venv via .dockerignore)
COPY app ./app
COPY run.py ./run.py

# Ensure writable working dir for subtitle/log files on non-root platforms (e.g. HF Spaces UID 1000)
RUN mkdir -p /app/app/static/subtitles \
    && chmod -R 777 /app

EXPOSE 7860

CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-7860} --proxy-headers --forwarded-allow-ips='*'"]
