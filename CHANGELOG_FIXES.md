# CHANGELOG_FIXES.md
Berkas ini mencatat perbaikan bug yang sudah terverifikasi di project ini.
Terbaru di atas.

## Entri
<!-- ENTRI BARU DI BAWAH BARIS INI -->
### Fix #3 — Chunking GA: pecah run jadi beberapa request < 75 dtk
| | |
|---|---|
| Tanggal | 2026-12-18 |
| File | `src/app_main.py` (chunking backend + `ga_state` SQLite), `src/templates/index.html` (loop chunk frontend) |
| Masalah | GA 100 generasi = ±195 detik per request; Render (hard limit 75 dtk) timeout HTTP 500/504 setiap kali |
| Akar | Seluruh loop `for gen in range(max_gen)` dijalankan dalam satu request; tidak ada mekanisme chunking |
| Fix | 1. Tabel `ga_state` (SQLite) menyimpan populasi, `max_fit`, `global_best`, logs, `ga_steps`, `base_seed` antar-chunk. 2. `run_genetic_algorithm_murni` menerima `state_key` — lanjut dari `start_gen`, proses `GA_CHUNK_SIZE=3` gen, return `partial:true` jika belum tuntas. 3. Endpoint `/run_optimization` auto-buat `state_key` saat `chunk:true` tanpa `state_key` (run baru). 4. Frontend `runOptimization()` loop: kirim chunk → terima `state_key` + `partial` → kirim chunk berikutnya → hingga `done:true` → `renderResult`. 5. Guard: state dengan status `done` tidak di-resume (KeyError `'gen'`). |
| Verifikasi | Test 4-chunk `max_gen=10` di localhost: chunk 1-3 = `partial:true` (1.0s+0.8s+1.0s), chunk 4 = `done:true` + `final_key` (0.3s). Total 3.2s. Setiap chunk < 75 dtk. |
| Pelajaran | Render hard limit 75 dtk tidak bisa dinaikkan tanpa upgrade; solusi = pecah request, bukan percepat komputasi. Simpan state di SQLite (bukan memory) agar tab ditutup di tengah jalan → bisa di-resume dari chunk berikutnya. |
| Log Keyword | `chunking GA`, `ga_state`, `75 dtk`, `Render timeout`, `partial:true`, `state_key`, `Fix #3` |
| Deploy | BELUM DEPLOY — lokal terverifikasi 2026-12-18 |

### Fix #2 — Root cause 500: GA sample 256 KB terlalu berat
| | |
|---|---|
| Tanggal | 2026-12-17 |
| File | `src/app_main.py` baris 1116, `Procfile`, `src/templates/index.html` |
| Masalah | `run_optimization` 500 persisten walau `max_gen=100` — tidak hanya cold start |
| Akar | `_fitness_from_cipher` memakai 256 KB sample per individu. GA 50 indiv × 100 gen × 256 KB = ~1.28 GB operasi AES. Di instance Render (1 vCPU, 512 MB RAM), ini > 75 detik. Fix #1 (gunicorn timeout + retry) menangani gejala, bukan akar. |
| Fix | 1) Sample GA 256 KB → 64 KB (`_MAX_SAMPLE`), konsisten dengan evaluasi umum. 2) `request.get_json(silent=True)` mencegah 400 crash. 3) `@app.errorhandler(Exception)` → JSON di semua error. 4) Procfile: gunicorn `--timeout 60` (< Render 75 s). 5) Frontend retry 3x (jeda 8 s / 12 s). |
| Verifikasi | curl `max_gen=100` = 22 dtk, **HTTP 200** (sebelumnya 500). GA 50 gen = 11 dtk. 400 bad JSON tetap HTML (deploy lama) — handler baru belum terkonfirmasi live. |
| Pelajaran | Jangan cap memory per operasi tanpa hitung total komputasi: `individu × generasi × sample_size`. 64 KB × 5000 = 320 MB (aman); 256 KB × 5000 = 1.28 GB (timeout). |
| Log Keyword | `256KB`, `sample`, `fitness`, `AES`, `OOM`, `gunicorn`, `64KB` |
| Deploy | ✅ LIVE 2026-12-17 (commit a650506) — GA 100 gen HTTP 200 terverifikasi via curl |

### Fix #1 — GA 500 di Render: Timeout cold start + gunicorn default
| | |
|---|---|
| Tanggal | 2026-12-17 |
| File | `src/templates/index.html` (baris 96, 313–320, 366–405), `Procfile` |
| Masalah | `run_optimization` mengembalikan HTTP 500 non-JSON di Render |
| Akar | Render free tier timeout 75 detik; instance dingin (cold start 15–30 dtk) + GA 200 generasi (22+ dtk) = melebihi 75 detik. Gunicorn default worker timeout 30 detik juga membunuh worker saat GA masih berjalan. |
| Fix | 1) Turunkan default `max_gen` dari 200 → 100. 2) Tambah `--timeout` di gunicorn. 3) Frontend retry otomatis saat 500/504. 4) Pesan `readJson` menyebut "kemungkinan timeout". |
| Verifikasi | curl test `max_gen=200` = 22 dtk di instance hangat. |
| Pelajaran | Di Render free tier, selalu hitung worst-case: cold start + komputasi. |
| Log Keyword | `timeout`, `500`, `504`, `gunicorn`, `render`, `cold start` |
| Deploy | ✅ LIVE 2026-12-17 (commit 1ca7a82) — supersedes oleh Fix #2 (akar sebenarnya di sample size) |
