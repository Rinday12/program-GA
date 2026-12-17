"""Smoke test untuk Optimasi-Kunci-AES-GA Flask app.

Jalankan:  python -m pytest tests/ -v
Butuh:     pip install pytest
"""
import sys, os, io
from pathlib import Path

# Setup path agar src/ masuk sys.path sebelum import app_main
SRC_DIR = str(Path(__file__).parent.parent / 'src')
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import pytest


@pytest.fixture
def client():
    """Flask test client dengan folder uploads/results di tmp dir."""
    import app_main
    app_main.app.config['TESTING'] = True
    # Arahkan folder upload & result ke lokasi yang aman saat test
    tmp = Path(__file__).parent / 'tmp_test'
    tmp.mkdir(exist_ok=True)
    app_main.app.config['UPLOAD_FOLDER'] = str(tmp)
    with app_main.app.test_client() as c:
        yield c


# ── /upload ────────────────────────────────────────────────────────────────────

def test_upload_missing_file_field(client):
    r = client.post('/upload', data={}, content_type='multipart/form-data')
    assert r.status_code == 200
    assert 'error' in r.get_json()


def test_upload_empty_filename(client):
    data = {
        'file': (io.BytesIO(b'x' * 100), ''),  # filename kosong
    }
    r = client.post('/upload', data=data, content_type='multipart/form-data')
    assert r.status_code == 200
    assert 'error' in r.get_json()


# ── /run_optimization ──────────────────────────────────────────────────────────

def test_run_opt_aes_only_filename_traversal(client):
    """Payload filename '../x' ditolak (harap 4xx, bukan 500)."""
    payload = {
        'mode': 'aes_only',
        'target_key': '00112233445566778899aabbccddeeff',
        'filename': '../etc/passwd',
    }
    r = client.post('/run_optimization', json=payload)
    assert r.status_code in (400, 404), f"Harap 4xx, dapat {r.status_code}"


def test_run_opt_aes_only_no_target_key(client):
    """aes_only tanpa target_key → file tidak ditemukan / error, bukan 500."""
    payload = {
        'mode': 'aes_only',
        'target_key': '',
        'filename': 'nonexistent.pdf',
    }
    r = client.post('/run_optimization', json=payload)
    assert r.status_code in (400, 404), f"Harap 4xx, dapat {r.status_code}"


def test_run_opt_invalid_json(client):
    """Kirim JSON malformed — Flask membalas 400, bukan crash 500."""
    r = client.post(
        '/run_optimization',
        data='not-json{{{',
        content_type='application/json',
    )
    # Flask/WTForms bisa balas 400 atau 415; pastikan bukan 5xx
    assert r.status_code < 500, f"Harap < 500, dapat {r.status_code}"


# ── /get_history (GET, tanpa auth) ────────────────────────────────────────────

def test_get_history(client):
    r = client.get('/get_history')
    assert r.status_code == 200
    data = r.get_json()
    # Bisa list kosong atau list berisi; pastikan valid JSON
    assert isinstance(data, (list, dict))


# ── / (index) ───────────────────────────────────────────────────────────────────

def test_index_returns_200(client):
    r = client.get('/')
    assert r.status_code == 200
