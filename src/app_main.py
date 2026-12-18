import os
import random
import time
import math
import collections
import re
import sqlite3
import io
import multiprocessing
import json
import hashlib
import unicodedata
import tempfile
from pathlib import Path
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment
from datetime import datetime

from flask import Flask, render_template, request, jsonify, send_from_directory, send_file
from werkzeug.utils import secure_filename
from PyPDF2 import PdfReader
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad, unpad

# ==========================================
# 2. KONFIGURASI & DATABASE
# ==========================================
app = Flask(__name__)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
app.config['UPLOAD_FOLDER'] = os.path.join(BASE_DIR, 'uploads')
app.config['RESULTS_FOLDER'] = os.path.join(BASE_DIR, 'results')
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024
app.secret_key = os.environ.get('SECRET_KEY') or 'kuncirahasiaskripsi_gabungan'  # fallback dev-only; produksi wajib set SECRET_KEY

POPULATION_SIZE = 50
CHROMOSOME_MODE = 'hex'  # 'hex' atau 'binary' — ganti untuk beralih mode
CHROM_LEN = 32 if CHROMOSOME_MODE == 'hex' else 128
W_ENT = 1/3
W_AVA = 1/3
W_BIT = 1/3
MAX_FITNESS = 100000
# Chunk: berapa generasi yang dikerjakan per request. Dulu 3 (1 gen ≈ 22,5 dtk
# pre-optimasi). Setelah Fix (eliminasi evaluasi ganda + popcount cepat + sample
# deterministik) 1 gen jauh lebih ringan, jadi 15 gen/chunk masih << timeout
# Render 75 dtk. PERHATIKAN: konstanta ini harus DISINKRONKAN dengan GA_CHUNK di
# src/templates/index.html (dipakai sebagai backstop jumlah chunk dari browser).
GA_CHUNK_SIZE = 15

# --- Pool fitness multi-proses (Fix #10) -------------------------------------
# Evaluasi 50 individu per generasi (±85 ms serial, Py 3.12) diparalelkan lewat
# pool `fork`; pool.map MENJAGA urutan input, jadi jalur GA (seed, seleksi,
# kromosom, kunci final) IDENTIK dengan versi serial. Jumlah worker:
#   - env GA_FITNESS_WORKERS=1 → paksa serial
#   - env GA_FITNESS_WORKERS=0/kosong → auto (min CPU & populasi)
# Worker mewarisi data lewat global di bawah (di-set SESBELUM pool di-fork,
# sehingga tiap run memakai train_plain-nya sendiri).

_GA_WORKER_PLAIN = None    # bytes plaintext training run ini
_GA_WORKER_IS_IMAGE = False

def _ga_fitness_worker(chrom):
    """Worker pool: hitung fitness satu kromosom. Harus level modul agar bisa
    di-pickle oleh multiprocessing; hasil = hanya skor (tuple tak perlu)."""
    return GeneticUtils._fitness_from_cipher(
        _GA_WORKER_PLAIN, GeneticUtils.chromosome_to_key_bytes(chrom), _GA_WORKER_IS_IMAGE)[0]

def _ga_fitness_batch(pool, chromosomes):
    """Evaluasi sekumpulan kromosom — paralel bila ada pool, serial bila tidak.
    `pool.map` menjaga urutan input, jadi hasil PERSIS dengan list serial
    (jalur GA tetap deterministik)."""
    if pool is None:
        return [_ga_fitness_worker(c) for c in chromosomes]
    return pool.map(_ga_fitness_worker, chromosomes)

# --- Optimasi popcount (hitung jumlah bit 1) ---------------------------------
# int.bit_count() ada sejak Python 3.10; di 3.9 (venv dev lokal) pakai fallback
# tabel-256 yang tetap jauh lebih cepat dari bin(x).count('1'). Hasil ANGKA
# identik di semua versi Python — hanya kecepatannya yang berbeda.
_HAS_BITCOUNT = hasattr(int, 'bit_count')
_POPCNT8 = [bin(i).count('1') for i in range(256)]  # popcount per byte, 0..255

def _popcount_bytes(data):
    """Jumlah bit 1 dalam bytes. Cepat: bit_count (C) di py>=3.10, tabel-256 di
    versi lama. Pengganti bin(int.from_bytes(...)).count('1') yang lambat."""
    if _HAS_BITCOUNT:
        return int.from_bytes(data, 'big').bit_count()
    tbl = _POPCNT8
    return sum(tbl[b] for b in data)

