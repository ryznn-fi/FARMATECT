import io
import os
import re
import sys
import math
import time
import wave
import queue
import struct
import tempfile
import calendar
import sqlite3
import argparse
import threading
from datetime import datetime
import cv2
import numpy as np
import pygame
import pyttsx3
from gtts import gTTS
from rapidocr_onnxruntime import RapidOCR
from ultralytics import YOLO
from kemenkes_api import (
    cek_koneksi_api,
    kredensial_siap,
    sinkron_kata_kunci,
    sinkron_obat_umum,
    cari_otomatis_ke_api,
)

# ==========================================
# 0. KONFIGURASI UTAMA
# ==========================================
CAMERA_SOURCE = 1                    # 0 = kamera laptop, 1/2 = kamera HP
MODEL_PATH = "yolo11n.pt"            # Model YOLO11 bawaan
SKIP_FRAME_YOLO = 2                  # Jalankan YOLO tiap 2 frame sekali agar ringan
UKURAN_INFERENSI_YOLO = 320          # Resolusi inferensi ringan untuk CPU
SUARA_AKTIF = True                   # True = aktifkan sirine & panduan suara
AMBANG_KELAYAKAN = 88                # Batas minimal skor kelayakan (> 88% baru lolos)


# ==========================================
# 0B. GENERATOR SIRINE & SISTEM SUARA BAHASA INDONESIA
# ==========================================
antrean_suara = queue.Queue()
_mixer_siap = False


def _init_audio_mixer():
    global _mixer_siap
    if not _mixer_siap:
        try:
            pygame.mixer.init(frequency=22050, size=-16, channels=1, buffer=1024)
            _mixer_siap = True
        except Exception as e:
            print(f"[Audio Init Warning] {e}")


def buat_wav_sirine_singkat(durasi_detik=1.15, sample_rate=22050):
    """Membuat sinyal audio sirine darurat 3-pulsa secara sintetis dalam memori (WAV)."""
    jumlah_sample = int(sample_rate * durasi_detik)
    buf = io.BytesIO()

    with wave.open(buf, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)

        frames = bytearray()
        for i in range(jumlah_sample):
            t = i / sample_rate
            siklus = (t * 2.6) % 1.0
            if siklus < 0.78:
                freq = 780.0 + 340.0 * math.sin(2.0 * math.pi * 4.5 * t)
                amplop = min(1.0, siklus / 0.05) * min(1.0, (0.78 - siklus) / 0.05)
                nilai = int(26000 * amplop * math.sin(2.0 * math.pi * freq * t))
            else:
                nilai = 0
            frames.extend(struct.pack("<h", max(-32767, min(32767, nilai))))

        wav_file.writeframes(bytes(frames))

    return buf.getvalue()


WAV_SIRINE_BYTES = buat_wav_sirine_singkat()


def _putar_sirine_sekarang():
    """Memutar sirine singkat sebelum kalimat penolakan dibacakan."""
    _init_audio_mixer()
    try:
        if _mixer_siap:
            suara_sirine = pygame.mixer.Sound(buffer=WAV_SIRINE_BYTES)
            suara_sirine.set_volume(0.95)
            channel = suara_sirine.play()
            while channel and channel.get_busy():
                time.sleep(0.03)
            return
    except Exception as e:
        print(f"[Sirine Pygame Warning] {e}")

    try:
        import winsound
        winsound.PlaySound(WAV_SIRINE_BYTES, winsound.SND_MEMORY)
    except Exception:
        pass


def _bicara_fallback_offline(teks):
    """Cadangan otomatis memakai pyttsx3 jika laptop sedang offline."""
    try:
        try:
            import pythoncom
            pythoncom.CoInitialize()
        except ImportError:
            pass
        engine = pyttsx3.init()
        engine.setProperty("rate", 160)
        engine.setProperty("volume", 1.0)
        engine.say(teks)
        engine.runAndWait()
        engine.stop()
        del engine
    except Exception as err:
        print(f"[Suara Offline Error] {err}")


def _worker_suara():
    """Thread latar belakang untuk memutar sirine dan suara Bahasa Indonesia."""
    _init_audio_mixer()
    temp_dir = tempfile.gettempdir()

    while True:
        item = antrean_suara.get()
        if item is None:
            break

        teks, pakai_sirine = item
        if pakai_sirine:
            print("[ALARM] Membunyikan sirine peringatan singkat...")
            _putar_sirine_sekarang()

        if teks:
            file_audio = os.path.join(temp_dir, f"suara_obat_{int(time.time() * 1000)}.mp3")
            try:
                print(f"[SUARA] Membacakan: {teks}")
                tts = gTTS(text=teks, lang="id", slow=False)
                tts.save(file_audio)

                if _mixer_siap:
                    pygame.mixer.music.load(file_audio)
                    pygame.mixer.music.set_volume(1.0)
                    pygame.mixer.music.play()
                    while pygame.mixer.music.get_busy():
                        if not antrean_suara.empty():
                            pygame.mixer.music.stop()
                            break
                        time.sleep(0.05)
                    pygame.mixer.music.unload()
                else:
                    _bicara_fallback_offline(teks)
            except Exception as e:
                print(f"[Info Suara] Beralih ke suara offline ({e})...")
                _bicara_fallback_offline(teks)
            finally:
                if os.path.exists(file_audio):
                    try:
                        os.remove(file_audio)
                    except OSError:
                        pass

        antrean_suara.task_done()


threading.Thread(target=_worker_suara, daemon=True).start()


def ucapkan(teks, aktif=True, pakai_sirine=False):
    """Memasukkan pesan suara (dan opsi sirine) ke antrean audio."""
    if not aktif:
        return
    while not antrean_suara.empty():
        try:
            antrean_suara.get_nowait()
            antrean_suara.task_done()
        except queue.Empty:
            break
    antrean_suara.put((teks, pakai_sirine))


# ==========================================
# 1. FUNGSI KAMERA
# ==========================================
def buka_kamera(source):
    """Membuka kamera dengan resolusi optimal (640x480)."""
    if isinstance(source, str) and source.strip().isdigit():
        source = int(source)

    if isinstance(source, int):
        cap = cv2.VideoCapture(source, cv2.CAP_DSHOW)
        if not cap.isOpened():
            cap.release()
            cap = cv2.VideoCapture(source)
    else:
        cap = cv2.VideoCapture(source)
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 640)
    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 480)
    return cap


