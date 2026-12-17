# CHANGELOG_FIXES.md
Berkas ini mencatat perbaikan bug yang sudah terverifikasi di project ini.
Terbaru di atas.

## Entri
<!-- ENTRI BARU DI BAWAH BARIS INI -->
### Fix #1 — GA 500 di Render: Timeout cold start + gunicorn default
| | |
|---|---|
| Tanggal | 2026-12-17 |
| File | `src/templates/index.html` (baris 96, 313–320, 366–405), `Procfile` |
| Masalah | `run_optimization` mengembalikan HTTP 500 non-JSON di Render |
| Akar | Render free tier timeout 75 detik; instance dingin (cold start 15–30 dtk) + GA 200 generasi (22+ dtk) = melebihi 75 detik. Gunicorn default worker timeout 30 detik juga membunuh worker saat GA masih berjalan. |
| Fix | 1) Turunkan default `max_gen` dari 200 → 100 (cukup untuk demo skripsi, ~11 dtk di instance hangat). 2) Tambah `--timeout 120 --graceful-timeout 30` di gunicorn Procfile agar worker tidak dibunuh sebelum GA selesai. 3) Frontend retry otomatis (2 percobaan, jeda 3 dtk) saat 500/504 — instance hangat di percobaan kedua. 4) Pesan `readJson` kini menyebut "kemungkinan timeout" saat 500/504. |
| Verifikasi | curl test `max_gen=200` = 22 dtk di instance hangat. Dengan default 100 → ~11 dtk, aman di bawah 75 dtk. Gunicorn timeout 120 dtk menutup celah cold start. Retry otomatis menangani sisa kasus. |
| Pelajaran | Di Render free tier, selalu hitung worst-case: cold start + komputasi. Jangan andalkan instance tetap hangat. |
| Log Keyword | `timeout`, `500`, `504`, `gunicorn`, `render`, `idle`, `cold start`, `run_optimization` |
| Deploy | PENDING — perlu commit & deploy ke Render |
