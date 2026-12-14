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

# Read PORT at runtime (Render sets this); fall back to 8000 for local dev
CMD ["sh", "-c", "gunicorn -w 1 -b 0.0.0.0:${PORT:-8000} --timeout 300 --graceful-timeout 60 src.wsgi:app"]
