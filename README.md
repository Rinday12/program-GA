# Optimasi Kunci AES dengan Genetic Algorithm (GA)

Aplikasi web Flask untuk mengenkripsi file menggunakan kunci yang dioptimasi via
Genetic Algorithm, disertai analisis kriptografik (NPCR, UACI, avalanche,
korelasi, entropy, dsb).

## Struktur
- `src/app_main.py` — aplikasi Flask utama
- `src/requirements.txt` — dependensi (sudah ter-pin)
- `src/templates/` — template HTML

## Menjalankan Lokal (dev)

```bash
cd src
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app_main.py            # buka http://127.0.0.1:5000
```

Untuk dev, copy `.env.example` ke `src/.env` dan isi `SECRET_KEY`
(wajib untuk produksi; di dev boleh kosong karena ada fallback).

## Deployment

### Opsi 1: Railway / Render (Docker)
Platform yang mendukung Dockerfile akan otomatis mendeteksi file `Dockerfile`.
Set environment variable `SECRET_KEY` (generate:
`python -c "import secrets; print(secrets.token_hex(32))"`) di panel platform,
lalu deploy.

### Opsi 2: Railway / Render (Procfile, tanpa Docker)
Platform yang mendukung `Procfile` + `runtime.txt` akan memakai `Procfile`.
`ocrmypdf` butuh binary sistem (ghostscript, poppler, unpaper, qpdf,
tesseract-ocr) — di platform PaaS tanpa Docker, binary ini mungkin tidak
tersedia; OCR untuk PDF gambar bisa gagal. Gunakan Opsi 1 (Docker) bila fitur
OCR PDF diperlukan.

### Opsi 3: VPS (manusia)
```bash
sudo apt install ghostscript poppler-utils unpaper qpdf tesseract-ocr
pip install -r src/requirements.txt
cd src && gunicorn -w 2 -b 0.0.0.0:5000 "run_production:app"
```
Pastikan `SECRET_KEY` diset di lingkungan (systemd unit / env file).

## Keamanan
- `SECRET_KEY` wajib dari environment variable di produksi (tidak boleh pakai
  nilai fallback bawaan).
- Upload dibatasi maks 16 MB (lihat `app.config['MAX_CONTENT_LENGTH']`).
- Endpoint download/preview memakai `send_from_directory` Flask (sudah aman
  terhadap path traversal).
- Folder `uploads/` & `results/` bersifat runtime — jangan commit ke git
  (sudah di-gitignore).
