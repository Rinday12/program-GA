FROM python:3.12-slim

# ocrmypdf butuh binary sistem: ghostscript, poppler-utils, unpaper, qpdf
RUN apt-get update && apt-get install -y --no-install-recommends \
        ghostscript \
        poppler-utils \
        unpaper \
        qpdf \
        tesseract-ocr \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY src/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

COPY src/ src/

# Folder runtime yang perlu ditulis saat aplikasi berjalan
RUN mkdir -p /app/src/uploads /app/src/results \
    && chmod -R 777 /app/src/uploads /app/src/results

EXPOSE 8000

# Read PORT at runtime (Render sets this); fall back to 8000 for local dev
# Use absolute path /app/src to avoid 'can't chdir' issue
CMD ["sh", "-c", "cd /app/src && gunicorn -w 2 -b 0.0.0.0:${PORT:-8000} app_main:app"]