def cek_daftar_kamera(maks=6):
    """Menampilkan nomor kamera yang tersedia di laptop."""
    print("Mencari kamera yang tersedia...")
    for i in range(maks):
        cap = cv2.VideoCapture(i, cv2.CAP_DSHOW)
        ada = cap.isOpened()
        print(f"  Kamera {i}: {'ADA' if ada else 'tidak ada'}")
        cap.release()


# ==========================================
# 2. SETUP DATABASE OBAT (SQLite + KFA Kemenkes)
# ==========================================
def init_db(db_name="obat_kemenkes.db"):
    conn = sqlite3.connect(db_name)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS obat (
            nie TEXT PRIMARY KEY,
            nama_obat TEXT NOT NULL,
            zat_aktif TEXT,
            golongan TEXT,
            indikasi TEXT,
            aturan_pakai TEXT,
            peringatan TEXT
        )
    """)

    data_awal = [
        (
            "DBL7822235610A1", "Paracetamol 500mg", "Paracetamol",
            "Obat Bebas (Lingkaran Hijau)", "Menurunkan demam dan meredakan nyeri ringan sampai sedang",
            "Dewasa: 1 sampai 2 kaplet, 3 sampai 4 kali sehari, maksimal 8 kaplet per hari",
            "Hati-hati pada penderita gangguan fungsi hati"
        ),
        (
            "DKL9505015701A1", "Amoxicillin 500mg", "Amoxicillin Trihydrate",
            "Obat Keras (Lingkaran Merah K)", "Antibiotik untuk infeksi bakteri",
            "Harus sesuai resep dokter dan wajib dihabiskan",
            "Wajib resep dokter. Hentikan jika muncul reaksi alergi"
        ),
        (
            "DBL7820906263A1", "Antasida Doen", "Aluminium Hidroksida & Magnesium Hidroksida",
            "Obat Bebas (Lingkaran Hijau)", "Mengurangi gejala kelebihan asam lambung atau maag",
            "Dewasa: 1 sampai 2 tablet dikunyah, 3 sampai 4 kali sehari, 1 jam sebelum makan",
            "Tidak dianjurkan digunakan terus-menerus lebih dari 2 minggu"
        ),
        (
            "DBL8511621463A1", "Plantacid Forte Tablet Kunyah",
            "Aluminium Hydroxide 400 mg, Magnesium Hydroxide 400 mg, Simethicone 100 mg",
            "Obat Bebas (Lingkaran Hijau)",
            "Mengatasi kelebihan asam lambung, tukak lambung, mual, dan kembung",
            "Dewasa: 1 sampai 2 tablet kunyah, 3 sampai 4 kali sehari, 1 sampai 2 jam setelah makan dan menjelang tidur",
            "Hindari pada gagal ginjal berat. Tidak dianjurkan pemakaian lebih dari 2 minggu tanpa petunjuk dokter"
        ),
        (
            "DBL8511602633B1", "Plantacid Forte Suspensi 100ml",
            "Aluminium Hydroxide 400 mg, Magnesium Hydroxide 400 mg, Simethicone 100 mg per 5 ml",
            "Obat Bebas (Lingkaran Hijau)",
            "Mengatasi kelebihan asam lambung, tukak lambung, mual, dan kembung",
            "Kocok dahulu. Dewasa: 5 sampai 10 mililiter, 3 sampai 4 kali sehari, 1 sampai 2 jam setelah makan dan menjelang tidur",
            "Hindari pada gagal ginjal berat. Tidak dianjurkan pemakaian lebih dari 2 minggu tanpa petunjuk dokter"
        )
    ]

    cursor.executemany("INSERT OR IGNORE INTO obat VALUES (?, ?, ?, ?, ?, ?, ?)", data_awal)
    conn.commit()
    return conn


# ==========================================
# 3. PREPROCESSING & VERIFIKASI BERLAPIS (3 PILAR)
# ==========================================
def preprocess_crop(crop_img):
    """Meningkatkan ketajaman dan kontras teks kemasan sebelum OCR."""
    h, w = crop_img.shape[:2]
    if w < 380:
        crop_img = cv2.resize(crop_img, None, fx=1.6, fy=1.6, interpolation=cv2.INTER_CUBIC)

    gray = cv2.cvtColor(crop_img, cv2.COLOR_BGR2GRAY)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
    enhanced = clahe.apply(gray)
    return cv2.cvtColor(enhanced, cv2.COLOR_GRAY2BGR)


BULAN_MAP = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MEI": 5, "MAY": 5,
    "JUN": 6, "JUL": 7, "AGU": 8, "AUG": 8, "SEP": 9, "OKT": 10,
    "OCT": 10, "NOV": 11, "DES": 12, "DEC": 12
}

NAMA_BULAN_ID = [
    "", "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember"
]

HEADER_KOMPOSISI_EKSPLISIT = [
    "komposisi", "composition", "tiap tablet", "tiap kaplet", "tiap kapsul",
    "tiap 5 ml", "tiap ml", "mengandung", "zat aktif", "active ingredient"
]

KATA_KUNCI_KOMPOSISI = HEADER_KOMPOSISI_EKSPLISIT + [
    "paracetamol", "amoxicillin", "aluminium", "aluminum", "magnesium",
    "simethicone", "simetikon", "hydroxide", "hidroksida", "antasida"
]

KATA_UMUM_BUKAN_MEREK = {
    "TABLET", "KAPLET", "KAPSUL", "SUSPENSI", "SIRUP", "KOMPOSISI",
    "COMPOSITION", "MENGANDUNG", "DEWASA", "SEHARI", "EXPIRED",
    "KADALUARSA", "KUNYAH", "SIMPAN", "ATURAN", "PERINGATAN"
}


def _ekstrak_tanggal_terbaik(teks_raw):
    """
    Mengekstrak pasangan (bulan, tahun) EXP dengan memprioritaskan label EXP/ED
    agar tidak tertukar dengan tanggal produksi (MFG).
    """
    pola_exp_teks = re.search(
        r'(?:EXP|EXPIRED|KADALUARSA|ED)[\s:\.\-]*'
        r'(JAN|FEB|MAR|APR|MEI|MAY|JUN|JUL|AGU|AUG|SEP|OKT|OCT|NOV|DES|DEC)[A-Z]*[\s/\-\.]*(20\d{2}|\d{2})\b',
        teks_raw
    )
    if pola_exp_teks:
        return BULAN_MAP[pola_exp_teks.group(1)], int(pola_exp_teks.group(2))

    teks_angka = (
        teks_raw.replace('O', '0')
        .replace('D', '0')
        .replace('I', '1')
        .replace('L', '1')
        .replace('Z', '2')
        .replace('S', '5')
        .replace('B', '8')
    )

    pola_exp_angka = re.search(
        r'(?:EXP|EXP1RED|KADALUAR5A|ED)[\s:\.\-]*(0?[1-9]|1[0-2])[\s/\-\.](20\d{2}|\d{2})\b',
        teks_angka
    )
    if pola_exp_angka:
        return int(pola_exp_angka.group(1)), int(pola_exp_angka.group(2))

    kandidat = []
    for m in re.finditer(
        r'\b(JAN|FEB|MAR|APR|MEI|MAY|JUN|JUL|AGU|AUG|SEP|OKT|OCT|NOV|DES|DEC)[A-Z]*[\s/\-\.]*(20\d{2}|\d{2})\b',
        teks_raw
    ):
        thn = int(m.group(2))
        thn = thn + 2000 if thn < 100 else thn
        kandidat.append((thn, BULAN_MAP[m.group(1)]))

    for m in re.finditer(r'\b(0?[1-9]|1[0-2])[\s/\-\.](20\d{2}|\d{2})\b', teks_angka):
        thn = int(m.group(2))
        thn = thn + 2000 if thn < 100 else thn
        kandidat.append((thn, int(m.group(1))))

    if kandidat:
        thn_terakhir, bln_terakhir = max(kandidat)
        return bln_terakhir, thn_terakhir

    return None, None


def verifikasi_exp_date(teks_ocr):
    """
    Layer Verifikasi EXP DATE (Bobot Maksimal: 35%).
    Mengembalikan: (skor_exp, status_kode, label_singkat, narasi_suara)
    """
    teks_raw = teks_ocr.upper()
    bulan, tahun = _ekstrak_tanggal_terbaik(teks_raw)

    if bulan is None or tahun is None:
        if re.search(r'\b(EXP|EXPIRED|KADALUARSA|ED)\b', teks_raw):
            return 15, "PARSIAL", "EXP TIDAK JELAS", None
        return 0, "KOSONG", "EXP TIDAK TERBACA", None

    if tahun < 100:
        tahun += 2000

    if not (2000 <= tahun <= 2099):
        return 15, "PARSIAL", "EXP TIDAK VALID", None

    hari_terakhir = calendar.monthrange(tahun, bulan)[1]
    tgl_exp = datetime(tahun, bulan, hari_terakhir, 23, 59, 59)
    selisih_hari = (tgl_exp - datetime.now()).days
    nama_bulan = NAMA_BULAN_ID[bulan]

    if selisih_hari < 0:
        return (
            35,
            "KADALUARSA",
            f"KADALUARSA ({bulan:02d}/{tahun})",
            f"Peringatan! Obat ini sudah kadaluarsa pada bulan {nama_bulan} {tahun}. Jangan dikonsumsi."
        )
    elif selisih_hari <= 90:
        return (
            35,
            "SEGERA_EXP",
            f"SEGERA EXP ({bulan:02d}/{tahun})",
            f"Perhatian, obat ini akan segera kadaluarsa pada bulan {nama_bulan} {tahun}."
        )

    return (
        35,
        "AMAN",
        f"EXP AMAN ({bulan:02d}/{tahun})",
        f"Obat layak konsumsi sampai bulan {nama_bulan} {tahun}."
    )


def verifikasi_nama_obat(conn, teks_ocr, izinkan_api=True):
    """
    Layer Verifikasi NAMA OBAT / NIE (Bobot Maksimal: 35%).
    Mengecek database SQLite lokal terlebih dahulu, lalu otomatis mencari ke API KFA Kemenkes
    bila ditemukan NIE atau merek baru yang belum tersimpan di lokal.
    """
    cursor = conn.cursor()
    teks_bersih = re.sub(r'[^A-Z0-9]', '', teks_ocr.upper())

    # 1. Cek kecocokan NIE di SQLite lokal
    if teks_bersih:
        cursor.execute("SELECT * FROM obat WHERE ? LIKE '%' || nie || '%'", (teks_bersih,))
        hasil = cursor.fetchone()
        if hasil:
            return 35, hasil, hasil[1]

    # 2. Cek kecocokan nama obat di SQLite lokal
    for kata in teks_ocr.split():
        kata_bersih = re.sub(r'[^a-zA-Z0-9]', '', kata)
        if len(kata_bersih) >= 5 and kata_bersih.upper() not in KATA_UMUM_BUKAN_MEREK:
            cursor.execute("SELECT * FROM obat WHERE LOWER(nama_obat) LIKE ?", (f"%{kata_bersih.lower()}%",))
            hasil = cursor.fetchone()
            if hasil:
                return 35, hasil, hasil[1]

    # 3. Jika terdeteksi pola NIE BPOM baru -> Auto-lookup ke API KFA Kemenkes
    match_nie = re.search(r'\b(DBL|DKL|DTL|GKL|GNL|GBL|GTL|DBI|DKI|DTI)[0-9A-Z]{8,13}\b', teks_bersih)
    if match_nie:
        nie_temuan = match_nie.group(0)
        if izinkan_api:
            hasil_api = cari_otomatis_ke_api(conn, nie_temuan)
            if hasil_api:
                return 35, hasil_api, hasil_api[1]
        return 25, None, f"NIE {nie_temuan}"

    # 4. Jika terdeteksi kandidat nama merek obat baru -> Auto-lookup ke API KFA Kemenkes
    kandidat_merek = []
    for k in teks_ocr.split():
        bersih = re.sub(r'[^A-Za-z]', '', k)
        if len(bersih) >= 6 and bersih.upper() not in KATA_UMUM_BUKAN_MEREK:
            kandidat_merek.append(bersih)

    if kandidat_merek:
        if izinkan_api:
            for merek in kandidat_merek[:2]:
                hasil_api = cari_otomatis_ke_api(conn, merek)
                if hasil_api:
                    return 35, hasil_api, hasil_api[1]
        return 20, None, kandidat_merek[0].upper()

    return 0, None, "NAMA TIDAK TERBACA"


def verifikasi_komposisi(teks_ocr, info_db=None):
    """
    Layer Verifikasi KOMPOSISI FISIK (Bobot Maksimal: 30%).
    Memastikan spesifikasi komposisi/zat aktif benar-benar tercetak & terbaca di kemasan fisik.
    """
    teks_lower = teks_ocr.lower()

    ada_kata_komposisi = any(k in teks_lower for k in KATA_KUNCI_KOMPOSISI)
    ada_dosis_satuan = bool(re.search(r'\b\d+(\.\d+)?\s*(mg|mcg|gram|gr|ml|%)\b', teks_lower))

    ada_zat_aktif_fisik = False
    if info_db and info_db[2]:
        token_zat = [
            t.lower() for t in re.split(r'[^a-zA-Z]+', info_db[2])
            if len(t) >= 5 and t.lower() not in ("per", "dan", "atau", "lihat", "kemasan")
        ]
        if any(tok in teks_lower for tok in token_zat):
            ada_zat_aktif_fisik = True

    if (ada_kata_komposisi and ada_dosis_satuan) or (ada_zat_aktif_fisik and ada_dosis_satuan):
        return 30, "KOMPOSISI LENGKAP"
    elif ada_kata_komposisi or ada_zat_aktif_fisik:
        return 30, "KOMPOSISI TERBACA"
    elif ada_dosis_satuan:
        return 15, "KOMPOSISI PARSIAL"

    return 0, "KOMPOSISI TIDAK TERBACA"


def evaluasi_kelayakan_lengkap(teks_gabungan, conn, teks_belakang=None, izinkan_api=True):
    """
    Menggabungkan 3 layer verifikasi (dari Sisi Depan + Sisi Belakang) dan menghitung Skor Kelayakan (0 - 100%).
    Jika skor <= 88%, sistem menolak & memicu sirine + arahan minta bantuan orang lain.
    """
    skor_nama, info_db, label_nama = verifikasi_nama_obat(conn, teks_gabungan, izinkan_api=izinkan_api)
    skor_exp, status_exp, label_exp, suara_exp = verifikasi_exp_date(teks_gabungan)

    # Jika teks_belakang tersedia, pastikan judul obat di sisi depan tidak dianggap komposisi
    # kecuali di sisi depan memang tercetak label eksplisit "Komposisi / Tiap tablet / Mengandung"
    if teks_belakang is not None:
        ada_header_komposisi_depan = any(h in teks_gabungan.lower() for h in HEADER_KOMPOSISI_EKSPLISIT)
        sumber_teks_komposisi = teks_gabungan if ada_header_komposisi_depan else teks_belakang
    else:
        sumber_teks_komposisi = teks_gabungan

    skor_komp, label_komp = verifikasi_komposisi(sumber_teks_komposisi, info_db)
    skor_total = skor_nama + skor_exp + skor_komp

    checklist = {
        "nama": (skor_nama >= 30, f"NAMA ({skor_nama}/35%)"),
        "exp": (skor_exp >= 30, f"EXP ({skor_exp}/35%)"),
        "komposisi": (skor_komp >= 25, f"KOMPOSISI ({skor_komp}/30%)"),
    }

    kekurangan = []
    if skor_nama < 30:
        kekurangan.append("Nama Obat")
    if skor_exp < 30:
        kekurangan.append("Tanggal Kadaluarsa")
    if skor_komp < 25:
        kekurangan.append("Komposisi")

    # GATEKEEPER: Jika skor kelayakan <= 88%, TOLAK + SIRINE + ARAHAN MINTA BANTUAN
    if skor_total <= AMBANG_KELAYAKAN:
        teks_kurang = ", ".join(kekurangan) if kekurangan else "Spesifikasi kurang jelas"
        status_banner = f"DITOLAK ({skor_total}% <= {AMBANG_KELAYAKAN}%) | Kurang: {teks_kurang}"
        narasi_tolak = (
            f"Peringatan! Setelah pemindaian depan dan belakang, skor kelayakan spesifikasi obat hanya {skor_total} persen, "
            f"tidak memenuhi batas minimal {AMBANG_KELAYAKAN} persen karena {teks_kurang} tidak terbaca lengkap. "
            f"Sistem menolak verifikasi obat ini. Silakan minta bantuan orang lain atau apoteker untuk memeriksa obat secara langsung."
        )
        return {
            "tahap": 2,
            "selesai": True,
            "lolos": False,
            "skor": skor_total,
            "warna": (0, 0, 230),
            "banner": status_banner,
            "sub_banner": "TINDAKAN: Minta bantuan orang lain / apoteker untuk cek kemasan fisik!",
            "suara": narasi_tolak,
            "sirine": True,
            "checklist": checklist,
            "info_db": info_db,
            "label_nama": label_nama
        }

    # LOLOS SKOR KELAYAKAN (> 88%), sekarang cek keamanan tanggal kadaluarsa
    if status_exp == "KADALUARSA":
        status_banner = f"DITOLAK KADALUARSA | {label_nama} | {label_exp} (Skor {skor_total}%)"
        narasi_exp = (
            f"Bahaya! Spesifikasi {label_nama} lengkap {skor_total} persen, "
            f"tetapi {suara_exp} Segera buang atau minta bantuan orang lain."
        )
        return {
            "tahap": 2,
            "selesai": True,
            "lolos": False,
            "skor": skor_total,
            "warna": (0, 0, 230),
            "banner": status_banner,
            "sub_banner": "PERINGATAN KERAS: OBAT KADALUARSA - JANGAN DIKONSUMSI!",
            "suara": narasi_exp,
            "sirine": True,
            "checklist": checklist,
            "info_db": info_db,
            "label_nama": label_nama
        }

    # LOLOS SEMUA VERIFIKASI (> 88% & BELUM KADALUARSA)
    warna_ok = (0, 195, 70) if status_exp == "AMAN" else (0, 165, 255)
    status_banner = f"LOLOS ({skor_total}%) | {label_nama} | {label_exp} | {label_komp}"

    if info_db:
        _, nama, zat, gol, indikasi, aturan, _ = info_db
        narasi_ok = (
            f"Verifikasi dua sisi berhasil dengan skor kelayakan {skor_total} persen. "
            f"Obat terdeteksi: {nama}, komposisi {zat}. "
            f"Kegunaan: {indikasi}. Aturan pakai: {aturan}. {suara_exp}"
        )
        sub_banner = f"Indikasi: {indikasi[:68]}..."
    else:
        narasi_ok = (
            f"Verifikasi dua sisi lengkap dengan skor {skor_total} persen. "
            f"Terdeteksi {label_nama}. {suara_exp}"
        )
        sub_banner = "Spesifikasi fisik 2 sisi lengkap (Nama, EXP Date, dan Komposisi terverifikasi)."

    return {
        "tahap": 2,
        "selesai": True,
        "lolos": True,
        "skor": skor_total,
        "warna": warna_ok,
        "banner": status_banner,
        "sub_banner": sub_banner,
        "suara": narasi_ok,
        "sirine": False,
        "checklist": checklist,
        "info_db": info_db,
        "label_nama": label_nama
    }


# ==========================================
# 4. EKSEKUSI OCR & ALUR PEMINDAIAN 2 SISI
# ==========================================
def baca_teks_dari_frame(frame, deteksi_terakhir, ocr_engine, label_sesi="DEPAN"):
    h, w, _ = frame.shape
    kandidat_crop = []

    for cls_name, conf, x1, y1, x2, y2 in deteksi_terakhir:
        if cls_name == "person":
            continue
        crop = frame[max(y1, 0):y2, max(x1, 0):x2]
        if crop.size > 0:
            kandidat_crop.append((cls_name, crop))

    mx, my = int(w * 0.10), int(h * 0.14)
    crop_viewfinder = frame[my:h - my, mx:w - mx]
    kandidat_crop.append((f"area_{label_sesi.lower()}", crop_viewfinder))

    kumpulan_teks = []
    for sumber_area, crop in kandidat_crop:
        processed = preprocess_crop(crop)
        hasil_ocr, _ = ocr_engine(processed)
        daftar_teks = [baris[1] for baris in hasil_ocr] if hasil_ocr else []
        teks_area = " ".join(daftar_teks).strip()
        if teks_area:
            print(f"[OCR {label_sesi} - {sumber_area}] -> '{teks_area}'")
            kumpulan_teks.append(teks_area)

    return " ".join(kumpulan_teks).strip()


def proses_tahap_1_depan(frame, deteksi_terakhir, ocr_engine, conn, suara_aktif=True):
    """Tahap 1: Memindai sisi depan kemasan obat, lalu menyuruh pengguna membalik obat."""
    print("\n" + "=" * 55)
    print("TAHAP 1/2: MEMINDAI SISI DEPAN KEMASAN OBAT")
    print("=" * 55)

    teks_depan = baca_teks_dari_frame(frame, deteksi_terakhir, ocr_engine, label_sesi="DEPAN")
    skor_nama, info_db, label_nama = verifikasi_nama_obat(conn, teks_depan, izinkan_api=True)
    skor_exp, _, _, _ = verifikasi_exp_date(teks_depan)
    ada_header_komp = any(h in teks_depan.lower() for h in HEADER_KOMPOSISI_EKSPLISIT)
    skor_komp, _ = verifikasi_komposisi(teks_depan, info_db) if ada_header_komp else (0, "BELUM DICEK")
    skor_sementara = skor_nama + skor_exp + skor_komp

    checklist = {
        "nama": (skor_nama >= 30, f"NAMA ({skor_nama}/35%)"),
        "exp": (skor_exp >= 30, f"EXP ({skor_exp}/35%)"),
        "komposisi": (skor_komp >= 25, f"KOMPOSISI ({skor_komp}/30%)"),
    }

    if skor_nama > 0:
        suara_balik = (
            f"Sisi depan terbaca: {label_nama}. "
            f"Sekarang silakan balik kemasan obat ke sisi belakang untuk mengecek tanggal kadaluarsa dan komposisi, lalu tekan spasi."
        )
        banner = f"TAHAP 1 OK: {label_nama} | SEKARANG BALIK OBAT -> TEKAN [SPASI]"
    else:
        suara_balik = (
            "Sisi depan selesai dipindai namun nama obat belum jelas. "
            "Silakan balik kemasan obat ke sisi belakang untuk memeriksa tanggal kadaluarsa dan komposisi, lalu tekan spasi."
        )
        banner = "TAHAP 1 SELESAI (Nama belum jelas) | BALIK OBAT -> TEKAN [SPASI]"

    print(f"[TAHAP 1] Teks Depan: '{teks_depan}' | Nama Terdeteksi: {label_nama}")
    ucapkan(suara_balik, aktif=suara_aktif, pakai_sirine=False)

    return {
        "tahap": 2,
        "selesai": False,
        "lolos": None,
        "skor": skor_sementara,
        "warna": (0, 185, 255),
        "banner": banner,
        "sub_banner": "LANGKAH 2/2: Arahkan SISI BELAKANG kemasan (EXP & Komposisi) lalu tekan [SPASI]",
        "checklist": checklist,
        "info_db": info_db,
        "teks_depan": teks_depan
    }


def proses_tahap_2_belakang(frame, deteksi_terakhir, ocr_engine, conn, teks_depan, suara_aktif=True):
    """Tahap 2: Memindai sisi belakang obat, menggabungkan dengan sisi depan, dan verifikasi akhir."""
    print("\n" + "=" * 55)
    print("TAHAP 2/2: MEMINDAI SISI BELAKANG & VERIFIKASI LENGKAP")
    print("=" * 55)

    teks_belakang = baca_teks_dari_frame(frame, deteksi_terakhir, ocr_engine, label_sesi="BELAKANG")
    teks_gabungan = f"{teks_depan} {teks_belakang}".strip()

    hasil_eval = evaluasi_kelayakan_lengkap(
        teks_gabungan, conn, teks_belakang=teks_belakang, izinkan_api=True
    )
    hasil_eval["teks_depan"] = teks_depan

    print(f"[GABUNGAN 2 SISI] '{teks_gabungan}'")
    print(f"[SKOR KELAYAKAN] {hasil_eval['skor']}% (Ambang Minimal: > {AMBANG_KELAYAKAN}%)")
    for _, (ok, lbl) in hasil_eval["checklist"].items():
        print(f"  - {'[TERPENUHI]' if ok else '[KURANG]   '} {lbl}")
    print(f"[KEPUTUSAN] {hasil_eval['banner']}")

    if hasil_eval["info_db"]:
        nie, nama, zat, gol, indikasi, aturan, peringatan = hasil_eval["info_db"]
        print(f"[DETAIL DATABASE] {nama} ({nie}) | {gol}")
        print(f"  Zat Aktif    : {zat}")
        print(f"  Aturan Pakai : {aturan}")
        print(f"  Peringatan   : {peringatan}")

    ucapkan(hasil_eval["suara"], aktif=suara_aktif, pakai_sirine=hasil_eval["sirine"])
    return hasil_eval


# ==========================================
# 5. KOMPONEN UI / UX MODERN (2-STEP HUD)
# ==========================================
def gambar_siku_viewfinder(img, x1, y1, x2, y2, warna, tebal=3, panjang=28):
    """Menggambar sudut bingkai scanner modern (corner brackets)."""
    cv2.line(img, (x1, y1), (x1 + panjang, y1), warna, tebal)
    cv2.line(img, (x1, y1), (x1, y1 + panjang), warna, tebal)
    cv2.line(img, (x2, y1), (x2 - panjang, y1), warna, tebal)
    cv2.line(img, (x2, y1), (x2, y1 + panjang), warna, tebal)
    cv2.line(img, (x1, y2), (x1 + panjang, y2), warna, tebal)
    cv2.line(img, (x1, y2), (x1, y2 - panjang), warna, tebal)
    cv2.line(img, (x2, y2), (x2 - panjang, y2), warna, tebal)
    cv2.line(img, (x2, y2), (x2, y2 - panjang), warna, tebal)


def gambar_hud_ui(frame, state_ui, suara_aktif, api_siap=False):
    """Merender tampilan HUD modern dengan indikator Tahap 1 (Depan) -> Tahap 2 (Belakang)."""
    h, w, _ = frame.shape
    overlay = frame.copy()

    # 1. TOP HEADER BAR
    cv2.rectangle(overlay, (0, 0), (w, 44), (18, 22, 28), -1)
    # 2. STEP INDICATOR PILLS (Kanan Atas di bawah header)
    cv2.rectangle(overlay, (w - 220, 52), (w - 10, 114), (18, 22, 28), -1)
    # 3. SIDE CHECKLIST CARD (Kiri Atas di bawah header)
    cv2.rectangle(overlay, (10, 52), (205, 140), (18, 22, 28), -1)
    # 4. BOTTOM PANEL & SCORE BAR
    cv2.rectangle(overlay, (0, h - 98), (w, h), (15, 18, 24), -1)

    cv2.addWeighted(overlay, 0.78, frame, 0.22, 0, frame)

    # Header Title, Status API KFA, & Status Suara
    cv2.putText(frame, "MEDISCAN AI  |  SCAN 2 SISI OBAT", (12, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.54, (240, 248, 255), 2)

    badge_api = "API KFA: ON" if api_siap else "DB: LOKAL"
    warna_api = (80, 220, 255) if api_siap else (150, 165, 180)
    cv2.putText(frame, badge_api, (w - 245, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.45, warna_api, 1)

    badge_suara = "SUARA: ON" if suara_aktif else "SUARA: MUTE"
    warna_suara = (80, 230, 120) if suara_aktif else (120, 120, 140)
    cv2.putText(frame, badge_suara, (w - 120, 28),
                cv2.FONT_HERSHEY_SIMPLEX, 0.48, warna_suara, 2)

    # Kartu Indikator Langkah 1 & Langkah 2 (Kanan Atas)
    tahap = state_ui["tahap"]
    selesai = state_ui["selesai"]

    warna_s1 = (80, 235, 120) if (tahap == 2 or selesai) else (0, 210, 255)
    tanda_s1 = "[OK] 1. SISI DEPAN (Nama)" if (tahap == 2 or selesai) else "[>>] 1. SISI DEPAN (Nama)"

    if selesai:
        warna_s2 = (80, 235, 120) if state_ui["lolos"] else (110, 110, 255)
        tanda_s2 = "[OK] 2. BELAKANG (EXP)" if state_ui["lolos"] else "[!!] 2. BELAKANG (EXP)"
    elif tahap == 2:
        warna_s2 = (0, 210, 255)
        tanda_s2 = "[>>] 2. BELAKANG (EXP)"
    else:
        warna_s2 = (140, 150, 165)
        tanda_s2 = "[  ] 2. BELAKANG (EXP)"

    cv2.putText(frame, "ALUR PEMINDAIAN:", (w - 210, 69),
                cv2.FONT_HERSHEY_SIMPLEX, 0.41, (170, 190, 210), 1)
    cv2.putText(frame, tanda_s1, (w - 210, 88),
                cv2.FONT_HERSHEY_SIMPLEX, 0.42, warna_s1, 1)
    cv2.putText(frame, tanda_s2, (w - 210, 106),
                cv2.FONT_HERSHEY_SIMPLEX, 0.42, warna_s2, 1)

    # Viewfinder Siku Modern di Tengah
    mx, my = int(w * 0.10), int(h * 0.14)
    warna_vf = state_ui["warna"]
    gambar_siku_viewfinder(frame, mx, my, w - mx, h - 108, warna_vf, tebal=3, panjang=26)

    if selesai:
        teks_panduan_vf = "Selesai! Tekan [SPASI] atau [R] untuk memindai obat berikutnya"
    elif tahap == 2:
        teks_panduan_vf = "BALIK OBAT: Posisikan SISI BELAKANG (EXP & Komposisi) lalu tekan [SPASI]"
    else:
        teks_panduan_vf = "POSISI DEPAN: Arahkan NAMA OBAT ke bingkai lalu tekan [SPASI]"

    cv2.putText(frame, teks_panduan_vf, (mx + 6, my - 6),
                cv2.FONT_HERSHEY_SIMPLEX, 0.41, (230, 240, 250), 1)

    # Kartu Checklist 3 Pilar (Kiri Atas)
    cv2.putText(frame, "SPESIFIKASI FISIK:", (18, 69),
                cv2.FONT_HERSHEY_SIMPLEX, 0.42, (170, 190, 210), 1)

    y_item = 89
    for key_pilar in ("nama", "exp", "komposisi"):
        terpenuhi, teks_pilar = state_ui["checklist"][key_pilar]
        ikon = "[OK]" if terpenuhi else "[--]"
        warna_item = (80, 235, 120) if terpenuhi else (120, 140, 255)
        cv2.putText(frame, f"{ikon} {teks_pilar}", (18, y_item),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.42, warna_item, 1)
        y_item += 20

    # Progress Bar Skor Kelayakan (0 - 100%) dengan penanda ambang 88%
    skor = state_ui["skor"]
    bar_x, bar_y, bar_w, bar_h = 12, h - 90, w - 24, 16
    cv2.rectangle(frame, (bar_x, bar_y), (bar_x + bar_w, bar_y + bar_h), (45, 50, 60), -1)

    isi_w = int(bar_w * (max(0, min(100, skor)) / 100.0))
    if isi_w > 0:
        cv2.rectangle(frame, (bar_x, bar_y), (bar_x + isi_w, bar_y + bar_h), state_ui["warna"], -1)

    x_ambang = bar_x + int(bar_w * (AMBANG_KELAYAKAN / 100.0))
    cv2.line(frame, (x_ambang, bar_y - 3), (x_ambang, bar_y + bar_h + 3), (255, 255, 255), 2)
    cv2.putText(frame, f"SKOR KELAYAKAN: {skor}% (Min >{AMBANG_KELAYAKAN}%)", (bar_x + 6, bar_y + 13),
                cv2.FONT_HERSHEY_SIMPLEX, 0.42, (255, 255, 255), 1)

    # Strip Status Utama & Sub-Status
    cv2.rectangle(frame, (12, h - 68), (w - 12, h - 26), state_ui["warna"], -1)
    cv2.putText(frame, state_ui["banner"][:72], (18, h - 49),
                cv2.FONT_HERSHEY_SIMPLEX, 0.47, (255, 255, 255), 2)
    cv2.putText(frame, state_ui["sub_banner"][:84], (18, h - 32),
                cv2.FONT_HERSHEY_SIMPLEX, 0.40, (245, 245, 245), 1)

    # Panduan Tombol Bawah
    label_tombol_spasi = "[SPASI] Scan Belakang" if (tahap == 2 and not selesai) else "[SPASI] Scan Depan"
    cv2.putText(
        frame,
        f"{label_tombol_spasi}   |   [R] Ulang dari Depan   |   [M] Mute/Suara   |   [Q] Keluar",
        (12, h - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.42, (185, 195, 210), 1
    )


def state_awal():
    return {
        "tahap": 1,
        "selesai": False,
        "lolos": None,
        "skor": 0,
        "warna": (230, 180, 40),
        "banner": "LANGKAH 1/2 (SISI DEPAN) - Posisikan NAMA OBAT, lalu tekan [SPASI]",
        "sub_banner": "Setelah sisi depan dipindai, alat akan meminta Anda membalik kemasan obat.",
        "checklist": {
            "nama": (False, "NAMA (0/35%)"),
            "exp": (False, "EXP (0/35%)"),
            "komposisi": (False, "KOMPOSISI (0/30%)"),
        },
        "info_db": None,
        "teks_depan": ""
    }


# ==========================================
# 6. PIPELINE KAMERA REAL-TIME
# ==========================================
def deteksi_webcam(model_path=MODEL_PATH, camera_source=CAMERA_SOURCE):
    conn = init_db()
    api_siap = kredensial_siap()
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM obat")
    jumlah_obat_lokal = cursor.fetchone()[0]
    print(f"Database siap ({jumlah_obat_lokal} obat tersimpan) | Auto-Lookup API Kemenkes: {'AKTIF' if api_siap else 'OFF (isi .env)'}")

    print("Memuat model YOLO & RapidOCR...")
    model = YOLO(model_path)
    ocr_engine = RapidOCR()

    cap = buka_kamera(camera_source)
    if not cap.isOpened():
        print(f"Gagal membuka kamera '{camera_source}'.")
        print("- Cek nomor kamera dengan: python deteksi_obat_webcam.py --cek")
        conn.close()
        return

    state_ui = state_awal()
    frame_count = 0
    deteksi_terakhir = []
    suara_aktif = SUARA_AKTIF

    print(f"Kamera aktif ({camera_source}). Tekan [SPASI] pindai 2 sisi, [R] ulang, [M] mute, [Q] keluar.")
    ucapkan(
        "Sistem verifikasi obat dua sisi siap. Langkah pertama, arahkan sisi depan kemasan obat ke kamera lalu tekan spasi.",
        suara_aktif
    )

    while True:
        ret, frame = cap.read()
        if not ret:
            print("Gagal membaca frame dari kamera.")
            break

        frame_count += 1
        display_frame = frame.copy()

        if frame_count % SKIP_FRAME_YOLO == 0:
            results = model(frame, imgsz=UKURAN_INFERENSI_YOLO, conf=0.45, verbose=False)[0]
            deteksi_terakhir = []
            for box in results.boxes:
                cls_name = model.names[int(box.cls[0])]
                conf = float(box.conf[0])
                x1, y1, x2, y2 = map(int, box.xyxy[0])
                deteksi_terakhir.append((cls_name, conf, x1, y1, x2, y2))

        for cls_name, conf, x1, y1, x2, y2 in deteksi_terakhir:
            if cls_name == "person":
                warna_box = (80, 220, 100)
                label = f"Manusia ({conf:.2f})"
            else:
                warna_box = (255, 170, 40)
                label = f"{cls_name} ({conf:.2f})"

            cv2.rectangle(display_frame, (x1, y1), (x2, y2), warna_box, 2)
            cv2.putText(display_frame, label, (x1, max(y1 - 8, 55)),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.5, warna_box, 2)

        gambar_hud_ui(display_frame, state_ui, suara_aktif, api_siap=api_siap)
        cv2.imshow("MediScan AI - Verifikasi 2 Sisi Obat", display_frame)
        key = cv2.waitKey(1) & 0xFF

        if key == ord(' '):
            if state_ui["selesai"]:
                state_ui = state_awal()

            state_loading = state_ui.copy()
            state_loading["warna"] = (0, 190, 255)
            if state_ui["tahap"] == 1:
                state_loading["banner"] = "MEMINDAI SISI DEPAN (TAHAP 1/2)..."
                state_loading["sub_banner"] = "Membaca nama obat & mencocokkan katalog Kemenkes..."
            else:
                state_loading["banner"] = "MEMINDAI SISI BELAKANG (TAHAP 2/2)..."
                state_loading["sub_banner"] = "Membaca EXP Date & komposisi lalu memverifikasi kelayakan..."

            frame_loading = frame.copy()
            gambar_hud_ui(frame_loading, state_loading, suara_aktif, api_siap=api_siap)
            cv2.imshow("MediScan AI - Verifikasi 2 Sisi Obat", frame_loading)
            cv2.waitKey(1)

            if state_ui["tahap"] == 1:
                state_ui = proses_tahap_1_depan(frame, deteksi_terakhir, ocr_engine, conn, suara_aktif)
            else:
                state_ui = proses_tahap_2_belakang(
                    frame, deteksi_terakhir, ocr_engine, conn, state_ui["teks_depan"], suara_aktif
                )

        elif key == ord('r') or key == ord('R'):
            state_ui = state_awal()
            ucapkan("Diulang dari awal. Arahkan sisi depan kemasan obat lalu tekan spasi.", suara_aktif)

        elif key == ord('m') or key == ord('M'):
            suara_aktif = not suara_aktif
            if suara_aktif:
                ucapkan("Suara diaktifkan.", True)

        elif key == ord('q') or key == 27:
            break

    cap.release()
    cv2.destroyAllWindows()
    conn.close()


# ==========================================
# 7. SELF-TEST VERIFIKASI BERLAPIS 2 SISI (--uji)
# ==========================================
def jalankan_uji_verifikasi():
    """Menjalankan simulasi pengujian otomatis 2 sisi (Depan + Belakang) untuk 5 case."""
    conn = init_db(":memory:")
    kasus_uji = [
        (
            "Case 1: Lengkap 2 Sisi & Layak (Plantacid Forte)",
            "PLANTACID FORTE",
            "Komposisi Tiap tablet kunyah mengandung Aluminium Hydroxide 400 mg Magnesium Hydroxide 400 mg Simethicone 100 mg MFG 05/2025 EXP NOV 2027"
        ),
        (
            "Case 2: EXP Date di Belakang Tidak Terbaca",
            "PARACETAMOL 500mg",
            "Komposisi Tiap kaplet mengandung Paracetamol 500 mg"
        ),
        (
            "Case 3: Komposisi di Belakang Tidak Terbaca",
            "AMOXICILLIN 500mg",
            "EXP 10/2027"
        ),
        (
            "Case 4: Komposisi Parsial (Skor 85% <= 88%)",
            "ANTASIDA DOEN",
            "400 mg EXP DES 2027"
        ),
        (
            "Case 5: Lengkap 2 Sisi 100%, Tetapi Sudah Kadaluarsa",
            "PARACETAMOL 500mg",
            "Komposisi Paracetamol 500 mg EXP JAN 2024"
        ),
    ]

    print("\n=== HASIL SELF-TEST VERIFIKASI BERLAPIS 2 SISI ===")
    for judul, teks_depan, teks_belakang in kasus_uji:
        teks_gabungan = f"{teks_depan} {teks_belakang}"
        hasil = evaluasi_kelayakan_lengkap(
            teks_gabungan, conn, teks_belakang=teks_belakang, izinkan_api=False
        )
        print(f"\n{judul}")
        print(f"  1. Depan    : {teks_depan}")
        print(f"  2. Belakang : {teks_belakang}")
        print(f"  Skor Akhir  : {hasil['skor']}% | Lolos: {hasil['lolos']} | Sirine: {hasil['sirine']}")
        print(f"  Banner UI   : {hasil['banner']}")
    conn.close()


# ==========================================
# 8. ENTRY POINT
# ==========================================
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Verifikasi Kelayakan Obat 2 Sisi dengan YOLO11 + RapidOCR + API KFA Kemenkes")
    parser.add_argument("--source", default=None,
                        help="Nomor kamera (0,1,2) atau URL IP Webcam")
    parser.add_argument("--model", default=MODEL_PATH, help="Path model YOLO")
    parser.add_argument("--cek", action="store_true", help="Cek nomor kamera yang tersedia")
    parser.add_argument("--uji", action="store_true", help="Jalankan self-test 5 case verifikasi 2 sisi")
    parser.add_argument("--cek-api", action="store_true", help="Uji koneksi Client ID & Secret SATUSEHAT Kemenkes")
    parser.add_argument("--sync", default=None, help="Sinkronisasi obat tertentu dari API KFA Kemenkes (misal: --sync paracetamol)")
    parser.add_argument("--sync-umum", action="store_true", help="Sinkronisasi otomatis 15 jenis obat umum Indonesia dari API KFA Kemenkes")
    args = parser.parse_args()

    if args.cek:
        cek_daftar_kamera()
        sys.exit(0)

    if args.uji:
        jalankan_uji_verifikasi()
        sys.exit(0)

    if args.cek_api:
        cek_koneksi_api()
        sys.exit(0)

    if args.sync:
        conn_sync = init_db()
        sinkron_kata_kunci(conn_sync, args.sync, jumlah=50)
        conn_sync.close()
        sys.exit(0)

    if args.sync_umum:
        conn_sync = init_db()
        sinkron_obat_umum(conn_sync, jumlah_per_kata=25)
        conn_sync.close()
        sys.exit(0)

    sumber = args.source if args.source is not None else CAMERA_SOURCE
    deteksi_webcam(model_path=args.model, camera_source=sumber)
