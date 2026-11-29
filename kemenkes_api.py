import os
import re
import time
import requests
from dotenv import load_dotenv

ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(ENV_PATH, override=True)

_cache_token = {"token": None, "expired_at": 0}
_riwayat_gagal = set()  # Mencegah request berulang untuk kata yang tidak ditemukan

DAFTAR_OBAT_UMUM = [
    "paracetamol",
    "amoxicillin",
    "ibuprofen",
    "antasida",
    "omeprazole",
    "cetirizine",
    "loratadine",
    "ambroxol",
    "asam mefenamat",
    "amlodipine",
    "metformin",
    "simvastatin",
    "loperamide",
    "domperidone",
    "vitamin c",
]


def _baca_konfigurasi():
    load_dotenv(ENV_PATH, override=True)
    env_mode = os.getenv("KEMENKES_ENV", "sandbox").strip().lower()
    client_id = os.getenv("KEMENKES_CLIENT_ID", "").strip()
    client_secret = os.getenv("KEMENKES_CLIENT_SECRET", "").strip()

    base_domain = os.getenv("KEMENKES_BASE_URL", "").strip().rstrip("/")
    if not base_domain:
        base_domain = (
            "https://api-satusehat.kemkes.go.id"
            if env_mode == "production"
            else "https://api-satusehat-stg.dto.kemkes.go.id"
        )
    return env_mode, client_id, client_secret, base_domain


def kredensial_siap():
    """Mengecek apakah pengguna sudah mengisi Client ID & Secret asli di .env."""
    _, client_id, client_secret, _ = _baca_konfigurasi()
    if not client_id or not client_secret:
        return False
    if "tempel_" in client_id.lower() or "tempel_" in client_secret.lower():
        return False
    return True


