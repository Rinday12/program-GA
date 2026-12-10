"""Entry point produksi: gunicorn + Flask app.

Jalankan:
    cd src && gunicorn -w 2 -b 0.0.0.0:5000 "run_production:app"

Atau lewat Procfile (Railway/Render): web: gunicorn -w 2 -b 0.0.0.0:${PORT:-8000} "app_main:app"
"""
import os
import sys

# Muat .env bila ada (dev lokal); di PaaS/produksi env sudah diset platform.
try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

if os.environ.get('SECRET_KEY'):
    import app_main
    app = app_main.app
else:
    print("ERROR: SECRET_KEY wajib diisi (generate: python -c \"import secrets; print(secrets.token_hex(32))\")", file=sys.stderr)
    sys.exit(1)