def _xor_popcount(a, b):
    """Jumlah bit yang berbeda antara dua sequence bytes (XOR lalu popcount) —
    dipakai calculate_avalanche_effect. Angka sama persis dengan
    bin(int(a) ^ int(b)).count('1'), hanya jauh lebih cepat."""
    n = min(len(a), len(b))
    if not n:
        return 0
    x = int.from_bytes(a[:n], 'big') ^ int.from_bytes(b[:n], 'big')
    if _HAS_BITCOUNT:
        return x.bit_count()
    return _popcount_bytes(x.to_bytes(max(1, (x.bit_length() + 7) // 8), 'big'))

os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
os.makedirs(app.config['RESULTS_FOLDER'], exist_ok=True)

DB_NAME = os.path.join(BASE_DIR, 'encryption_history.db')

def init_db():
    conn = sqlite3.connect(DB_NAME)
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            filename TEXT,
            method TEXT,
            key_length INTEGER,
            final_key TEXT,
            fitness REAL,
            time_taken REAL,
            entropy REAL,
            p_value REAL,
            enc_filename TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    # Penambahan Kolom Baru secara Aman (Jika Belum Ada)
    for col, col_type in [('avalanche', 'REAL'), ('corr_plain', 'REAL'), ('corr_cipher', 'REAL'),
                          ('npcr', 'REAL'), ('uaci', 'REAL'), ('time_decryption', 'REAL'),
                          ('pixel_histogram', 'TEXT'), ('fitness_distribution', 'TEXT'),
                          ('fitness_history', 'TEXT'), ('avg_history', 'TEXT'),
                          ('logs', 'TEXT'), ('simulation_html', 'TEXT'), ('key_stats', 'TEXT'),
                          ('corr_type', 'TEXT'), ('corr_n', 'INTEGER'),
                          ('corr_plain_cipher', 'REAL'),
                          ('corr_byte_aad', 'REAL'), ('corr_byte_diff_std', 'REAL')]:
        try: c.execute(f"ALTER TABLE history ADD COLUMN {col} {col_type}")
        except sqlite3.OperationalError: pass 
    c.execute('''
        CREATE TABLE IF NOT EXISTS ga_steps (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            history_id INTEGER NOT NULL,
            ga_steps TEXT,
            FOREIGN KEY (history_id) REFERENCES history(id)
        )
    ''')
    c.execute('''
        CREATE TABLE IF NOT EXISTS ga_state (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            state_key TEXT UNIQUE NOT NULL,
            state_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'running',
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

def save_to_history(data):
    try:
        conn = sqlite3.connect(DB_NAME)
        c = conn.cursor()
        c.execute('''
            INSERT INTO history
            (filename, method, key_length, final_key, fitness, time_taken, entropy, p_value,
            enc_filename, avalanche, corr_plain, corr_cipher, npcr, uaci, time_decryption,
            pixel_histogram, fitness_distribution, fitness_history, avg_history,
            logs, simulation_html, key_stats, corr_type, corr_n, corr_plain_cipher,
            corr_byte_aad, corr_byte_diff_std)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            data['filename'], data['method'], data['key_length'], data['final_key'],
            data['fitness'], data['time_taken'], data['entropy'], data['p_value'],
            data['enc_filename'], data.get('avalanche', 0.0), data.get('corr_plain'),
            data.get('corr_cipher'), data.get('npcr', 0.0), data.get('uaci', 0.0),
            data.get('time_decryption', 0.0),
            json.dumps(data.get('pixel_histogram')) if data.get('pixel_histogram') else None,
            json.dumps(data.get('fitness_distribution')) if data.get('fitness_distribution') else None,
            json.dumps(data.get('fitness_history')) if data.get('fitness_history') else None,
            json.dumps(data.get('avg_history')) if data.get('avg_history') else None,
            json.dumps(data.get('logs')) if data.get('logs') else None,
            data.get('simulation_html') or None,
            json.dumps(data.get('key_stats')) if data.get('key_stats') else None,
            data.get('corr_type'), data.get('corr_n'), data.get('corr_plain_cipher'),
            data.get('corr_byte_aad'), data.get('corr_byte_diff_std')
        ))
        conn.commit()
        history_id = c.lastrowid
        conn.close()
        return history_id
    except Exception as e:
        import traceback
        print(f"Error saving to DB: {e}")
        traceback.print_exc()
        return None

def save_ga_steps(history_id, ga_steps_data):
    try:
        conn = sqlite3.connect(DB_NAME)
        c = conn.cursor()
        c.execute('INSERT INTO ga_steps (history_id, ga_steps) VALUES (?, ?)',
                  (history_id, json.dumps(ga_steps_data)))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error saving GA steps: {e}")

def save_ga_state(state_key, state_data, status='running'):
    try:
        conn = sqlite3.connect(DB_NAME)
        c = conn.cursor()
        payload = json.dumps(state_data, default=str)
        c.execute('''INSERT INTO ga_state (state_key, state_data, status) VALUES (?, ?, ?)
                     ON CONFLICT(state_key) DO UPDATE SET
                       state_data = excluded.state_data,
                       status = excluded.status,
                       updated_at = CURRENT_TIMESTAMP''',
                  (state_key, payload, status))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error saving GA state: {e}")

def load_ga_state(state_key):
    try:
        conn = sqlite3.connect(DB_NAME)
        row = conn.execute("SELECT state_data, status FROM ga_state WHERE state_key = ?", (state_key,)).fetchone()
        conn.close()
        if not row:
            return None
        data = json.loads(row[0])
        data['_status'] = row[1]
        return data
    except Exception as e:
        print(f"Error loading GA state: {e}")
        return None

init_db()

# ==========================================
# 3. UTILITIES
# ==========================================
class PRNG:
    def __init__(self, seed):
        self.seed = int(seed)
        self.random = random.Random(self.seed)
    
    def next(self):
        return self.random.randint(32, 126)

    def randint(self, a, b):
        return self.random.randint(a, b)

class EvaluationUtils:
    # Cap for heavy bit-count operations to bound memory on large files
    _MAX_SAMPLE = 64 * 1024  # 64 KB

    @staticmethod
    def _sample_data(data, limit=None):
        """Ambil sampel deterministik (kepala + ekor) tanpa random —
        reproduciibel antar run & lebih cepat daripada random.sample(list()).
        Estimasi statistik tetap representatif (campuran dua ujung data)."""
        limit = limit or EvaluationUtils._MAX_SAMPLE
        if len(data) <= limit:
            return data
        half = limit // 2
        return data[:half] + data[len(data) - (limit - half):]

    @staticmethod
    def calculate_entropy(data_bytes):
        if not data_bytes: return 0
        sample = EvaluationUtils._sample_data(data_bytes)
        entropy = 0
        length = len(sample)
        counter = collections.Counter(sample)
        for count in counter.values():
            p_x = count / length
            entropy += - p_x * math.log2(p_x)
        return entropy

    @staticmethod
    def calculate_avalanche_effect(ciphertext1_bytes, ciphertext2_bytes):
        c1 = EvaluationUtils._sample_data(ciphertext1_bytes)
        c2 = EvaluationUtils._sample_data(ciphertext2_bytes)
        # Both samples are the same length (capped at _MAX_SAMPLE)
        min_len = min(len(c1), len(c2))
        if not min_len: return 0.0

        diff_bits = _xor_popcount(c1[:min_len], c2[:min_len])

        total_bits = min_len * 8
        if total_bits > 0:
            return (diff_bits / total_bits) * 100
        return 0.0

    @staticmethod
    def calculate_npcr_uaci(cipher1_bytes, cipher2_bytes):
        min_len = min(len(cipher1_bytes), len(cipher2_bytes))
        if min_len == 0: return 0.0, 0.0
        
        diff_count = 0
        sum_diff = 0
        
        for i in range(min_len):
            if cipher1_bytes[i] != cipher2_bytes[i]:
                diff_count += 1
            sum_diff += abs(cipher1_bytes[i] - cipher2_bytes[i])
            
        npcr = (diff_count / min_len) * 100
        uaci = (sum_diff / (255 * min_len)) * 100

        return npcr, uaci

    @staticmethod
    def calculate_psnr(plain_bytes, cipher_bytes, bit_depth=8):
        """Hitung Peak Signal-to-Noise Ratio (dB) antara dua byte sequence.

        plain_bytes, cipher_bytes: bytes sama panjang (atau dipotong ke min).
        >40 dB  ≈  identik visual (komponen selisih kecil)
        <20 dB  ≈  perubahan terlihat jelas
        Infinite (inf) = selisih 0 (identik sempurna)
        """
        min_len = min(len(plain_bytes), len(cipher_bytes))
        if min_len == 0:
            return float('inf')
        a = plain_bytes[:min_len]
        b = cipher_bytes[:min_len]
        mse = sum((x - y) ** 2 for x, y in zip(a, b)) / min_len
        if mse == 0:
            return float('inf')
        peak = (1 << bit_depth) - 1  # 255
        return 10 * math.log10((peak ** 2) / mse)

    @staticmethod
    def monobit_frequency_test(key):
        if isinstance(key, (bytes, bytearray)):
            key_bytes = bytes(key)
        else:
            key_bytes = _prepare_key(key)
        binary_str = ''.join(format(b, '08b') for b in key_bytes)
        n = len(binary_str)
        if n == 0: return {'ones':0, 'zeros':0, 'p_value':0, 'status':"Error"}
        sn = binary_str.count('1') - binary_str.count('0')
        s_obs = abs(sn) / math.sqrt(n)
        p_value = math.erfc(s_obs / math.sqrt(2))
        return {
            'ones': binary_str.count('1'), 'zeros': binary_str.count('0'),
            'p_value': p_value,
            'status': "Lulus (Acak)" if p_value >= 0.01 else "Gagal"
        }

    @staticmethod
    def _pearson(x_vals, y_vals):
        """Koefisien korelasi Pearson (exhaustive).

        r = sum((Xi - Xbar)(Yi - Ybar)) / sqrt(sum((Xi - Xbar)^2) * sum((Yi - Ybar)^2))

        Mengembalikan tuple (r, n). r = None bila varians nol / data kurang.
        """
        n = len(x_vals)
        if n < 2:
            return None, n

        mean_x = sum(x_vals) / n
        mean_y = sum(y_vals) / n

        var_x = sum((xi - mean_x) ** 2 for xi in x_vals) / n
        var_y = sum((yi - mean_y) ** 2 for yi in y_vals) / n

        if var_x == 0 or var_y == 0:
            return None, n

        cov_xy = sum((x_vals[i] - mean_x) * (y_vals[i] - mean_y) for i in range(n)) / n
        return cov_xy / math.sqrt(var_x * var_y), n

    @staticmethod
    def calculate_pixel_correlation(img, direction='horizontal', max_pixels=None):
        """Korelasi antar piksel bertetangga (adjacent pixels), EXHAUSTIVE.

        max_pixels: batasi jumlah piksel yang diuji (dipakai untuk citra cipher
        agar area IV + padding nol tidak ikut terhitung). None = seluruh citra.
        Mengembalikan tuple (r, n).
        """
        gray_img = img.convert('L')
        width, height = gray_img.size
        pixels = gray_img.load()

        if width < 2 or height < 2:
            return None, 0

        total_pixels = width * height
        limit = total_pixels if max_pixels is None else min(max_pixels, total_pixels)

        x_vals = []
        y_vals = []
        count = 0

        for y in range(height):
            if count >= limit:
                break
            for x in range(width):
                if count >= limit:
                    break

                if direction == 'vertical':
                    if y + 1 >= height:
                        continue
                    val2 = pixels[x, y + 1]
                elif direction == 'diagonal':
                    if x + 1 >= width or y + 1 >= height:
                        continue
                    val2 = pixels[x + 1, y + 1]
                else:  # horizontal
                    if x + 1 >= width:
                        continue
                    val2 = pixels[x + 1, y]

                x_vals.append(pixels[x, y])
                y_vals.append(val2)
                count += 1

        return EvaluationUtils._pearson(x_vals, y_vals)

    @staticmethod
    def calculate_byte_adjacent_correlation(data_bytes):
        """Korelasi antar byte bertetangga (byte[i] vs byte[i+1]) dalam satu stream.

        Menghitung Pearson r antara deret byte[i] dan byte[i+1] untuk i=0..n-2.
        Dipakai untuk mengukur korelasi dalam stream plaintext (hex file asli)
        dan stream ciphertext (hex hasil enkripsi).
        Mengembalikan tuple (r, n). n = jumlah pasangan byte yang diuji.
        """
        if len(data_bytes) < 2:
            return None, len(data_bytes)
        x = list(data_bytes[:-1])
        y = list(data_bytes[1:])
        return EvaluationUtils._pearson(x, y)

    @staticmethod
    def calculate_byte_correlation(plain_bytes, cipher_bytes):
        """Korelasi byte plainteks vs cipherteks pada indeks yang sama, EXHAUSTIVE.

        Mengembalikan tuple (r, n).
        """
        min_len = min(len(plain_bytes), len(cipher_bytes))
        if min_len < 2:
            return None, min_len

        x = list(plain_bytes[:min_len])
        y = list(cipher_bytes[:min_len])
        return EvaluationUtils._pearson(x, y)

    @staticmethod
    def calculate_byte_avg_abs_diff(plain_bytes, cipher_bytes):
        """Rata-rata selisih absolut per-byte antara plainteks dan cipherteks.

        Kriptografi bagus: AAD ≈ 64 (setengah rentang 0–255).
        AAD rendah = output masih mirip input.
        Mengembalikan (aad, n).
        """
        min_len = min(len(plain_bytes), len(cipher_bytes))
        if min_len == 0:
            return None, 0
        total = 0
        for i in range(min_len):
            total += abs(plain_bytes[i] - cipher_bytes[i])
        return total / min_len, min_len

    @staticmethod
    def calculate_byte_diff_std(plain_bytes, cipher_bytes):
        """Standar deviasi dari selisih (plain[i] - cipher[i]) per byte.

        Kriptografi bagus (selisih seragam): σ ≈ 73.5 (255/√12).
        σ rendah = selisih terprediksi (kriptan lemah).
        Mengembalikan (std, n).
        """
        min_len = min(len(plain_bytes), len(cipher_bytes))
        if min_len < 2:
            return None, min_len
        diffs = [plain_bytes[i] - cipher_bytes[i] for i in range(min_len)]
        mean_d = sum(diffs) / min_len
        var = sum((d - mean_d) ** 2 for d in diffs) / min_len
        return math.sqrt(var), min_len

S_BOX = [
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16
]
R_CON = [0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36]

def _prepare_key(key_str):
    key_str = key_str.replace(' ', '')
    try: key_bytes = key_str.encode('latin-1')
    except: key_bytes = key_str.encode('utf-8')
    if len(key_bytes) == 32 and len(key_str) == 32 and all(c in '0123456789abcdefABCDEF' for c in key_str):
        try: return bytes.fromhex(key_str)
        except ValueError: pass
    if len(key_bytes) <= 16: return key_bytes.ljust(16, b'\0')
    if len(key_bytes) <= 24: return key_bytes.ljust(24, b'\0')
    return key_bytes.ljust(32, b'\0')[:32]

def _expand_key(key_bytes):
    def sub_word(word): return bytes([S_BOX[b] for b in word])
    def rot_word(word): return word[1:] + word[:1]

    nk = len(key_bytes) // 4
    if nk not in (4, 6, 8): return [], 0, ""
    rounds = {4: 10, 6: 12, 8: 14}[nk]
    aes_ver = {4: "AES-128", 6: "AES-192", 8: "AES-256"}[nk]
    w = [key_bytes[i:i+4] for i in range(0, len(key_bytes), 4)]

    for i in range(nk, 4 * (rounds + 1)):
        temp = w[i-1]
        if i % nk == 0:
            temp = bytes([a ^ b for a, b in zip(sub_word(rot_word(temp)), [R_CON[i // nk], 0, 0, 0])])
        elif nk > 6 and i % nk == 4:
            temp = sub_word(temp)
        w.append(bytes([a ^ b for a, b in zip(w[i-nk], temp)]))
    
    round_keys = [b''.join(w[i*4:(i+1)*4]) for i in range(rounds + 1)]
    return round_keys, rounds, aes_ver

class AESUtils:
    @staticmethod
    def sub_bytes(s): return [S_BOX[b] for b in s]
    
    @staticmethod
    def shift_rows(s):
        return [
            s[0], s[1], s[2], s[3],
            s[5], s[6], s[7], s[4],
            s[10], s[11], s[8], s[9],
            s[15], s[12], s[13], s[14]
        ]

    @staticmethod
    def add_round_key(s, rk): return [a ^ b for a, b in zip(s, rk)]
    
    @staticmethod
    def gmul(a, b):
        p = 0
        for _ in range(8):
            if b & 1: p ^= a
            hi = a & 0x80
            a = (a << 1) & 0xFF
            if hi: a ^= 0x1B
            b >>= 1
        return p

    @staticmethod
    def mix_columns(s):
        new_s = [0]*16
        for c in range(4):
            col = [s[c], s[c+4], s[c+8], s[c+12]]
            new_s[c]    = AESUtils.gmul(col[0],2)^AESUtils.gmul(col[1],3)^AESUtils.gmul(col[2],1)^AESUtils.gmul(col[3],1)
            new_s[c+4]  = AESUtils.gmul(col[0],1)^AESUtils.gmul(col[1],2)^AESUtils.gmul(col[2],3)^AESUtils.gmul(col[3],1)
            new_s[c+8]  = AESUtils.gmul(col[0],1)^AESUtils.gmul(col[1],1)^AESUtils.gmul(col[2],2)^AESUtils.gmul(col[3],3)
            new_s[c+12] = AESUtils.gmul(col[0],3)^AESUtils.gmul(col[1],1)^AESUtils.gmul(col[2],1)^AESUtils.gmul(col[3],2)
        return new_s

    @staticmethod
    def format_hexdump(data, max_bytes=256):
        chunk = bytes(data[:max_bytes])
        lines = []
        for offset in range(0, len(chunk), 16):
            row = chunk[offset:offset + 16]
            hex_part = ' '.join(f'{b:02X}' for b in row)
            ascii_part = ''.join(chr(b) if 32 <= b < 127 else '.' for b in row)
            lines.append(f'{offset:08X}  {hex_part:<47}  |{ascii_part}|')
        return '\n'.join(lines)

    @staticmethod
    def build_cipher_preview(data, is_image, enc_filename, max_bytes=256):
        total = len(data)
        shown = 0 if is_image else min(total, max_bytes)
        return {
            'is_image': bool(is_image),
            'enc_filename': enc_filename,
            'total_bytes': total,
            'total_blocks': total // AES.block_size,
            'shown_bytes': shown,
            'truncated': shown < total,
            'hexdump': AESUtils.format_hexdump(data, shown) if shown else ''
        }

    @staticmethod
    def encrypt_file_aes(file_path, key_str, resize=True):
        try:
            is_image = file_path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tiff'))

            if is_image:
                img = Image.open(file_path).convert('RGB')
                # Simpan dimensi ASLI untuk metadata (dipakai dekripsi untuk
                # mengembalikan citra ke ukuran semula).
                src_w, src_h = img.size
                # Dimensi KERJA (untuk tata letak PNG hasil enkripsi).
                # resize=True  → 256×256 (perilaku lama)
                # resize=False → dimensi asli
                if resize:
                    try: img = img.resize((256, 256), Image.Resampling.LANCZOS)
                    except AttributeError: img = img.resize((256, 256), Image.LANCZOS)
                work_w, work_h = img.size
                orig_w, orig_h = work_w, work_h  # untuk tata letak PNG
                plaintext_bytes = bytearray(img.tobytes())
            else:
                with open(file_path, 'rb') as f: plaintext_bytes = f.read()
            
            key_bytes = _prepare_key(key_str)
            
            # 1. Hitung Waktu Enkripsi
            start_time = time.perf_counter()
            cipher = AES.new(key_bytes, AES.MODE_CBC)
            padded_data = pad(plaintext_bytes, AES.block_size)
            ciphertext_bytes = cipher.encrypt(padded_data)
            iv = cipher.iv
            final_data = iv + ciphertext_bytes
            encryption_time = time.perf_counter() - start_time
            
            # 2. Hitung Waktu Dekripsi (Simulasi In-Memory)
            dec_start_time = time.perf_counter()
            cipher_dec = AES.new(key_bytes, AES.MODE_CBC, iv=iv)
            unpad(cipher_dec.decrypt(ciphertext_bytes), AES.block_size)
            decryption_time = time.perf_counter() - dec_start_time
            
            # Analisis Diferensial (Avalanche, NPCR, UACI)
            avalanche_percentage = 0.0
            npcr_val = 0.0
            uaci_val = 0.0
            correlation_data = None
            
            if plaintext_bytes:
                modified_plaintext = bytearray(plaintext_bytes)
                # Flip bit selalu di blok pertama agar efek avalanche merata.
                # Pada CBC, membalik bit di blok ke-j hanya mengubah blok j..akhir,
                # sehingga flip di tengah data menghasilkan avalanche ~25% (bukan ~50%).
                bit_to_flip_index = 0
                modified_plaintext[bit_to_flip_index] ^= 0x01

                cipher2 = AES.new(key_bytes, AES.MODE_CBC, iv=iv)
                padded_modified = pad(bytes(modified_plaintext), AES.block_size)
                ciphertext2 = cipher2.encrypt(padded_modified)

                avalanche_percentage = EvaluationUtils.calculate_avalanche_effect(ciphertext_bytes, ciphertext2)

                if is_image:
                    npcr_val, uaci_val = EvaluationUtils.calculate_npcr_uaci(ciphertext_bytes, ciphertext2)
            
            filename = os.path.basename(file_path)

            if is_image:
                total_bytes = len(final_data)
                new_h = math.ceil(total_bytes / (orig_w * 3))
                final_bytes = bytes(final_data).ljust(orig_w * new_h * 3, b'\0')
                enc_img = Image.frombytes('RGB', (orig_w, new_h), final_bytes)
                
                meta = PngInfo()
                # Simpan dimensi ASLI sumber agar dekripsi bisa mengembalikan
                # citra ke ukuran semula. work_w/work_h = dimensi kerja
                # (256×256 bila resize=True, dimensi asli bila False).
                meta.add_text("orig_w",  str(src_w))
                meta.add_text("orig_h",  str(src_h))
                meta.add_text("work_w",  str(work_w))
                meta.add_text("work_h",  str(work_h))
                meta.add_text("cipher_len", str(total_bytes))
                
                enc_filename = os.path.splitext(filename)[0] + "_enc.png"
                enc_path = os.path.join(app.config['RESULTS_FOLDER'], enc_filename)
                enc_img.save(enc_path, "PNG", pnginfo=meta)
                ascii_preview = "Data gambar dienkripsi ke berkas PNG (Mode CBC)."
                
                # Korelasi berbasis hex file:
                # corr_plain  = korelasi byte bertetangga pada berkas asli (sebelum enkripsi)
                # corr_cipher = korelasi byte bertetangga pada output enkripsi (IV + ciphertext)
                with open(file_path, 'rb') as f:
                    plain_file_bytes = f.read()
                corr_h_plain, n_plain = EvaluationUtils.calculate_byte_adjacent_correlation(plain_file_bytes)
                corr_h_cipher, n_cipher = EvaluationUtils.calculate_byte_adjacent_correlation(bytes(final_data))

                correlation_data = {
                    'type': 'byte_adjacent',
                    'plain': corr_h_plain,
                    'cipher': corr_h_cipher,
                    'n_plain': n_plain,
                    'n_cipher': n_cipher,
                }

                plain_hist = [0] * 256
                for b in plaintext_bytes:
                    plain_hist[b] += 1
                cipher_hist = [0] * 256
                for b in ciphertext_bytes:
                    cipher_hist[b] += 1
                pixel_histogram_data = {'plain': plain_hist, 'cipher': cipher_hist}
            else:
                enc_filename = f"{filename}.enc"
                enc_path = os.path.join(app.config['RESULTS_FOLDER'], enc_filename)
                with open(enc_path, 'wb') as f: f.write(final_data)
                ascii_preview = final_data[:500].decode('latin-1', errors='replace')

                # Korelasi berbasis hex file:
                # corr_plain  = korelasi byte bertetangga pada berkas asli (sebelum enkripsi)
                # corr_cipher = korelasi byte bertetangga pada output enkripsi (IV + ciphertext)
                corr_val, n_plain = EvaluationUtils.calculate_byte_adjacent_correlation(plaintext_bytes)
                aad_val, n_aad = EvaluationUtils.calculate_byte_avg_abs_diff(
                    plaintext_bytes, ciphertext_bytes
                )
                dstd_val, n_dstd = EvaluationUtils.calculate_byte_diff_std(
                    plaintext_bytes, ciphertext_bytes
                )
                corr_ciph_val, n_ciph = EvaluationUtils.calculate_byte_adjacent_correlation(bytes(final_data))
                correlation_data = {
                    'type': 'byte_adjacent',
                    'plain': corr_val,
                    'cipher': corr_ciph_val,
                    'n_plain': n_plain,
                    'n_cipher': n_ciph,
                    'aad': aad_val,
                    'diff_std': dstd_val,
                }

                plain_hist = [0] * 256
                for b in plaintext_bytes:
                    plain_hist[b] += 1
                cipher_hist = [0] * 256
                for b in ciphertext_bytes:
                    cipher_hist[b] += 1
                pixel_histogram_data = {'plain': plain_hist, 'cipher': cipher_hist}
            
            entropy_val = EvaluationUtils.calculate_entropy(final_data)
            key_stats = EvaluationUtils.monobit_frequency_test(key_bytes)
            
            key_schedule_html = AESUtils.generate_round_keys_html(key_bytes)
            first_block = padded_data[:16]
            sim_html = AESUtils.simulate_aes_block_html(first_block, key_bytes, len(padded_data))

            byte_aad_val = correlation_data.get('aad') if correlation_data else None
            byte_dstd_val = correlation_data.get('diff_std') if correlation_data else None

            return {
                'success': True, 'enc_filename': enc_filename, 'ascii_preview': ascii_preview,
                'preview': AESUtils.build_cipher_preview(final_data, is_image, enc_filename),
                'metrics': {
                    'time_taken_sec': f"{encryption_time:.6f}",
                    'time_decryption_sec': f"{decryption_time:.6f}",
                    'entropy': f"{entropy_val:.5f}",
                    'key_stats': key_stats,
                    'avalanche': f"{avalanche_percentage:.2f}%",
                    'correlation': correlation_data,
                    'npcr': f"{npcr_val:.4f}",
                    'uaci': f"{uaci_val:.4f}",
                    'pixel_histogram': pixel_histogram_data,
                    'byte_aad': byte_aad_val,
                    'byte_diff_std': byte_dstd_val,
                },
                'simulation_html': key_schedule_html + sim_html
            }
        except Exception as e: return {'success': False, 'error': str(e)}

    @staticmethod
    def decrypt_file_aes(file_path, key_str):
        try:
            key_bytes = _prepare_key(key_str)
            start_time = time.perf_counter()
            psnr_val = None  # default untuk semua cabang

            is_enc_image = False
            img_meta = {}
            if file_path.lower().endswith('.png'):
                try:
                    with Image.open(file_path) as img_src:
                        img_src.load()
                        if 'cipher_len' in img_src.text:
                            is_enc_image = True
                            img_meta['w']   = int(img_src.text.get('orig_w', 256))
                            img_meta['h']   = int(img_src.text.get('orig_h', 256))
                            # work_w/work_h: dimensi kerja saat enkripsi
                            # (256×256 bila resize=True, dimensi asli bila False).
                            # Bila metadata lama (sebelum fix ini), fallback ke
                            # dimensi PNG aktual sebagai proxy.
                            _png_w, _png_h = img_src.size
                            img_meta['ww']  = int(img_src.text.get('work_w',  _png_w))
                            img_meta['wh']  = int(img_src.text.get('work_h',  _png_h))
                            img_meta['len'] = int(img_src.text['cipher_len'])
                except: pass

            if is_enc_image:
                img = Image.open(file_path).convert('RGB')
                raw_bytes = img.tobytes()[:img_meta['len']]

                iv = raw_bytes[:16]
                ciphertext = raw_bytes[16:]
                cipher = AES.new(key_bytes, AES.MODE_CBC, iv=iv)
                plain_bytes = unpad(cipher.decrypt(ciphertext), AES.block_size)

                # plain_bytes berukuran work_w × work_h × 3.
                # Buat citra kerja, lalu resize ke dimensi asli sumber.
                work_w, work_h = img_meta.get('ww', 256), img_meta.get('wh', 256)
                work_img = Image.frombytes('RGB', (work_w, work_h), plain_bytes)
                src_w, src_h = img_meta['w'], img_meta['h']
                if (src_w, src_h) != (work_w, work_h):
                    try: dec_img = work_img.resize((src_w, src_h), Image.Resampling.LANCZOS)
                    except AttributeError: dec_img = work_img.resize((src_w, src_h), Image.LANCZOS)
                else:
                    dec_img = work_img

                original_name = os.path.basename(file_path).replace('_enc.png', '_dec.png')
                if original_name == os.path.basename(file_path): original_name = "dec_" + original_name
                dec_filename = "HASIL_DEKRIPSI_" + original_name
                dec_img.save(os.path.join(app.config['RESULTS_FOLDER'], dec_filename))

                # PSNR terhadap citra sumber (jika ada di uploads/):
                # bandingkan hasil dekripsi (src_w×src_h) dengan citra sumber
                # di-resize ke dimensi yang sama agar ukuran cocok.
                src_path = os.path.join(app.config['UPLOAD_FOLDER'],
                                        original_name.replace('_dec.png', '.jpeg'))
                if not os.path.exists(src_path):
                    src_path = os.path.join(app.config['UPLOAD_FOLDER'],
                                            original_name.replace('_dec.png', '.png'))
                if not os.path.exists(src_path):
                    src_path = os.path.join(app.config['UPLOAD_FOLDER'],
                                            original_name.replace('_dec.png', '.jpg'))
                if os.path.exists(src_path):
                    try:
                        src_img = Image.open(src_path).convert('RGB')
                        if src_img.size != (img_meta['w'], img_meta['h']):
                            try: src_img = src_img.resize((img_meta['w'], img_meta['h']), Image.Resampling.LANCZOS)
                            except AttributeError: src_img = src_img.resize((img_meta['w'], img_meta['h']), Image.LANCZOS)
                        # Bandingkan citra hasil dekripsi (src_w×src_h) dgn
                        # citra sumber yang sudah di-resize ke ukuran sama.
                        psnr_val = EvaluationUtils.calculate_psnr(
                            src_img.tobytes(), dec_img.tobytes()
                        )
                    except Exception:
                        psnr_val = None
                decrypt_time = time.perf_counter() - start_time
            else:
                with open(file_path, 'rb') as f: file_content = f.read()
                iv = file_content[:16]
                ciphertext = file_content[16:]
                
                cipher = AES.new(key_bytes, AES.MODE_CBC, iv=iv)
                plain_bytes = unpad(cipher.decrypt(ciphertext), AES.block_size)
                
                decrypt_time = time.perf_counter() - start_time
                original_name = os.path.basename(file_path).replace('.enc', '')
                if not original_name.lower().endswith(('.pdf', '.txt', '.png', '.jpg', '.jpeg')): original_name += '.pdf'
                
                if '_enc' in file_path.lower() and not file_path.lower().endswith('.png'):
                    original_name = original_name.replace('_enc', '')
                
                dec_filename = f"HASIL_DEKRIPSI_{original_name}"
                with open(os.path.join(app.config['RESULTS_FOLDER'], dec_filename), 'wb') as f: f.write(plain_bytes)
                
            ret = {'success': True, 'dec_filename': dec_filename, 'time_taken': f"{decrypt_time:.6f}"}
            if psnr_val is not None:
                ret['psnr_db'] = round(psnr_val, 2)
            return ret
        except Exception as e: return {'success': False, 'error': str(e)}

    @staticmethod
    def generate_round_keys_html(key_bytes):
        round_keys, rounds, aes_ver = _expand_key(key_bytes)
        if not round_keys: return ""
        
        html = [f"<div class='mt-3 mb-2'><strong>>> AES Key Schedule ({aes_ver} - {rounds} Rounds)</strong></div>"]
        html.append("<div class='table-responsive' style='max-height: 300px; overflow-y: auto;'>")
        html.append("<table class='table table-sm table-bordered table-striped mb-0' style='font-size: 0.8em; font-family: monospace; text-align: center;'>")
        html.append("<thead class='table-dark'><tr><th>Round</th><th>Round Key (Hex)</th><th>Bits</th></tr></thead><tbody>")
        for r, round_key in enumerate(round_keys):
            html.append(f"<tr><td>{r}</td><td>{round_key.hex().upper()}</td><td>{len(round_key)*8}</td></tr>")
        html.append("</tbody></table></div>")
        return "".join(html)

    @staticmethod
    def simulate_aes_block_html(plaintext_block, key_bytes, total_len=0):
        round_keys, rounds, _ = _expand_key(key_bytes)
        if not round_keys: return ""

        state = list(plaintext_block)

        def format_grid(st, title, color="bg-light"):
            h = [f"<div class='col-md-3 mb-2'><div class='card'><div class='card-header py-1 small fw-bold {color}'>{title}</div><div class='card-body p-1'><table class='table table-bordered table-sm mb-0' style='font-size:0.65em; text-align:center'>"]
            for r in range(4):
                h.append("<tr>")
                for c in range(4):
                    h.append(f"<td>{st[r*4 + c]:02X}</td>")
                h.append("</tr>")
            h.append("</table></div></div></div>")
            return "".join(h)

        count_info = f" (Blok 1 dari {total_len // 16:,} Total Blok)" if total_len > 0 else " (Blok Pertama - 16 Bytes)"
        html = [f"<div class='mt-4 mb-2'><strong>>>> Simulasi Proses Enkripsi{count_info}</strong></div>"]
        if total_len > 16:
            html.append(f"<div class='alert alert-light border py-1 small text-muted'>ℹ️ Catatan: Karena keterbatasan tampilan log, hanya blok pertama (16 byte) yang divisualisasikan. Total ukuran data terenkripsi: {total_len:,} bytes.</div>")
        
        html.append("<div class='row mb-3'>")
        html.append(format_grid(state, "Input (Plaintext)", "bg-secondary text-white"))
        
        state = AESUtils.add_round_key(state, round_keys[0])
        html.append(format_grid(state, "Round 0 (AddRoundKey)"))
        html.append("</div>")
        
        for r in range(1, rounds):
            html.append("<div class='row mb-3'>")
            state = AESUtils.sub_bytes(state)
            html.append(format_grid(state, f"R{r}: SubBytes", "bg-info bg-opacity-25"))
            state = AESUtils.shift_rows(state)
            html.append(format_grid(state, f"R{r}: ShiftRows", "bg-info bg-opacity-25"))
            state = AESUtils.mix_columns(state)
            html.append(format_grid(state, f"R{r}: MixColumns", "bg-info bg-opacity-25"))
            state = AESUtils.add_round_key(state, round_keys[r])
            html.append(format_grid(state, f"R{r}: AddRoundKey", "bg-info bg-opacity-25"))
            html.append("</div>")
        
        html.append("<div class='row mb-3'>")
        state = AESUtils.sub_bytes(state)
        html.append(format_grid(state, f"R{rounds}: SubBytes", "bg-warning bg-opacity-25"))
        state = AESUtils.shift_rows(state)
        html.append(format_grid(state, f"R{rounds}: ShiftRows", "bg-warning bg-opacity-25"))
        state = AESUtils.add_round_key(state, round_keys[rounds])
        html.append(format_grid(state, f"R{rounds}: AddRoundKey", "bg-warning bg-opacity-25"))
        
        html.append(format_grid(state, "Output (Ciphertext)", "bg-success text-white"))
        html.append("</div>")
        
        return "".join(html)

    @staticmethod
    def simulate_aes_block_data(plaintext_block, key_bytes):
        round_keys, rounds, aes_ver = _expand_key(key_bytes)
        if not round_keys: return aes_ver, rounds, [], []

        state = list(plaintext_block)
        steps = [{'tahap': 'Input (Plaintext)', 'state': list(state)}]

        state = AESUtils.add_round_key(state, round_keys[0])
        steps.append({'tahap': 'Round 0: AddRoundKey', 'state': list(state)})

        for r in range(1, rounds):
            state = AESUtils.sub_bytes(state)
            steps.append({'tahap': f'Round {r}: SubBytes', 'state': list(state)})
            state = AESUtils.shift_rows(state)
            steps.append({'tahap': f'Round {r}: ShiftRows', 'state': list(state)})
            state = AESUtils.mix_columns(state)
            steps.append({'tahap': f'Round {r}: MixColumns', 'state': list(state)})
            state = AESUtils.add_round_key(state, round_keys[r])
            steps.append({'tahap': f'Round {r}: AddRoundKey', 'state': list(state)})

        state = AESUtils.sub_bytes(state)
        steps.append({'tahap': f'Round {rounds}: SubBytes', 'state': list(state)})
        state = AESUtils.shift_rows(state)
        steps.append({'tahap': f'Round {rounds}: ShiftRows', 'state': list(state)})
        state = AESUtils.add_round_key(state, round_keys[rounds])
        steps.append({'tahap': f'Round {rounds}: AddRoundKey', 'state': list(state)})

        steps.append({'tahap': 'Output (Ciphertext)', 'state': list(state)})

        rk_data = [{'round': r, 'key_hex': rk.hex().upper()} for r, rk in enumerate(round_keys)]
        return aes_ver, rounds, rk_data, steps

def _ehr_clean_text(text):
    if not text: return ""
    text = unicodedata.normalize('NFKC', text)
    text = re.sub(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]', '', text)
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n\s*\n+', '\n', text)
    return text.strip()

def _ehr_strip_symbols(text, keep_space=False):
    if not text: return ""
    if keep_space:
        text = re.sub(r'[^A-Za-z0-9 \n]', '', text)
        text = re.sub(r'[ \t]+', ' ', text)
        text = re.sub(r'(?m)^ +| +$', '', text)
        return text.strip()
    return re.sub(r'[^A-Za-z0-9]', '', text)

def _ehr_preprocess(text, keep_space=False):
    return _ehr_strip_symbols(_ehr_clean_text(text), keep_space=keep_space)

PDF_METADATA_PATTERNS = [
    (r"Name:\s*(.*?)\s*DOB:", 'Name'), (r"DOB:\s*(.*?)\s*Age:", 'DOB'),
    (r"Age:\s*(.*?)\s*Sex:", 'Age'), (r"Sex:\s*(.*?)\s*SSN:", 'Sex'),
    (r"SSN:\s*(.*?)\s*Hospital ID:", 'SSN'),
    (r"Hospital ID:\s*(.*?)\s*Patient Lifestyle", 'Hospital ID'),
    (r"Recorded Date:\s*(\d{2}/\d{2}/\d{4})", 'Recorded Date'),
    (r"Doctor Name:\s*(.*?)\s*Doctor Unique ID:", 'Doctor Name'),
    (r"Doctor Unique ID:\s*([A-Z0-9]+)", 'Doctor Unique ID')
]

def _extract_pdf_text(file_path):
    """Coba PdfReader biasa dulu; jika kosong → OCR ocrmypdf (fallback)."""
    try:
        reader = PdfReader(file_path)
        text = "".join((p.extract_text() or "") for p in reader.pages)
        if text.strip():
            return text
    except Exception:
        pass
    # Fallback: OCR
    try:
        import ocrmypdf
        import tempfile
        orig_path = os.environ.get('PATH', '')
        if '/opt/homebrew/bin' not in orig_path:
            os.environ['PATH'] = '/opt/homebrew/bin:' + orig_path
        tmp = tempfile.NamedTemporaryFile(suffix='.pdf', delete=False)
        ocrmypdf.ocr(file_path, tmp.name, skip_text=True, language='ind+eng')
        tmp.close()
        reader2 = PdfReader(tmp.name)
        ocr_text = "".join((p.extract_text() or "") for p in reader2.pages)
        os.unlink(tmp.name)
        return ocr_text
    except Exception:
        return ""

class GeneticUtils:
    @staticmethod
    def _display_cols(chrom_len):
        return chrom_len // 2 if CHROMOSOME_MODE == 'hex' else chrom_len

    @staticmethod
    def _render_row_cells(chrom, swap_indices=None, mutation_indices=None, inversion_indices=None):
        is_hex = CHROMOSOME_MODE == 'hex'
        if not is_hex:
            for i, gene in enumerate(chrom):
                style = ""
                if swap_indices is not None and i in swap_indices:
                    style = "background-color:#ffe69c; fw-bold"
                if mutation_indices is not None and i in mutation_indices:
                    style = "background-color:#f8d7da; color:#842029; fw-bold border:2px solid red;"
                elif inversion_indices is not None and i in inversion_indices:
                    style = "background-color:#cfe2ff; color:#084298;"
                yield f"<td style='{style}'>{gene}</td>"
        else:
            chrom_str = chrom if isinstance(chrom, str) else ''.join(chrom)
            for i in range(0, len(chrom_str), 2):
                cell_val = chrom_str[i:i+2].upper()
                char_pair = {i, i + 1}
                style = ""
                if swap_indices is not None and char_pair & swap_indices:
                    style = "background-color:#ffe69c; fw-bold"
                if mutation_indices is not None and char_pair & mutation_indices:
                    style = "background-color:#f8d7da; color:#842029; fw-bold border:2px solid red;"
                elif inversion_indices is not None and char_pair & inversion_indices:
                    style = "background-color:#cfe2ff; color:#084298;"
                yield f"<td style='{style}'>{cell_val}</td>"

    @staticmethod
    def format_matrix_html(population, title):
        if not population: return ""
        chrom_len = len(population[0])
        html = [f"<div class='mt-3 mb-2'><strong>>> {title}</strong></div>"] if title else []
        html.append("<div class='table-responsive' style='overflow-x: auto; white-space: nowrap; border: 1px solid #ccc;'>")
        html.append("<table class='table table-sm table-bordered table-striped mb-0' style='font-size: 0.75em; text-align: center; font-family: monospace;'>")
        html.append("<thead class='table-dark'><tr>")
        html.append("<th style='position: sticky; left: 0; z-index: 1;'>Individu</th>") 
        num_cols = GeneticUtils._display_cols(chrom_len)
        for g in range(num_cols): html.append(f"<th>G{g+1}</th>")
        html.append("</tr></thead><tbody>")
        for i, chrom in enumerate(population):
            html.append("<tr>")
            html.append(f"<td class='fw-bold bg-light' style='position: sticky; left: 0;'>Kromosom {i+1}</td>")
            html.append("".join(GeneticUtils._render_row_cells(chrom)))
            html.append("</tr>")
        html.append("</tbody></table></div>")
        return "".join(html)

    @staticmethod
    def _hex_to_bin(hex_str):
        cleaned = (hex_str if isinstance(hex_str, str) else ''.join(hex_str))
        cleaned = cleaned.replace(' ', '').lower()
        out = []
        for ch in cleaned:
            if ch in '0123456789abcdef':
                out.append(f'{int(ch, 16):04b}')
            else:
                out.append('0000')
        return ''.join(out)

    @staticmethod
    def _render_binary_rows_chrom(chrom):
        bin_str = GeneticUtils._hex_to_bin(chrom)
        for bit in bin_str:
            yield f"<td>{bit}</td>"

    @staticmethod
    def format_binary_matrix_html(population, title):
        if not population: return ""
        first_bin = GeneticUtils._hex_to_bin(population[0])
        num_cols = len(first_bin)
        html = [f"<div class='mt-3 mb-2'><strong>>> {title}</strong></div>"] if title else []
        html.append("<div class='table-responsive' style='overflow-x: auto; white-space: nowrap; border: 1px solid #ccc;'>")
        html.append("<table class='table table-sm table-bordered table-striped mb-0' style='font-size: 0.75em; text-align: center; font-family: monospace;'>")
        html.append("<thead class='table-dark'><tr>")
        html.append("<th style='position: sticky; left: 0; z-index: 1;'>Individu</th>")
        for g in range(num_cols): html.append(f"<th>G{g+1}</th>")
        html.append("</tr></thead><tbody>")
        for i, chrom in enumerate(population):
            html.append("<tr>")
            html.append(f"<td class='fw-bold bg-light' style='position: sticky; left: 0;'>Kromosom {i+1}</td>")
            html.append("".join(GeneticUtils._render_binary_rows_chrom(chrom)))
            html.append("</tr>")
        html.append("</tbody></table></div>")
        return "".join(html)

    @staticmethod
    def process_file_binary(file_path, key_str):
        return AESUtils.encrypt_file_aes(file_path, key_str)

    @staticmethod
    def manual_decryption(file_path, key_str): 
        return AESUtils.decrypt_file_aes(file_path, key_str)

    @staticmethod
    def generate_key_from_metadata(file_path, key_length=32):
        try:
            stat = os.stat(file_path)
            content_text = ""
            with open(file_path, 'rb') as f: raw_bytes = f.read() 
            binary_preview = raw_bytes.hex().upper()[:500] 

            is_image = file_path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tiff'))

            metadata = {
                'filename': os.path.basename(file_path),
                'size': f"{stat.st_size / 1024:.2f} KB",
                'type': "Image Hash" if is_image else "PDF Metadata",
                'modified': datetime.fromtimestamp(stat.st_mtime).strftime('%Y-%m-%d %H:%M:%S'),
            }

            if is_image:
                file_hash = hashlib.sha256(raw_bytes).hexdigest().upper()
                final_key = file_hash[:key_length].ljust(key_length, 'X')
                return {'metadata': metadata, 'generated_key': final_key, 'plaintext_sample': 'medical image'}
            else:
                if file_path.lower().endswith('.pdf'):
                    content_text = _extract_pdf_text(file_path)
                else: return {'error': 'Bukan PDF atau Gambar yang didukung'}

                content_text = _ehr_clean_text(content_text)
                data = {}
                patterns = PDF_METADATA_PATTERNS
                for pat, key in patterns:
                    match = re.search(pat, content_text, re.DOTALL | re.IGNORECASE)
                    if match: data[key] = match.group(1)

                raw_string = "".join(data.values()) if data else content_text
                raw_key = _ehr_strip_symbols(raw_string)
                if not raw_key:
                    # PDF scan: gunakan SHA256 dari isi file sebagai kunci (sama seperti gambar)
                    with open(file_path, 'rb') as f:
                        file_hash = hashlib.sha256(f.read()).hexdigest().upper()
                    final_key = file_hash[:key_length].ljust(key_length, 'X')
                    return {'metadata': metadata, 'generated_key': final_key,
                            'plaintext_sample': '(PDF scan, kunci dari hash file)',
                            'source': 'pdf_scan_hash'}

                final_key = raw_key[:key_length]
                teks_full   = _ehr_preprocess(content_text, keep_space=True)
                plaintext_sample = teks_full[:500]
                # Hex representation dikirim sebagai field tersendiri
                hex_representation = teks_full.encode('utf-8').hex().upper()

                return {'metadata': metadata, 'generated_key': final_key, 'plaintext_sample': plaintext_sample, 'hex_representation': hex_representation}
        except Exception as e: return {'error': str(e)}

    @staticmethod
    def chromosome_to_key_bytes(chromosome):
        if CHROMOSOME_MODE == 'hex':
            hex_str = chromosome[:CHROM_LEN].ljust(CHROM_LEN, '0')
            return bytes.fromhex(hex_str)
        else:
            bits = ''.join('1' if b else '0' for b in chromosome[:CHROM_LEN])
            if len(bits) < CHROM_LEN:
                bits = bits.ljust(CHROM_LEN, '0')
            return bytes(int(bits[i:i+8], 2) for i in range(0, CHROM_LEN, 8))

    @staticmethod
    def chromosome_to_hex_key(chromosome):
        if CHROMOSOME_MODE == 'hex':
            hex_str = chromosome[:CHROM_LEN].upper()
            return ' '.join(hex_str[i:i+2] for i in range(0, len(hex_str), 2))
        else:
            return GeneticUtils.chromosome_to_key_bytes(chromosome).hex().upper()

    @staticmethod
    def _load_training_plain(file_path):
        # teruskan Path atau str; .lower() hanya ada di str
        is_image = str(file_path).lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tiff'))
        if is_image:
            img = Image.open(file_path).convert('RGB')
            try: img = img.resize((256, 256), Image.Resampling.LANCZOS)
            except AttributeError: img = img.resize((256, 256), Image.LANCZOS)
            return bytes(img.tobytes()), True
        with open(file_path, 'rb') as f:
            return f.read(), False

    @staticmethod
    def _fitness_from_cipher(plain_bytes, key_bytes, is_image):
        fixed_iv = b'\x00' * 16
        # Cap input to 64 KB (same as _MAX_SAMPLE) — 256 KB was too slow
        # for GA (50 individuals × 100 gens = ~1.28 GB AES work on Render)
        sample = plain_bytes[: EvaluationUtils._MAX_SAMPLE]
        cipher = AES.new(key_bytes, AES.MODE_CBC, iv=fixed_iv)
        padded = pad(sample, AES.block_size)
        c1 = cipher.encrypt(padded)

        entropy = EvaluationUtils.calculate_entropy(c1)
        ent_norm = min(entropy / 8.0, 1.0)

        modified = bytearray(sample)
        bit_to_flip = 0 if is_image else len(modified) // 2
        modified[bit_to_flip] ^= 0x01
        cipher2 = AES.new(key_bytes, AES.MODE_CBC, iv=fixed_iv)
        c2 = cipher2.encrypt(pad(bytes(modified), AES.block_size))
        ae = EvaluationUtils.calculate_avalanche_effect(c1, c2)
        ava_norm = 1 - abs(ae - 50.0) / 50.0

        c1_sample = EvaluationUtils._sample_data(c1)
        total_bits = len(c1_sample) * 8
        ones = _popcount_bytes(c1_sample)
        frac1 = ones / total_bits if total_bits else 0.5
        bit_norm = 1 - 2 * abs(frac1 - 0.5)

        fitness = (W_ENT * ent_norm + W_AVA * ava_norm + W_BIT * bit_norm) * MAX_FITNESS
        return fitness, ent_norm, ava_norm, bit_norm

    @staticmethod
    def extract_raw_source(file_path):
        with open(file_path, 'rb') as f:
            raw_bytes = f.read()
        if file_path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tiff')):
            return hashlib.sha256(raw_bytes).hexdigest().upper()
        if file_path.lower().endswith('.pdf'):
            content_text = _extract_pdf_text(file_path)
            if not content_text:
                content_text = raw_bytes.hex()
            content_text = _ehr_clean_text(content_text)
            data = {}
            for pat, key in PDF_METADATA_PATTERNS:
                match = re.search(pat, content_text, re.DOTALL | re.IGNORECASE)
                if match: data[key] = match.group(1)
            raw_string = "".join(data.values()) if data else content_text
            raw_key = _ehr_strip_symbols(raw_string)
            return raw_key
        return hashlib.sha256(raw_bytes).hexdigest().upper()

    @staticmethod
    def _derive_seed(file_path, is_image, train_plain):
        if is_image:
            h = hashlib.sha256(train_plain).hexdigest()
        else:
            h = hashlib.sha256(GeneticUtils.extract_raw_source(file_path).encode('utf-8')).hexdigest()
        return int(h, 16) % (2 ** 32)

    @staticmethod
    def tournament_selection(population, fitness_scores, base_seed, debug=False):
        selected = []
        debug_html = [] 
        step_data = []
        temp_seed = base_seed + int(sum(fitness_scores))
        chrom_len = len(population[0]) if population else 0

        for i in range(2): 
            pengacak = PRNG(temp_seed)
            tournament_indices = [pengacak.randint(0, len(population) - 1) for _ in range(3)]
            tournament_fitness = [fitness_scores[idx] for idx in tournament_indices]
            
            best_val = max(tournament_fitness)
            best_local_idx = tournament_fitness.index(best_val)
            best_pop_idx = tournament_indices[best_local_idx]
            winner_chrom = population[best_pop_idx]
            
            selected.append(winner_chrom)

            chrom_key = lambda c: c if isinstance(c, str) else ''.join(str(g) for g in c)
            step_data.append({
                'parent_no': i + 1,
                'kandidat': [{'idx': idx + 1, 'krom': GeneticUtils.chromosome_to_hex_key(population[idx]), 'fitness': fit}
                             for idx, fit in zip(tournament_indices, tournament_fitness)],
                'winner_idx': best_pop_idx + 1,
                'winner_krom': GeneticUtils.chromosome_to_hex_key(winner_chrom),
                'winner_fitness': best_val
            })
            
            if debug:
                debug_html.append(f"<div class='mt-3 mb-1 fw-bold text-primary'>Induk {i+1}</div>")
                debug_html.append("<div class='table-responsive mb-2'>")
                debug_html.append("<table class='table table-bordered table-sm table-striped mb-0' style='font-size: 0.7em; text-align: center; font-family: monospace;'>")
                debug_html.append("<thead class='table-dark'><tr><th>Kandidat</th>")
                num_cols = GeneticUtils._display_cols(chrom_len)
                for g in range(num_cols): debug_html.append(f"<th>G{g+1}</th>")
                debug_html.append("<th>Fitness</th></tr></thead><tbody>")
                
                for idx, fit in zip(tournament_indices, tournament_fitness):
                    row_style = "table-info fw-bold" if idx == best_pop_idx else ""
                    debug_html.append(f"<tr class='{row_style}'>")
                    debug_html.append(f"<td class='text-nowrap'>Kromosom {idx+1}</td>")
                    debug_html.append("".join(GeneticUtils._render_row_cells(population[idx])))
                    debug_html.append(f"<td class='fw-bold text-danger'>{fit:.0f}</td></tr>")
                debug_html.append("</tbody></table></div>")
                
                debug_html.append(f"<div class='mb-1 fw-bold text-success'>Pemenang Induk {i+1}</div>")
                debug_html.append("<div class='table-responsive mb-4'>")
                debug_html.append("<table class='table table-bordered table-sm' style='font-size: 0.7em; text-align: center; font-family: monospace; border: 2px solid #198754;'>")
                debug_html.append("<thead class='table-success'><tr><th>Pemenang</th>")
                for g in range(num_cols): debug_html.append(f"<th>G{g+1}</th>")
                debug_html.append("<th>Fitness</th></tr></thead><tbody><tr>")
                debug_html.append(f"<td class='fw-bold'>Kromosom {best_pop_idx+1}</td>")
                debug_html.append("".join(GeneticUtils._render_row_cells(winner_chrom)))
                debug_html.append(f"<td class='fw-bold'>{best_val:.0f}</td></tr></tbody></table></div>")

            temp_seed += 1
            
        if debug: return selected, "".join(debug_html), step_data
        return selected

    @staticmethod
    def uniform_crossover(parent1, parent2, crossover_rate, base_seed, chrom_len, debug=False):
        if CHROMOSOME_MODE == 'hex':
            child1, child2 = list(parent1), list(parent2)
            seed_sum = sum(ord(c) for c in parent1) + sum(ord(c) for c in parent2)
        else:
            child1, child2 = parent1.copy(), parent2.copy()
            seed_sum = sum(parent1) + sum(parent2)
        pengacak = PRNG(base_seed + seed_sum)
        swap_indices = []
        occurred = False
        
        if pengacak.randint(0, 99) < crossover_rate:
            occurred = True
            for i in range(chrom_len):
                if pengacak.randint(0, 99) < 50:
                    child1[i], child2[i] = parent2[i], parent1[i]
                    swap_indices.append(i)

        if CHROMOSOME_MODE == 'hex':
            child1, child2 = ''.join(child1), ''.join(child2)

        cross_data = {
            'parent1': GeneticUtils.chromosome_to_hex_key(parent1) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in parent1),
            'parent2': GeneticUtils.chromosome_to_hex_key(parent2) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in parent2),
            'child1': GeneticUtils.chromosome_to_hex_key(child1) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in child1),
            'child2': GeneticUtils.chromosome_to_hex_key(child2) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in child2),
            'swap_positions': swap_indices,
            'occurred': occurred
        }

        debug_html = ""
        if debug:
            debug_html += f"<div class='mt-3 mb-1 fw-bold text-primary'>Simulasi Crossover Uniform (Induk 1 & 2)</div>"
            if not occurred: debug_html += f"<div class='alert alert-warning py-1 small'>Crossover tidak terjadi (Probabilitas < {crossover_rate}%)</div>"
            
            debug_html += "<div class='table-responsive mb-4'>"
            debug_html += "<table class='table table-bordered table-sm mb-0' style='font-size: 0.7em; text-align: center; font-family: monospace;'>"
            debug_html += "<thead class='table-dark'><tr><th>Status</th>"
            num_cols = GeneticUtils._display_cols(chrom_len)
            for g in range(num_cols): debug_html += f"<th>G{g+1}</th>"
            debug_html += "</tr></thead><tbody><tr><td class='fw-bold'>Induk 1</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(parent1, swap_indices=set(swap_indices)))
            debug_html += "</tr><tr><td class='fw-bold'>Induk 2</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(parent2, swap_indices=set(swap_indices)))
            debug_html += "</tr><tr><td colspan='" + str(num_cols + 1) + "' class='bg-secondary text-white small py-0'>⬇️ HASIL PERTUKARAN GEN ⬇️</td></tr>"
            debug_html += "<tr><td class='fw-bold text-success'>Child 1</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(child1, swap_indices=set(swap_indices)))
            debug_html += "</tr><tr><td class='fw-bold text-success'>Child 2</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(child2, swap_indices=set(swap_indices)))
            debug_html += "</tr></tbody></table></div>"

        if debug: return child1, child2, debug_html, cross_data
        return child1, child2
    
    @staticmethod
    def hybrid_mutation(chromosome, mutation_rate, base_seed, chrom_len, debug=False):
        if CHROMOSOME_MODE == 'hex':
            mutated = list(chromosome)
            seed_sum = sum(ord(c) for c in chromosome)
        else:
            mutated = chromosome.copy()
            seed_sum = sum(chromosome)
        pengacak = PRNG(base_seed + seed_sum)
        
        start_pos, end_pos = pengacak.randint(0, chrom_len - 1), pengacak.randint(0, chrom_len - 1)
        if start_pos > end_pos: start_pos, end_pos = end_pos, start_pos
        mutated[start_pos:end_pos + 1] = mutated[start_pos:end_pos + 1][::-1]
        inversion_indices = list(range(start_pos, end_pos + 1))
        
        mutation_indices = []
        mut_count = max(1, round(chrom_len * mutation_rate / 100))
        for _ in range(mut_count):
            idx = pengacak.randint(0, chrom_len - 1)
            if CHROMOSOME_MODE == 'hex':
                mutated[idx] = format(pengacak.randint(0, 15), '01x')
            else:
                mutated[idx] = pengacak.randint(0, 1)
            mutation_indices.append(idx)

        if CHROMOSOME_MODE == 'hex':
            mutated = ''.join(mutated)

        mut_data = {
            'before': GeneticUtils.chromosome_to_hex_key(chromosome) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in chromosome),
            'after': GeneticUtils.chromosome_to_hex_key(mutated) if CHROMOSOME_MODE == 'hex' else ''.join(str(g) for g in mutated),
            'inversion_positions': inversion_indices,
            'mutation_positions': mutation_indices
        }

        debug_html = ""
        if debug:
            debug_html += "<div class='table-responsive mb-2'>"
            debug_html += "<table class='table table-bordered table-sm mb-0' style='font-size: 0.7em; text-align: center; font-family: monospace;'>"
            debug_html += "<thead class='table-dark'><tr><th>Status</th>"
            num_cols = GeneticUtils._display_cols(chrom_len)
            for g in range(num_cols): debug_html += f"<th>G{g+1}</th>"
            debug_html += "</tr></thead><tbody><tr><td class='text-muted'>Sebelum</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(chromosome))
            debug_html += "</tr><tr><td class='fw-bold text-danger'>Sesudah</td>"
            debug_html += "".join(GeneticUtils._render_row_cells(
                mutated,
                mutation_indices=set(mutation_indices),
                inversion_indices=set(inversion_indices)
            ))
            debug_html += "</tr></tbody></table></div>"
            debug_html += "<div class='small text-muted mb-3'>Legenda: <span class='badge bg-primary bg-opacity-25 text-primary border'>Biru = Inversion</span> <span class='badge bg-danger bg-opacity-25 text-danger border'>Merah = Random Resetting</span></div>"

        if debug: return mutated, debug_html, mut_data
        return mutated

    @staticmethod
    def run_genetic_algorithm_murni(target_key, filename, params):
        return GeneticUtils._run_optimization_logic(target_key, filename, params, mode='ga')

    @staticmethod
    def _run_optimization_logic(target_key, filename, params, mode):
        logs = []
        chrom_len = CHROM_LEN

        # F1 fix: sanitasi filename + validasi path
        safe_fn = secure_filename(filename)
        upload_dir = Path(app.config['UPLOAD_FOLDER']).resolve()
        resolved = (upload_dir / safe_fn).resolve()
        if not resolved.is_relative_to(upload_dir) or not resolved.is_file():
            raise FileNotFoundError(f'File tidak ditemukan: {safe_fn}')
        # hilangkan str() agar fungsi downstream (.lower(), .endswith) tetap jalan
        file_path = str(resolved)
        train_plain, is_image = GeneticUtils._load_training_plain(file_path)

        if 'fixed_seed' in params and params['fixed_seed']:
            base_seed = int(params['fixed_seed'])
        else:
            base_seed = GeneticUtils._derive_seed(file_path, is_image, train_plain)
            
        prng = PRNG(base_seed)
        if CHROMOSOME_MODE == 'hex':
            population = [''.join(format(prng.randint(0, 15), '01x') for _ in range(chrom_len)) for _ in range(POPULATION_SIZE)]
        else:
            population = [[prng.randint(0, 1) for _ in range(chrom_len)] for _ in range(POPULATION_SIZE)]
        best_hist, global_best = [], []
        max_fit = 0 
        fitness_distribution = []
        avg_history = []
        ga_steps = {
            'populasi_awal': [],
            'selection': [],
            'crossover': [],
            'mutation': [],
            'hasil_populasi_baru': [],
            'evolusi': [],
            'aes_process': {},
            'fitness_per_stage': []
        }
        max_gen_val = int(params['max_gen'])
        capture_gens = {0}
        if max_gen_val > 1:
            capture_gens.add(max_gen_val // 2)
            capture_gens.add(max_gen_val - 1)

        safe_target = target_key.replace('<', '&lt;').replace('>', '&gt;')
        logs.append(f"<div class='alert alert-info py-1 mb-2 small'><strong>[INIT]</strong> Mode: {mode.upper()} | Target: '{safe_target}' | <strong>Seed: {base_seed}</strong></div>")
        
        first_gen_log = ""
        total_gen_duration = 0
        gen_count_real = 0

        # Chunking: lanjutkan dari gen terakhir yang tersimpan (state di tabel
        # ga_state), atau 0 untuk run baru. Setiap request hanya mengerjakan
        # GA_CHUNK_SIZE generasi agar tak memotong timeout Render (75 dtk).
        start_gen = 0
        resumed_state = None
        state_key = params.get('state_key')
        # default state — diisi ulang dari resumed_state di bawah bila ada
        carried_scores = None
        stagnant = 0
        early_stopped_at = None
        if state_key:
            resumed_state = load_ga_state(state_key)
            if resumed_state and 'gen' in resumed_state:
                start_gen = resumed_state['gen']
                population = resumed_state['population']
                max_fit = resumed_state.get('max_fit', 0)
                global_best = resumed_state.get('global_best')
                logs = resumed_state.get('logs', [])
                avg_history = resumed_state.get('avg_history', [])
                best_hist = resumed_state.get('best_hist', [])
                fitness_distribution = resumed_state.get('fitness_distribution', [])
                ga_steps.update(resumed_state.get('ga_steps', {}))
                base_seed = resumed_state.get('base_seed', base_seed)
                carried_scores = resumed_state.get('carried_scores')
                stagnant = resumed_state.get('stagnant', 0)
                early_stopped_at = resumed_state.get('early_stopped_at')

        # Early stopping opsional: hentikan bila max_fitness tak naik `patience`
        # generasi berturut. 0 = mati (perilaku lama: semua max_gen dijalankan).
        try: early_patience = int(params.get('early_stop_patience') or 0)
        except (TypeError, ValueError): early_patience = 0

        # early_stopped_at (state lama) mengunci batas generasi: run sudah berhenti
        # dini, jadi chunk berikutnya cukup melangkah sampai gen itu lalu tuntas.
        # OPTIMASI (Fix #9) + bug-fix chunking: batas `GA_CHUNK_SIZE` HANYA untuk
        # run chunked (state_key ada). Run non-chunked (path batch, 1 request utuh)
        # dulu terpotong di 15 gen walau max_gen=200 — sekarang jalan sampai
        # max_gen (atau early_stopped_at bila sudah dini-stop di chunk sebelumnya).
        target_gen = early_stopped_at or int(params['max_gen'])
        if state_key:
            end_gen = min(start_gen + GA_CHUNK_SIZE, target_gen)
        else:
            end_gen = target_gen
        done = early_stopped_at is not None or end_gen >= int(params['max_gen'])

        # Pool fitness multi-proses (Fix #10). Evaluasi 50 individu per generasi
        # diparalelkan lewat pool `fork` — worker mewarisi train_plain & is_image
        # lewat global yang di-set SEBELUM fork, jadi tiap run memakai datanya
        # sendiri. `pool.map` menjaga urutan input → jalur GA, kromosom & kunci
        # final IDENTIK dengan versi serial (sudah diverifikasi: hasil == serial).
        # GA_FITNESS_WORKERS: kosong/0 = auto (min CPU & populasi), 1 = serial,
        # N = paksa N worker. Gagal fork → pool None → fallback serial.
        global _GA_WORKER_PLAIN, _GA_WORKER_IS_IMAGE
        _GA_WORKER_PLAIN = train_plain
        _GA_WORKER_IS_IMAGE = bool(is_image)
        fitness_pool = None
        n_workers = 1
        try:
            _ws = os.environ.get('GA_FITNESS_WORKERS', '').strip()
            ncpu = os.cpu_count() or 1
            if _ws == '' :
                n_workers = max(1, min(ncpu, POPULATION_SIZE))
            else:
                n_workers = max(1, int(_ws))
            if n_workers > 1:
                fitness_pool = multiprocessing.get_context('fork').Pool(n_workers)
                logs.append(
                    f"<div class='alert alert-info py-1 small'>⚙️ Evaluasi fitness "
                    f"paralel: {n_workers} proses (GA_FITNESS_WORKERS={_ws or 'auto'})</div>"
                )
        except Exception:
            fitness_pool = None

        for gen in range(start_gen, end_gen):
            gen_start_time = time.perf_counter()

            if carried_scores is not None and len(carried_scores) == len(population):
                fitness_scores = carried_scores
            else:
                fitness_scores = _ga_fitness_batch(fitness_pool, population)
            current_max = max(fitness_scores)
            current_avg = sum(fitness_scores) / len(fitness_scores)
            
            if gen in capture_gens:
                fitness_distribution.append({
                    'generation': gen,
                    'scores': fitness_scores.copy(),
                    'max_fit': current_max,
                    'avg_fit': current_avg
                })
            avg_history.append(current_avg)
            
            best_idx = fitness_scores.index(current_max)
            current_best_chrom = population[best_idx]
            current_best_text = GeneticUtils.chromosome_to_hex_key(current_best_chrom)
            
            is_new_record = False
            if current_max > max_fit:
                max_fit = current_max
                global_best = current_best_chrom
                is_new_record = True
            
            if gen == 0: global_best = current_best_chrom
            best_hist.append(max_fit)

            if gen == 0:
                logs.append(GeneticUtils.format_binary_matrix_html(population, "Populasi Awal (Biner)"))
                logs.append(GeneticUtils.format_matrix_html(population, "Populasi Awal"))
            if gen == 0:
                ga_steps['populasi_awal'] = [
                    {'kromosom': GeneticUtils.chromosome_to_hex_key(population[i]),
                     'kromosom_biner': GeneticUtils._hex_to_bin(population[i]),
                     'fitness': fitness_scores[i]}
                    for i in range(len(population))
                ]

            safe_text = current_best_text.replace('<', '&lt;').replace('>', '&gt;')
            row_style = "border-left: 3px solid #0d6efd; background-color: #f0f8ff;" if is_new_record else "background-color: #fcfcfc;"
            icon = "🏆" if is_new_record else "♻️"
            fit_class = "text-primary fw-bold" if is_new_record else "text-muted"

            log_row = (
                f"<div class='d-flex justify-content-between small border-bottom py-1' style='{row_style}'>"
                f"<span style='width:60px;'>Gen {gen+1}</span>"
                f"<span class='{fit_class}' style='width:80px;' title='Fitness Generasi Ini'>{icon} {current_max:.0f}</span>"
                f"<span class='text-muted' style='width:90px;' title='Rata-rata'>Avg: {current_avg:.0f}</span>"
                f"<span class='font-monospace text-dark text-end' style='width:150px; overflow:hidden; text-overflow:ellipsis;'>{safe_text}</span>"
                f"</div>"
            )
            
            if gen == 0: first_gen_log = log_row
            else: logs.append(log_row)

            new_pop = [] 
            debug_sel, debug_cross, debug_mut = [], [], []
            selection_sim_html, crossover_sim_html, mutation_sim_html = "", "", ""

            while len(new_pop) < POPULATION_SIZE:
                loop_seed = base_seed + gen + len(new_pop)
                
                if gen == 0 and len(new_pop) == 0:
                    p, sel_html, sel_data = GeneticUtils.tournament_selection(population, fitness_scores, loop_seed, debug=True)
                    selection_sim_html = sel_html
                    ga_steps['selection'] = sel_data
                else: p = GeneticUtils.tournament_selection(population, fitness_scores, loop_seed, debug=False)

                if gen == 0 and len(new_pop) == 0:
                    c1, c2, cross_html, cross_data = GeneticUtils.uniform_crossover(p[0], p[1], int(params['cross_rate']), loop_seed, chrom_len, debug=True)
                    crossover_sim_html = cross_html
                    ga_steps['crossover'].append(cross_data)
                else: c1, c2 = GeneticUtils.uniform_crossover(p[0], p[1], int(params['cross_rate']), loop_seed, chrom_len, debug=False)

                if gen == 0 and len(new_pop) == 0:
                    m1, mut_log1, mut_data1 = GeneticUtils.hybrid_mutation(c1, int(params['mut_rate']), loop_seed, chrom_len, debug=True)
                    m2, mut_log2, mut_data2 = GeneticUtils.hybrid_mutation(c2, int(params['mut_rate']), loop_seed, chrom_len, debug=True)
                    mutation_sim_html = f"<div class='fw-bold text-primary mb-1'>Simulasi Mutasi Child 1</div>{mut_log1}<div class='fw-bold text-primary mb-1'>Simulasi Mutasi Child 2</div>{mut_log2}"
                    ga_steps['mutation'].extend([mut_data1, mut_data2])
                else:
                    m1 = GeneticUtils.hybrid_mutation(c1, int(params['mut_rate']), loop_seed, chrom_len)
                    m2 = GeneticUtils.hybrid_mutation(c2, int(params['mut_rate']), loop_seed, chrom_len)

                if gen == 0:
                    debug_sel.extend(p); debug_cross.extend([c1, c2]); debug_mut.extend([m1, m2])

                new_pop.extend([m1, m2])
            
            if gen == 0:
                logs.append("<div class='mt-4 mb-2'><strong>>> Tahap 1: Selection</strong></div>")
                if selection_sim_html: logs.append(f"<div class='card card-body bg-light border p-2 mb-3'>{selection_sim_html}</div>")

                logs.append("<div class='mt-4 mb-2'><strong>>> Tahap 2: Crossover</strong></div>")
                if crossover_sim_html: logs.append(f"<div class='card card-body bg-light border p-2 mb-3'>{crossover_sim_html}</div>")
                
                logs.append("<div class='mt-4 mb-2'><strong>>> Tahap 3: Mutation</strong></div>")
                if mutation_sim_html: logs.append(f"<div class='card card-body bg-light border p-2 mb-3'>{mutation_sim_html}</div>")
                
                logs.append(GeneticUtils.format_matrix_html(debug_mut[:POPULATION_SIZE], "Hasil Populasi Baru (Setelah Mutasi)"))
                logs.append(GeneticUtils.format_binary_matrix_html(debug_mut[:POPULATION_SIZE], "Hasil Populasi Baru (Setelah Mutasi) - Biner"))

                # F3 fix: hitung fitness ACTUAL untuk tiap kromosom hasil mutasi
                # (bukan fitness_scores dari generasi parent)
                new_pop_scores = _ga_fitness_batch(fitness_pool, new_pop[:POPULATION_SIZE])
                ga_steps['hasil_populasi_baru'] = [
                    {'kromosom': GeneticUtils.chromosome_to_hex_key(new_pop[i]),
                     'kromosom_biner': GeneticUtils._hex_to_bin(new_pop[i]),
                     'fitness': new_pop_scores[i]}
                    for i in range(len(new_pop))
                ]

                def _fitness_stats(scores, best_key=None):
                    if not scores: return {'max': 0, 'avg': 0, 'min': 0, 'best_key': best_key or '', 'count': 0}
                    return {'max': round(max(scores), 2), 'avg': round(sum(scores)/len(scores), 2),
                            'min': round(min(scores), 2), 'best_key': best_key or '', 'count': len(scores)}

                # 'awal' = fitness populasi awal (parent)
                ga_steps['fitness_per_stage'].append({
                    'stage': 'awal',
                    'label': 'Populasi Awal',
                    **_fitness_stats(fitness_scores, GeneticUtils.chromosome_to_hex_key(current_best_chrom))
                })
                # 'setelah_selection' = fitness parent terpilih (nilai sama dengan awal,
                # karena seleksi hanya memilih individu — tidak mengubah fitness)
                ga_steps['fitness_per_stage'].append({
                    'stage': 'setelah_selection',
                    'label': 'Setelah Seleksi',
                    **_fitness_stats(fitness_scores, GeneticUtils.chromosome_to_hex_key(current_best_chrom))
                })
                # 'setelah_crossover_dan_mutasi' = offspring hasil crossover+mutasi
                ga_steps['fitness_per_stage'].append({
                    'stage': 'setelah_crossover_dan_mutasi',
                    'label': 'Setelah Crossover & Mutasi',
                    **_fitness_stats(new_pop_scores)
                })
                
                logs.append("<div class='mt-3 mb-2 fw-bold text-primary border-bottom'>=== MULAI EVOLUSI ===</div>")
                logs.append(
                    "<div class='d-flex justify-content-between small border-bottom py-1 mb-1 fw-bold bg-dark text-white'>"
                    "<span style='width:60px;'>Gen</span><span style='width:80px;'>Max Fit</span><span style='width:90px;'>Avg Fit</span><span class='text-end' style='width:150px;'>Kunci Terbaik</span>"
                    "</div>"
                )
                logs.append(first_gen_log)

            population = new_pop[:POPULATION_SIZE]

            # ELITISME (Setelah Mutasi): ganti offspring terburuk dengan kromosom terbaik.
            # OPTIMASI (Fix #9): offspring dievaluasi SATU kali — di sini — dan skornya
            # dibawa ke generasi berikutnya sebagai `carried_scores` (dipakai ulang sebagai
            # fitness_scores di atas loop), jadi evaluasi per generasi terpotong dua.
            # Di gen 0 skor sudah tersedia (`new_pop_scores`, dihitung untuk display).
            if population:
                if gen == 0:
                    post_elite_scores = list(new_pop_scores)
                else:
                    post_elite_scores = _ga_fitness_batch(fitness_pool, population)
                worst_idx = post_elite_scores.index(min(post_elite_scores))
                population[worst_idx] = global_best
                # fitness global_best = max_fit (max_fit selalu ter-update bersamaan
                # saat global_best diganti, di blok is_new_record di atas)
                post_elite_scores[worst_idx] = max_fit
                carried_scores = post_elite_scores
                if gen == 0:
                    ga_steps['fitness_per_stage'].append({
                        'stage': 'setelah_elitisme',
                        'label': 'Setelah Elitisme',
                        **_fitness_stats(post_elite_scores, current_best_text)
                    })

            ga_steps['evolusi'].append({
                'gen': gen + 1,
                'max_fitness': current_max,
                'avg_fitness': round(current_avg, 2),
                'best_kromosom': current_best_text,
                'populasi_akhir': [
                    GeneticUtils.chromosome_to_hex_key(population[i])
                    for i in range(len(population))
                ]
            })
            gen_end_time = time.perf_counter()
            total_gen_duration += (gen_end_time - gen_start_time)
            gen_count_real += 1

            # EARLY STOP (Fix #9): hentikan bila max fitness tak naik `early_patience`
            # generasi berturut. 0 = mati (perilaku lama: semua max_gen dijalankan).
            # Jalur chunked maupun non-chunked sama: saat nyala, break langsung +
            # done=True → chunk save dilewati, jalur final dijalankan (run dianggap
            # tuntas — selama stagnasi generasi tersisa tak akan mengubah hasil).
            # early_stopped_at (bukan `done`) = penanda bahwa run ini sudah dini-stop
            # agar chunk berikutnya tidak mengulangi check-nya.
            def _persist_chunk_state():
                # Simpan state agar chunk berikutnya bisa melanjutkannya
                # (Render timeout 75 dtk dipotong jadi beberapa chunk)
                if not state_key:
                    return
                save_ga_state(state_key, {
                    'gen': gen + 1,
                    'population': population,
                    'max_fit': max_fit,
                    'global_best': global_best,
                    'logs': logs,
                    'avg_history': avg_history,
                    'best_hist': best_hist,
                    'fitness_distribution': fitness_distribution,
                    'ga_steps': ga_steps,
                    'base_seed': base_seed,
                    'carried_scores': carried_scores,
                    'stagnant': stagnant,
                    'early_stopped_at': early_stopped_at
                }, status='running')

            # Perhatian: jangan kondisikan pada `not done` — di run non-chunked
            # `done` sudah True sejak awal (end_gen == max_gen), jadi check-nya
            # tak akan pernah jalan. `done` hanya menentukan apakah state perlu
            # di-persist antar-chunk, bukan apakah early-stop berlaku.
            if early_patience > 0 and early_stopped_at is None:
                stagnant = 0 if is_new_record else stagnant + 1
                if stagnant >= early_patience:
                    early_stopped_at = gen + 1
                    done = True
                    logs.append(
                        f"<div class='alert alert-warning py-1 small mt-1'>⏹️ <strong>Early stop di gen {early_stopped_at}</strong>: "
                        f"fitness terbaik tak naik selama {early_patience} generasi berturut</div>"
                    )
                    # persist LULUS break: chunk/retry berikutnya membaca
                    # early_stopped_at dari state → langsung jalur final, tanpa
                    # mengulangi evolusi yang sudah dihentikan
                    _persist_chunk_state()
                    break

            if not done:
                _persist_chunk_state()

        # Tutup pool fitness: tiap request membuat pool sendiri (worker fork dari
        # proses gunicorn), jadi di-close di sini — run chunked berikutnya bikin
        # pool barunya lagi. `terminate` lebih aman dari `close`+`join` bila ada
        # worker yang nyangkut.
        if fitness_pool is not None:
            try:
                fitness_pool.terminate()
                fitness_pool.join()
            except Exception:
                pass

        # Jika chunk belum tuntas, kembalikan state parsial tanpa enkripsi akhir
        if state_key and not done:
            return {
                'state_key': state_key,
                'done': False,
                'next_gen': end_gen,
                'max_gen': int(params['max_gen']),
                'logs': logs,
                'ga_steps': ga_steps,
                'partial': True
            }

        avg_gen_time = total_gen_duration / gen_count_real if gen_count_real > 0 else 0
        logs.append(f"<div class='alert alert-secondary py-1 small mt-2'>⏱️ Rata-rata waktu per generasi: <strong>{avg_gen_time:.6f} detik</strong></div>")

        final_key = GeneticUtils.chromosome_to_hex_key(global_best)
        best_fitness = max_fit

        # Tambah stage 'akhir' — fitness generasi terakhir
        if ga_steps['evolusi']:
            last_gen_data = ga_steps['evolusi'][-1]
            ga_steps['fitness_per_stage'].append({
                'stage': 'akhir',
                'label': 'Populasi Akhir (Gen. Terakhir)',
                'max': last_gen_data['max_fitness'],
                'avg': last_gen_data['avg_fitness'],
                'min': 0,  # tidak dihitung di sini agar hemat waktu
                'best_key': last_gen_data['best_kromosom'],
                'count': POPULATION_SIZE
            })

        enc_result = GeneticUtils.process_file_binary(str(file_path), final_key)
        
        key_bytes = _prepare_key(final_key)
        aes_ver, aes_rounds, rk_data, aes_steps = AESUtils.simulate_aes_block_data(list(train_plain[:16]), key_bytes)
        ga_steps['aes_process'] = {
            'key_hex': final_key,
            'round_keys': rk_data,
            'steps': aes_steps,
            'aes_version': aes_ver,
            'rounds': aes_rounds
        }
        
        simulation_html = enc_result.get('simulation_html', '')
        if simulation_html:
            logs.append(simulation_html)

        safe_key = final_key.replace('<', '&lt;').replace('>', '&gt;')
        safe_key_attr = final_key.replace('"', '&quot;')
        unique_id = f"finalKey_{int(time.time())}_{random.randint(100, 999)}"
        
        logs.append(f"""
        <div class='alert alert-light border mt-3'>
            <h6 class='alert-heading fw-bold'><i class='fas fa-flag-checkered'></i> HASIL AKHIR</h6>
            <hr>
            <div class='row align-items-center mb-2'>
                <div class='col-4'>Kunci Final:</div>
                <div class='col-8'>
                    <div class="input-group input-group-sm">
                        <input type="text" id="{unique_id}" class="form-control font-monospace fw-bold" 
                               value="{safe_key_attr}" readonly 
                               style="background-color: #fff; border: 1px solid #ced4da; color: #0d6efd;">
                        <button class="btn btn-outline-primary" type="button" 
                                onclick="copyFromInput('{unique_id}')" title="Salin Kunci">
                            <i class="fas fa-copy"></i>
                        </button>
                    </div>
                </div>
            </div>
            <div class='row'>
                <div class='col-4'>Fitness Max:</div>
                <div class='col-8'>{best_fitness:.2f}</div>
            </div>
        </div>
        """)
        
        return {
            'logs': logs, 'final_key': final_key, 'best_fitness': best_fitness,
            'fitness_history': best_hist, 'avg_history': avg_history,
            'fitness_distribution': fitness_distribution,
            'fitness_percent': best_fitness / 1000,
            'match_percent': best_fitness / 1000,
            'enc_filename': enc_result.get('enc_filename'), 'metrics': enc_result.get('metrics'),
            'preview': enc_result.get('preview'),
            'source_filename': filename,
            'simulation_html': simulation_html,
            'ga_steps': ga_steps,
            'done': True,
            # early stop → generasi terakhir yg benar-benar dijalankan, bukan max_gen
            'next_gen': early_stopped_at if early_stopped_at is not None else int(params['max_gen']),
            'max_gen': int(params['max_gen'])
        }

# ==========================================
# 4. RUTE UTAMA & EXCEL
# ==========================================
@app.route('/')
def index(): return render_template('index.html')

@app.route('/upload', methods=['POST'])
def upload_file():
    if 'file' not in request.files: return jsonify({'error': 'No file'})
    file = request.files['file']
    if file.filename == '': return jsonify({'error': 'No file'})
    filename = secure_filename(file.filename)
    # nama unik per unggahan: file bernama sama di batch tak saling menimpa;
    # metadata hasil upload tetap dipakai untuk run_optimization, jadi aman
    unique_name = f"{int(time.time() * 1000)}_{random.randint(1000, 9999)}_{filename}"
    path = os.path.join(app.config['UPLOAD_FOLDER'], unique_name)
    file.save(path)
    return jsonify(GeneticUtils.generate_key_from_metadata(path, int(request.form.get('key_length', 32))))

@app.errorhandler(500)
def handle_500(e):
    return jsonify({'error': str(e)}), 500

@app.errorhandler(502)
def handle_502(e):
    return jsonify({'error': 'Bad Gateway: ' + str(e)}), 502

@app.errorhandler(503)
def handle_503(e):
    return jsonify({'error': 'Service Unavailable: ' + str(e)}), 503

@app.errorhandler(504)
def handle_504(e):
    return jsonify({'error': 'Gateway Timeout: ' + str(e)}), 504

@app.errorhandler(Exception)
def handle_exception(e):
    from werkzeug.exceptions import HTTPException
    if isinstance(e, HTTPException):
        return jsonify({'error': e.name + ': ' + e.description}), e.code
    import traceback
    traceback.print_exc()
    return jsonify({'error': str(e)}), 500

@app.route('/run_optimization', methods=['POST'])
def run_optimization():
    data = request.get_json(silent=True) or {}
    mode = data.get('mode', 'ga')

    if mode == 'aes_only':
        target_key = data.get('target_key') or ''
        filename = secure_filename(data.get('filename', ''))
        use_chunk = False
        # F1 fix: validasi hasil join tetap berada di dalam UPLOAD_FOLDER
        upload_dir = Path(app.config['UPLOAD_FOLDER']).resolve()
        resolved = (upload_dir / filename).resolve()
        if not resolved.is_relative_to(upload_dir) or not resolved.is_file():
            return jsonify({'error': f'File tidak ditemukan: {filename}'}), 404

        # resize opsional: default True, dapat dimatikan dari frontend
        resize_flag = str(data.get('resize', 'true')).lower() not in ('false', '0', 'no')

        # PDF: ekstrak teks (dengan OCR fallback) sebelum enkripsi
        pdf_text = ''
        if filename.lower().endswith('.pdf'):
            pdf_text = _extract_pdf_text(str(resolved))

        enc_result = AESUtils.encrypt_file_aes(str(resolved), target_key, resize=resize_flag)
        simulation_html = enc_result.get('simulation_html', '')

        logs = [
            f"<div class='alert alert-info py-1 mb-2 small'><strong>[INIT]</strong> Mode: TANPA OPTIMASI (AES SAJA) | Kunci: '{target_key}'</div>",
            "<div class='alert alert-success mt-2'><strong>🎯 ENKRIPSI SELESAI!</strong></div>"
        ]

        if pdf_text:
            preview_text = pdf_text[:500]
            logs.append(f"""
            <div class='alert alert-secondary mt-2'>
                <h6 class='alert-heading fw-bold'><i class='fas fa-file-pdf'></i> ISI PDF (OCR/Teks)</h6>
                <pre style="white-space: pre-wrap; max-height: 200px; overflow-y: auto; margin: 0;">{preview_text}</pre>
                <small class="text-muted">{len(pdf_text)} karakter</small>
            </div>
            """)

        if simulation_html:
            logs.append(simulation_html)
            
        safe_key = target_key.replace('<', '&lt;').replace('>', '&gt;')
        safe_key_attr = target_key.replace('"', '&quot;')
        unique_id = f"finalKey_{int(time.time())}_{random.randint(100, 999)}"
        
        logs.append(f"""
        <div class='alert alert-light border mt-3'>
            <h6 class='alert-heading fw-bold'><i class='fas fa-flag-checkered'></i> HASIL AKHIR</h6>
            <hr>
            <div class='row align-items-center mb-2'>
                <div class='col-4'>Kunci Final:</div>
                <div class='col-8'>
                    <div class="input-group input-group-sm">
                        <input type="text" id="{unique_id}" class="form-control font-monospace fw-bold" 
                               value="{safe_key_attr}" readonly 
                               style="background-color: #fff; border: 1px solid #ced4da; color: #0d6efd;">
                        <button class="btn btn-outline-primary" type="button" 
                                onclick="copyFromInput('{unique_id}')" title="Salin Kunci">
                            <i class="fas fa-copy"></i>
                        </button>
                    </div>
                </div>
            </div>
            <div class='row'>
                <div class='col-4'>Akurasi Kunci:</div>
                <div class='col-8'>100.00% (Metadata Original)</div>
            </div>
        </div>
        """)
        
        result = {
            'logs': logs, 'final_key': target_key, 'best_fitness': 0, 'fitness_history': [], 'match_percent': 100.0,
            'enc_filename': enc_result.get('enc_filename'), 'metrics': enc_result.get('metrics'),
            'preview': enc_result.get('preview'),
            'source_filename': filename,
            'simulation_html': simulation_html,
            'pdf_text': pdf_text
        }
        method_name = "AES"
    else:
        # F2 fix (review putaran 2): lindungi pemanggilan GA agar error menjadi JSON, bukan 500
        target_key = data.get('target_key') or ''
        use_chunk = bool(data.get('chunk'))
        if use_chunk and not data.get('state_key'):
            # Run baru dalam mode chunked: buat state_key, jalankan chunk pertama
            data['state_key'] = f"ga_{int(time.time()*1000)}_{random.randint(100,999)}"
        try:
            result = GeneticUtils.run_genetic_algorithm_murni(target_key, data.get('filename') or '', data)
        except (FileNotFoundError, IsADirectoryError):
            return jsonify({'error': 'File tidak ditemukan atau tidak valid: ' + str(data.get('filename'))}), 404
        method_name = "GA+AES"
        # Chunk belum tuntas → kembalikan progress parsial, jangan simpan ke history
        if use_chunk and result.get('partial'):
            return jsonify(result)

    # Penanganan Nilai Metrik agar aman masuk database
    metrics = result.get('metrics', {})
    fitness_val = result.get('best_fitness', 0.0)
    
    try: avalanche_val = float(metrics.get('avalanche', '0.0').replace('%', ''))
    except: avalanche_val = 0.0

    try: npcr_val = float(metrics.get('npcr', 0.0))
    except: npcr_val = 0.0
    
    try: uaci_val = float(metrics.get('uaci', 0.0))
    except: uaci_val = 0.0

    try: time_dec_val = float(metrics.get('time_decryption_sec', 0.0))
    except: time_dec_val = 0.0

    corr_plain_val = None
    corr_cipher_val = None
    corr_plain_cipher_val = None
    corr_type_val = None
    corr_n_val = None
    corr_byte_aad_val = None
    corr_byte_dstd_val = None
    corr_data = metrics.get('correlation')
    if corr_data:
        corr_type_val = corr_data.get('type')
        if corr_type_val in ('pixel_adjacent', 'byte_adjacent'):
            corr_plain_val = corr_data.get('plain')
            corr_cipher_val = corr_data.get('cipher')
            corr_n_val = corr_data.get('n_plain')
        elif corr_type_val == 'byte_plain_cipher':
            corr_plain_cipher_val = corr_data.get('plain_cipher')
            corr_byte_aad_val = corr_data.get('aad')
            corr_byte_dstd_val = corr_data.get('diff_std')
            corr_n_val = corr_data.get('n')

    history_id = save_to_history({
        'filename': data.get('filename'), 'method': method_name,
        'final_key': result.get('final_key') or target_key,
        'key_length': len(_prepare_key(result.get('final_key') or target_key)) if result.get('final_key') else len(target_key),
        'fitness': fitness_val, 'time_taken': metrics.get('time_taken_sec'),
        'entropy': metrics.get('entropy'), 'p_value': metrics.get('key_stats', {}).get('p_value', 0),
        'avalanche': avalanche_val, 'npcr': npcr_val, 'uaci': uaci_val,
        'time_decryption': time_dec_val, 'corr_plain': corr_plain_val, 'corr_cipher': corr_cipher_val,
        'corr_type': corr_type_val, 'corr_n': corr_n_val, 'corr_plain_cipher': corr_plain_cipher_val,
        'corr_byte_aad': corr_byte_aad_val, 'corr_byte_diff_std': corr_byte_dstd_val,
        'enc_filename': result.get('enc_filename'),
        'pixel_histogram': metrics.get('pixel_histogram'),
        'fitness_distribution': result.get('fitness_distribution'),
        'fitness_history': result.get('fitness_history'),
        'avg_history': result.get('avg_history'),
        'logs': result.get('logs'),
        'simulation_html': result.get('simulation_html'),
        'key_stats': metrics.get('key_stats')
    })
    if history_id and result.get('ga_steps'):
        save_ga_steps(history_id, result['ga_steps'])
    # Jika run ini adalah chunk terakhir dari proses chunked, tandai state-nya 'done'
    if use_chunk and result.get('done') and data.get('state_key'):
        save_ga_state(data['state_key'], {}, status='done')
    return jsonify(result)

@app.route('/get_history', methods=['GET'])
def get_history():
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM history WHERE method NOT IN ('GA Murni [Internal]', 'ga+aes [Internal]') ORDER BY id DESC").fetchall()
        conn.close()
        
        history_data = []
        for row in rows:
            r_dict = dict(row)
            fit_val = r_dict.get('fitness')
            if fit_val is None or str(fit_val).strip().lower() in ['nan', 'none', '', '-']:
                r_dict['fitness'] = 0
            history_data.append(r_dict)
            
        return jsonify(history_data)
    except Exception as e: return jsonify({'error': str(e)})

def parse_json_field(val):
    if not val: return None
    try:
        parsed = json.loads(val)
        return parsed
    except Exception:
        return val

@app.route('/get_history_item/<int:item_id>', methods=['GET'])
def get_history_item(item_id):
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM history WHERE id = ?", (item_id,)).fetchone()
        conn.close()
        if row is None:
            return jsonify({'error': 'Data tidak ditemukan'}), 404

        r_dict = dict(row)
        for col in ['pixel_histogram', 'fitness_distribution', 'fitness_history', 'avg_history', 'logs', 'key_stats']:
            r_dict[col] = parse_json_field(r_dict.get(col))

        # Ambil ga_steps dari tabel terpisah
        conn2 = sqlite3.connect(DB_NAME)
        ga_row = conn2.execute("SELECT ga_steps FROM ga_steps WHERE history_id = ?", (item_id,)).fetchone()
        conn2.close()
        r_dict['ga_steps'] = parse_json_field(ga_row[0]) if ga_row else None

        fit_val = r_dict.get('fitness')
        if fit_val is None or str(fit_val).strip().lower() in ['nan', 'none', '', '-']:
            r_dict['fitness'] = 0

        return jsonify(r_dict)
    except Exception as e: return jsonify({'error': str(e)}), 500

@app.route('/delete_history_item/<int:item_id>', methods=['POST'])
def delete_history_item(item_id):
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.execute("DELETE FROM ga_steps WHERE history_id = ?", (item_id,))
        conn.execute("DELETE FROM history WHERE id = ?", (item_id,))
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e: return jsonify({'error': str(e)})

@app.route('/clear_history', methods=['POST'])
def clear_history():
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.execute("DELETE FROM ga_steps")
        conn.execute("DELETE FROM history")
        conn.commit()
        conn.close()
        return jsonify({'success': True})
    except Exception as e: return jsonify({'error': str(e)})

@app.route('/download_ga_excel/<int:item_id>')
def download_ga_excel(item_id):
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM history WHERE id = ?", (item_id,)).fetchone()
        gs_row = conn.execute("SELECT ga_steps FROM ga_steps WHERE history_id = ?", (item_id,)).fetchone()
        conn.close()
        if not gs_row:
            return jsonify({'error': 'Data langkah GA tidak ditemukan'}), 404
        ga_steps = json.loads(gs_row['ga_steps'])
        history = dict(row) if row else {}

        wb = openpyxl.Workbook()
        hdr_font = Font(bold=True, color="FFFFFF")
        hdr_fill = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
        hex_font = Font(name="Consolas", size=10)

        def write_headers(ws, headers):
            for col, h in enumerate(headers, 1):
                cell = ws.cell(row=1, column=col, value=h)
                cell.font = hdr_font
                cell.fill = hdr_fill
                cell.alignment = Alignment(horizontal='center')
            ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}1"
            ws.freeze_panes = "A2"

        def auto_width(ws):
            for col in ws.columns:
                max_len = max(len(str(c.value or '')) for c in col)
                ws.column_dimensions[col[0].column_letter].width = min(max_len + 2, 50)

        def hex_to_matrix(hex_str, cols=16):
            return [hex_str[i:i+2].upper() for i in range(0, len(hex_str), 2)]

        def state_to_matrix(state, cols=16):
            return [format(state[i], '02X') for i in range(len(state))]

        # Sheet 1: Populasi Awal
        ws = wb.active
        ws.title = "Populasi Awal"
        write_headers(ws, ["No", "Kromosom (Hex)"] + [f"G{i+1}" for i in range(16)] + ["Fitness"])
        for i, item in enumerate(ga_steps.get('populasi_awal', []), 1):
            chrom = item['kromosom'].replace(' ', '')
            hex_cols = hex_to_matrix(chrom)
            ws.cell(row=i+1, column=1, value=i).font = Font(bold=True)
            ws.cell(row=i+1, column=2, value=item['kromosom']).font = hex_font
            for g, val in enumerate(hex_cols):
                ws.cell(row=i+1, column=3+g, value=val).font = hex_font
            ws.cell(row=i+1, column=19, value=item['fitness'])
        auto_width(ws)

        # Sheet 1b: Populasi Awal (Biner)
        ws = wb.create_sheet("Populasi Awal (Biner)")
        write_headers(ws, ["No", "Kromosom (Biner - 128 bit)", "Fitness"])
        for i, item in enumerate(ga_steps.get('populasi_awal', []), 1):
            bin_str = item.get('kromosom_biner') or GeneticUtils._hex_to_bin(item['kromosom'].replace(' ', ''))
            ws.cell(row=i+1, column=1, value=i).font = Font(bold=True)
            ws.cell(row=i+1, column=2, value=bin_str).font = hex_font
            ws.cell(row=i+1, column=3, value=item.get('fitness'))
        auto_width(ws)

        # Sheet 2: Selection
        ws = wb.create_sheet("Selection")
        write_headers(ws, ["Induk Ke-", "Kandidat 1", "Krom 1", "Fit 1",
                           "Kandidat 2", "Krom 2", "Fit 2",
                           "Kandidat 3", "Krom 3", "Fit 3",
                           "Pemenang", "Krom Pemenang", "Fit Pemenang"])
        for i, sel in enumerate(ga_steps.get('selection', []), 1):
            kandidat = sel.get('kandidat', [])
            r = i + 1
            ws.cell(row=r, column=1, value=f"Induk {sel.get('parent_no', i)}").font = Font(bold=True)
            for k, kd in enumerate(kandidat):
                ws.cell(row=r, column=2+k*3, value=f"Kromosom {kd['idx']}")
                ws.cell(row=r, column=3+k*3, value=kd['krom']).font = hex_font
                ws.cell(row=r, column=4+k*3, value=kd['fitness'])
            ws.cell(row=r, column=11, value=f"Kromosom {sel.get('winner_idx')}").font = Font(bold=True, color="FF0000")
            ws.cell(row=r, column=12, value=sel.get('winner_krom', '')).font = Font(name="Consolas", size=10, bold=True, color="FF0000")
            ws.cell(row=r, column=13, value=sel.get('winner_fitness', 0)).font = Font(bold=True)
        auto_width(ws)

        # Sheet 3: Crossover
        ws = wb.create_sheet("Crossover")
        write_headers(ws, ["Status", "Parent 1 (Hex)", "Parent 2 (Hex)",
                           "Child 1 (Hex)", "Child 2 (Hex)", "Swap Positions (0-idx)"])
        for i, cx in enumerate(ga_steps.get('crossover', []), 1):
            r = i + 1
            ws.cell(row=r, column=1, value="Terjadi" if cx.get('occurred') else "Tidak").font = Font(bold=True)
            ws.cell(row=r, column=2, value=cx.get('parent1', '')).font = hex_font
            ws.cell(row=r, column=3, value=cx.get('parent2', '')).font = hex_font
            ws.cell(row=r, column=4, value=cx.get('child1', '')).font = hex_font
            ws.cell(row=r, column=5, value=cx.get('child2', '')).font = hex_font
            ws.cell(row=r, column=6, value=', '.join(str(p) for p in cx.get('swap_positions', [])))
        auto_width(ws)

        # Sheet 4: Mutation
        ws = wb.create_sheet("Mutation")
        write_headers(ws, ["No", "Sebelum Mutasi (Hex)", "Sesudah Mutasi (Hex)",
                           "Inversion Positions", "Mutation Positions"])
        for i, mu in enumerate(ga_steps.get('mutation', []), 1):
            r = i + 1
            ws.cell(row=r, column=1, value=i).font = Font(bold=True)
            ws.cell(row=r, column=2, value=mu.get('before', '')).font = hex_font
            ws.cell(row=r, column=3, value=mu.get('after', '')).font = hex_font
            ws.cell(row=r, column=4, value=', '.join(str(p) for p in mu.get('inversion_positions', [])))
            ws.cell(row=r, column=5, value=', '.join(str(p) for p in mu.get('mutation_positions', [])))
        auto_width(ws)

        # Sheet 5: Hasil Populasi Baru
        ws = wb.create_sheet("Hasil Populasi Baru")
        write_headers(ws, ["No", "Kromosom (Hex)"] + [f"G{i+1}" for i in range(16)] + ["Fitness"])
        for i, item in enumerate(ga_steps.get('hasil_populasi_baru', []), 1):
            chrom = item['kromosom'].replace(' ', '')
            hex_cols = hex_to_matrix(chrom)
            ws.cell(row=i+1, column=1, value=i).font = Font(bold=True)
            ws.cell(row=i+1, column=2, value=item['kromosom']).font = hex_font
            for g, val in enumerate(hex_cols):
                ws.cell(row=i+1, column=3+g, value=val).font = hex_font
            ws.cell(row=i+1, column=19, value=item.get('fitness', 0))
        auto_width(ws)

        # Sheet 5b: Hasil Populasi Baru (Biner)
        ws = wb.create_sheet("Hasil Populasi Baru (Biner)")
        write_headers(ws, ["No", "Kromosom (Biner - 128 bit)", "Fitness"])
        for i, item in enumerate(ga_steps.get('hasil_populasi_baru', []), 1):
            bin_str = item.get('kromosom_biner') or GeneticUtils._hex_to_bin(item['kromosom'].replace(' ', ''))
            ws.cell(row=i+1, column=1, value=i).font = Font(bold=True)
            ws.cell(row=i+1, column=2, value=bin_str).font = hex_font
            ws.cell(row=i+1, column=3, value=item.get('fitness', 0))
        auto_width(ws)

        # Sheet 6: Evolusi
        ws = wb.create_sheet("Evolusi")
        write_headers(ws, ["Generasi", "Max Fitness", "Avg Fitness", "Kromosom Terbaik", "Populasi Akhir"])
        for ev in ga_steps.get('evolusi', []):
            r = ev['gen'] + 1
            ws.cell(row=r, column=1, value=ev['gen']).font = Font(bold=True)
            ws.cell(row=r, column=2, value=ev['max_fitness'])
            ws.cell(row=r, column=3, value=ev['avg_fitness'])
            ws.cell(row=r, column=4, value=ev['best_kromosom']).font = hex_font
            ws.cell(row=r, column=5, value='\n'.join(ev.get('populasi_akhir', []))).font = hex_font
        auto_width(ws)

        # Sheet 7: Proses Enkripsi AES
        ws = wb.create_sheet("Proses Enkripsi AES")
        aes = ga_steps.get('aes_process', {})
        ws.cell(row=1, column=1, value="Kunci Final").font = Font(bold=True)
        ws.cell(row=1, column=2, value=aes.get('key_hex', '')).font = hex_font
        ws.cell(row=2, column=1, value="Versi AES").font = Font(bold=True)
        ws.cell(row=2, column=2, value=aes.get('aes_version', ''))
        ws.cell(row=3, column=1, value="Jumlah Round").font = Font(bold=True)
        ws.cell(row=3, column=2, value=aes.get('rounds', 0))

        ws.cell(row=5, column=1, value="Round Keys:").font = Font(bold=True)
        write_headers(ws, ["Round", "Key (Hex)"])
        for i, rk in enumerate(aes.get('round_keys', [])):
            ws.cell(row=i+6, column=1, value=rk['round']).font = Font(bold=True)
            ws.cell(row=i+6, column=2, value=rk['key_hex']).font = hex_font

        step_start = 6 + len(aes.get('round_keys', [])) + 1
        ws.cell(row=step_start, column=1, value="Langkah Enkripsi per Round:").font = Font(bold=True)
        write_headers(ws, ["Tahap"] + [f"B{i+1}" for i in range(16)])
        for i, step in enumerate(aes.get('steps', [])):
            r = step_start + 1 + i
            ws.cell(row=r, column=1, value=step['tahap']).font = Font(bold=True)
            state = step.get('state', [])
            for b, val in enumerate(state):
                hex_val = format(val, '02X') if isinstance(val, int) else str(val).upper()
                ws.cell(row=r, column=2+b, value=hex_val).font = hex_font
        auto_width(ws)

        # Sheet 8: Hasil Uji
        ws = wb.create_sheet("Hasil Uji")
        write_headers(ws, ["Metrik", "Nilai"])
        def _corr_rows(h):
            """Baris metrik korelasi sesuai jenis pengukuran (hindari duplikasi)."""
            ctype = h.get('corr_type')
            n = h.get('corr_n')
            n_txt = f" (n={n})" if n else ""
            if ctype == 'pixel_adjacent':
                return [
                    ("Korelasi Piksel Plaintext (horizontal)" + n_txt, h.get('corr_plain')),
                    ("Korelasi Piksel Ciphertext (horizontal)" + n_txt, h.get('corr_cipher')),
                ]
            if ctype == 'byte_adjacent':
                rows = [
                    ("Korelasi Hex File Asli (byte bertetangga)" + n_txt, h.get('corr_plain')),
                    ("Korelasi Hex Ciphertext (byte bertetangga)" + n_txt, h.get('corr_cipher')),
                ]
                if h.get('corr_byte_aad') is not None:
                    rows.append(("AAD Byte (Avg Absolute Diff)", h.get('corr_byte_aad')))
                if h.get('corr_byte_diff_std') is not None:
                    rows.append(("Std Deviasi Selisih Byte", h.get('corr_byte_diff_std')))
                return [r for r in rows if r[1] is not None]
            if ctype == 'byte_plain_cipher':
                rows = [
                    ("Korelasi Byte Plainteks-Cipherteks (Pearson r)" + n_txt, h.get('corr_plain_cipher')),
                    ("AAD Byte (Avg Absolute Diff)" + n_txt, h.get('corr_byte_aad')),
                    ("Std Deviasi Selisih Byte" + n_txt, h.get('corr_byte_diff_std')),
                ]
                return [r for r in rows if r[1] is not None]
            # Data lama: hanya tampilkan bila memang ada nilainya
            rows = []
            if h.get('corr_plain') is not None:
                rows.append(("Korelasi Plaintext (legacy)", h.get('corr_plain')))
            if h.get('corr_cipher') is not None:
                rows.append(("Korelasi Ciphertext (legacy)", h.get('corr_cipher')))
            return rows

        metrics_list = [
            ("Fitness", history.get('fitness', 0)),
            ("Entropy", history.get('entropy', 0)),
            ("P-Value", history.get('p_value', 0)),
            ("Avalanche (%)", history.get('avalanche', 0)),
        ] + _corr_rows(history) + [
            ("NPCR (%)", history.get('npcr', 0)),
            ("UACI (%)", history.get('uaci', 0)),
            ("Waktu Enkripsi (s)", history.get('time_taken', 0)),
            ("Waktu Dekripsi (s)", history.get('time_decryption', 0)),
        ]
        for i, (name, val) in enumerate(metrics_list, 2):
            ws.cell(row=i, column=1, value=name).font = Font(bold=True)
            ws.cell(row=i, column=2, value=val)
        auto_width(ws)

        tmp = io.BytesIO()
        wb.save(tmp)
        tmp.seek(0)
        return send_file(tmp, as_attachment=True,
                         download_name=f"GA_Steps_{item_id}.xlsx")
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'error': str(e)}), 500