def ambil_token(timeout=8):
    """Mengambil & menyimpan sementara Access Token OAuth2 SATUSEHAT Kemenkes."""
    if not kredensial_siap():
        return None

    sekarang = time.time()
    if _cache_token["token"] and sekarang < _cache_token["expired_at"]:
        return _cache_token["token"]

    env_mode, client_id, client_secret, base_domain = _baca_konfigurasi()
    auth_url = f"{base_domain}/oauth2/v1/accesstoken?grant_type=client_credentials"

    try:
        resp = requests.post(
            auth_url,
            data={"client_id": client_id, "client_secret": client_secret},
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        token = data.get("access_token")
        durasi = int(data.get("expires_in", 3500))
        if token:
            _cache_token["token"] = token
            _cache_token["expired_at"] = sekarang + durasi - 60
            return token
    except Exception as e:
        print(f"[API Kemenkes - {env_mode}] Gagal autentikasi token: {e}")
    return None


def cek_koneksi_api():
    """Menguji apakah Client ID & Secret di .env berhasil terhubung ke SATUSEHAT."""
    env_mode, client_id, _, base_domain = _baca_konfigurasi()
    print(f"Environment : {env_mode.upper()} ({base_domain})")
    if not kredensial_siap():
        print("Status      : BELUM DIISI. Silakan isi KEMENKES_CLIENT_ID & KEMENKES_CLIENT_SECRET di file .env")
        return False

    tampil_id = f"{client_id[:6]}...{client_id[-4:]}" if len(client_id) > 10 else client_id
    print(f"Client ID   : {tampil_id}")
    token = ambil_token(timeout=10)
    if token:
        print("Status      : TERHUBUNG! Access Token SATUSEHAT KFA v2 berhasil didapatkan.")
        return True
    print("Status      : GAGAL. Periksa kembali Client Key, Secret Key, dan KEMENKES_ENV (sandbox/production) di .env")
    return False


def _tentukan_golongan_dari_nie(nie):
    kode = (nie or "")[:3].upper()
    if kode in ("DBL", "GBL", "DBI", "GBI"):
        return "Obat Bebas (Lingkaran Hijau)"
    if kode in ("DTL", "GTL", "DTI", "GTI"):
        return "Obat Bebas Terbatas (Lingkaran Biru)"
    if kode in ("DKL", "GKL", "DKI", "GKI"):
        return "Obat Keras (Lingkaran Merah K)"
    return "Obat Terdaftar KFA Kemenkes"


def _ekstrak_daftar_items(json_resp):
    """Menangani variasi struktur JSON pada endpoint KFA v2 (/products/all)."""
    if not isinstance(json_resp, dict):
        return []
    items_root = json_resp.get("items")
    if isinstance(items_root, dict) and isinstance(items_root.get("data"), list):
        return items_root["data"]
    if isinstance(items_root, list):
        return items_root

    data_root = json_resp.get("data")
    if isinstance(data_root, dict):
        if isinstance(data_root.get("items"), list):
            return data_root["items"]
        if isinstance(data_root.get("data"), list):
            return data_root["data"]
    if isinstance(data_root, list):
        return data_root
    return []


def _ekstrak_item_kfa(item):
    """Mengubah 1 objek JSON produk KFA v2 menjadi tuple 7 kolom tabel SQLite 'obat'."""
    if not isinstance(item, dict):
        return None

    nama = (item.get("name") or item.get("display_name") or "").strip()
    if not nama:
        return None

    nie = str(item.get("nie") or "").strip().upper()
    if not nie:
        for ident in item.get("identifier_ids") or []:
            if isinstance(ident, dict):
                kode = str(ident.get("code") or "").strip().upper()
                if re.match(r"^(D|G)[BKTN][LI][0-9A-Z]{8,13}$", kode):
                    nie = kode
                    break
    if not nie:
        kfa_code = item.get("kfa_code") or ""
        if not kfa_code:
            return None
        nie = f"KFA{kfa_code}"

    daftar_zat = []
    for z in item.get("active_ingredients") or []:
        if isinstance(z, dict):
            zat = (z.get("zat_aktif") or z.get("name") or "").strip()
            dosis = (z.get("kekuatan_zat_aktif") or z.get("strength") or "").strip()
            gabung = f"{zat} {dosis}".strip()
            if gabung:
                daftar_zat.append(gabung)
    zat_aktif = ", ".join(daftar_zat) if daftar_zat else "Lihat komposisi pada kemasan"

    sediaan = ""
    dosage_form = item.get("dosage_form")
    if isinstance(dosage_form, dict):
        sediaan = (dosage_form.get("name") or "").strip()

    golongan = _tentukan_golongan_dari_nie(nie)
    info_sediaan = f" - Sediaan {sediaan}" if sediaan else ""
    indikasi = f"{golongan}{info_sediaan} (Katalog KFA Kemenkes)"
    aturan = (
        "Harus sesuai resep dokter"
        if "Keras" in golongan
        else "Gunakan sesuai dosis & aturan pakai pada kemasan fisik"
    )
    peringatan = "Perhatikan kontraindikasi & aturan pakai pada kemasan obat"

    return (nie, nama, zat_aktif, golongan, indikasi, aturan, peringatan)


def sinkron_kata_kunci(conn, keyword, jumlah=30, timeout=10):
    """Menarik daftar obat dari API KFA Kemenkes berdasarkan kata kunci/NIE ke SQLite."""
    keyword = (keyword or "").strip()
    if not keyword:
        return 0

    token = ambil_token(timeout=timeout)
    if not token:
        print("[API Kemenkes] Lewati sinkronisasi karena kredensial .env belum aktif.")
        return 0

    _, _, _, base_domain = _baca_konfigurasi()
    url = f"{base_domain}/kfa-v2/products/all"

    try:
        resp = requests.get(
            url,
            params={
                "page": 1,
                "size": jumlah,
                "product_type": "farmasi",
                "keyword": keyword,
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
        resp.raise_for_status()
        items = _ekstrak_daftar_items(resp.json())

        baris_baru = []
        for item in items:
            parsed = _ekstrak_item_kfa(item)
            if parsed:
                baris_baru.append(parsed)

        if baris_baru:
            conn.executemany(
                "INSERT OR REPLACE INTO obat VALUES (?, ?, ?, ?, ?, ?, ?)",
                baris_baru,
            )
            conn.commit()
            print(f"[API Kemenkes] Tersimpan {len(baris_baru)} data obat untuk '{keyword}'.")
        else:
            print(f"[API Kemenkes] Tidak ditemukan produk farmasi untuk '{keyword}'.")
        return len(baris_baru)
    except Exception as e:
        print(f"[API Kemenkes] Gagal mengambil data '{keyword}': {e}")
        return 0


def sinkron_obat_umum(conn, jumlah_per_kata=25):
    """Menarik kumpulan obat umum di Indonesia sekaligus dari API KFA Kemenkes."""
    if not cek_koneksi_api():
        return 0

    total = 0
    for kata in DAFTAR_OBAT_UMUM:
        total += sinkron_kata_kunci(conn, kata, jumlah=jumlah_per_kata, timeout=12)

    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM obat")
    total_db = cursor.fetchone()[0]
    print(f"\n[SELESAI] Total entri tersinkron sesi ini: {total} | Total obat di database lokal: {total_db}")
    return total


def cari_otomatis_ke_api(conn, query):
    """
    Auto-lookup cepat saat webcam menemukan NIE atau nama obat baru yang belum ada di SQLite.
    Jika ditemukan di API KFA Kemenkes, otomatis disimpan ke obat_kemenkes.db.
    """
    query_bersih = (query or "").strip()
    if len(query_bersih) < 5 or not kredensial_siap():
        return None

    kunci_cache = query_bersih.upper()
    if kunci_cache in _riwayat_gagal:
        return None

    jumlah_masuk = sinkron_kata_kunci(conn, query_bersih, jumlah=10, timeout=5)
    if jumlah_masuk <= 0:
        _riwayat_gagal.add(kunci_cache)
        return None

    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM obat WHERE nie = ? OR LOWER(nama_obat) LIKE ?",
        (kunci_cache, f"%{query_bersih.lower()}%"),
    )
    return cursor.fetchone()