def clean_illegal_chars(val):
    if isinstance(val, str): return re.sub(r'[\x00-\x1F\x7F]', '', val)
    return val

def _to_num(val):
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() else f

def _clean_cell(val):
    if val is None:
        return "-"
    if isinstance(val, str) and val.strip().lower() in ("nan", "none", ""):
        return "-"
    if isinstance(val, float) and math.isnan(val):
        return "-"
    return val

@app.route('/download_excel')
def download_excel():
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        data = [dict(r) for r in conn.execute("SELECT * FROM history").fetchall()]
        conn.close()

        if not data:
            return "Tidak ada data.", 404

        for d in data:
            for k, v in d.items():
                d[k] = clean_illegal_chars(v)

        cols_std = ['filename', 'method', 'key_length', 'fitness', 'avalanche', 'time_taken', 'time_decryption',
                    'entropy', 'p_value', 'npcr', 'uaci',
                    'corr_plain', 'corr_cipher', 'timestamp']
        rename_map = {
            'p_value': 'P-Value',
            'fitness': 'Fitness',
            'avalanche': 'Avalanche (%)',
            'time_taken': 'Waktu Enkripsi (s)',
            'time_decryption': 'Waktu Dekripsi (s)',
            'corr_plain': 'Korelasi Hex File Asli',
            'corr_cipher': 'Korelasi Hex Ciphertext',
            'npcr': 'NPCR (%)',
            'uaci': 'UACI (%)'
        }
        internal = {"GA Murni [Internal]", "ga+aes [Internal]"}

        def is_ga(m):
            return bool(re.search(r'ga\+aes|GA Murni', m or '', re.IGNORECASE))

        ga_rows = [d for d in data if is_ga(d.get('method')) and (d.get('method') or '').strip() not in internal]
        aes_rows = [d for d in data if (d.get('method') or '').strip().lower() in ('aes', 'aes saja')]

        def cell_for(d, c):
            # Kolom korelasi terpisah sesuai jenis pengukuran, TIDAK diduplikasi:
            #  - Citra: nilai di 'corr_plain' & 'corr_cipher' (korelasi piksel).
            #  - File:  nilai di 'corr_plain_cipher' (korelasi byte P–C);
            #            dua kolom piksel dibiarkan kosong ('–').
            # Menduplikasi nilai byte ke kedua kolom piksel membuat dua kolom
            # tampak identik padahal hanya ada satu pengukuran.
            return _clean_cell(d.get(c))

        def write_sheet(ws, rows):
            ws.append([rename_map.get(c, c) for c in cols_std])
            for d in sorted(rows, key=lambda x: _to_num(x.get('key_length')) or 0):
                ws.append([cell_for(d, c) for c in cols_std])

        wb = openpyxl.Workbook()
        wb.remove(wb.active)

        if ga_rows:
            write_sheet(wb.create_sheet('GA + AES'), ga_rows)
        if aes_rows:
            write_sheet(wb.create_sheet('AES'), aes_rows)
        if not ga_rows and not aes_rows:
            write_sheet(wb.create_sheet('Semua Data'), data)

        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        return send_file(output, download_name='riwayat_enkripsi.xlsx', as_attachment=True,
                         mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    except Exception as e:
        return f"Error Excel: {str(e)}", 500

@app.route('/decrypt_manual', methods=['POST'])
def decrypt_manual():
    file = request.files['file_enc']
    filename = secure_filename(file.filename)
    path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(path)
    res = GeneticUtils.manual_decryption(path, request.form.get('key_input'))
    # Sertakan PSNR bila tersedia (hasil dekripsi citra vs sumber)
    if res.get('psnr_db') is not None:
        res['psnr_note'] = "PSNR vs sumber (komponen selisih kecil) — >40 dB ≈ identik"
    return jsonify(res)

@app.route('/download_result/<path:filename>')
def download_result(filename):
    return send_from_directory(app.config['RESULTS_FOLDER'], filename, as_attachment=True)

@app.route('/preview_result/<path:filename>')
def preview_result(filename):
    return send_from_directory(app.config['RESULTS_FOLDER'], filename, as_attachment=False)

@app.route('/preview_source/<path:filename>')
def preview_source(filename):
    return send_from_directory(app.config['UPLOAD_FOLDER'], filename, as_attachment=False)

@app.route('/result_preview/<path:filename>')
def result_preview(filename):
    file_path = os.path.join(app.config['RESULTS_FOLDER'], filename)
    if not os.path.isfile(file_path):
        return jsonify({'error': 'Berkas hasil tidak ditemukan'}), 404
    try:
        with open(file_path, 'rb') as f: raw = f.read()
        is_image = filename.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.webp', '.tiff'))
        payload = AESUtils.build_cipher_preview(raw, is_image, filename, max_bytes=0 if is_image else 256)
        return jsonify(payload)
    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    print("SISTEM BERJALAN: http://127.0.0.1:5000")
    # F2 fix: baca flag debug dari environment agar produksi aman
    app.run(debug=(os.environ.get('FLASK_DEBUG') == '1'), host='127.0.0.1', port=5000)