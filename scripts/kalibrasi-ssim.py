# -*- coding: utf-8 -*-
"""
Menghitung SSIM hasil sapuan kualitas, lalu memilih pasangan kualitas Canvas dan
WebAssembly untuk tiap citra sebelum ukuran dan waktunya dibandingkan.

    python scripts/kalibrasi-ssim.py <folder hasil ekstrak zip>

Keluaran: peta kualitas (JSON) yang ditempelkan ke halaman /dashboard/riset, tabel
pasangan terpilih (CSV), dan kurva SSIM lengkap seluruh keluaran sapuan (CSV).

── Aturan pemilihan (Subbab 3.8 skripsi) ────────────────────────────────

Untuk setiap citra dicari seluruh pasangan kualitas bulat (q_canvas, q_wasm) yang
SSIM-nya TERUKUR pada sapuan berada di rentang [0,950; 0,960], lalu dipilih pasangan
dengan selisih SSIM terkecil. Yang dipakai adalah nilai yang benar-benar terukur,
bukan taksiran di antara dua titik, sehingga SSIM terpilih tidak pernah di bawah
ambang 0,950. Rentangnya dapat diubah dengan --bawah dan --atas.

Kenapa pasangan, bukan "kualitas terendah yang mencapai 0,950" per pendekatan:
kualitas hanya bilangan bulat, sehingga satu langkah kualitas dapat menggeser SSIM
beberapa perseribu. Aturan per pendekatan hanya menyamakan SSIM pada 10 dari 30
citra (0 dari 15 tangkapan layar), sedangkan aturan pasangan menyamakannya pada 30
dari 30.

Kenapa ada batas atas 0,960: tanpa batas atas, pencarian selisih terkecil melompat
ke SSIM sekitar 0,99 yang bertentangan dengan maksud ambang 0,95.

── Susunan folder masukan ───────────────────────────────────────────────

Folder masukan adalah hasil ekstrak zip dari halaman /dashboard/riset:

    asli/   nota-01.jpg, nota-02.png, ...
    canvas/ q01__nota-01.jpg, q02__nota-01.jpg, ...
    wasm/   q01__nota-01.jpg, q02__nota-01.jpg, ...

Nama berkas pada peta mengikuti nama berkas asli beserta ekstensinya (misalnya
nota-02.png), karena halaman mencocokkan peta dengan nama berkas yang dipilih.

── Kenapa kompresinya tidak dikerjakan skrip ini ────────────────────────

Yang dibandingkan penelitian adalah encoder JPEG bawaan peramban dan MozJPEG yang
berjalan sebagai WebAssembly di peramban yang sama. Pustaka Python memakai encoder
JPEG yang berbeda dari keduanya, sehingga kalibrasi di sini akan menentukan
parameter untuk encoder yang tidak pernah dipakai dalam pengukuran. Pembagian
tugasnya tegas: peramban yang mengompresi, skrip ini yang menilai.

── Kenapa SSIM dihitung dengan pengaturan tertentu ──────────────────────

structural_similarity dijalankan dengan gaussian_weights=True, sigma=1.5, dan
use_sample_covariance=False. Ketiganya menyesuaikan perhitungan dengan rumusan asli
Wang et al. (2004), yang menjadi rujukan penelitian ini. Pengaturan bawaan
scikit-image memakai jendela seragam 7x7 dan memberi angka yang berbeda.

SSIM dihitung pada kanal luminansi, yaitu citra diubah ke skala abu-abu lebih dahulu.
SSIM memang dirumuskan untuk citra satu kanal, dan untuk foto nota yang isinya teks
hitam di atas kertas, luminansi yang menentukan keterbacaan. Pemeriksaan pada tiga
kanal warna (kolom ssimRgb) tersedia lewat --rgb, tetapi menambah waktu hitung
sekitar tiga kali lipat.

Perhitungan dibagi ke beberapa proses (--pekerja, bawaan 6), satu berkas per tugas. Tiap
proses memuat citra beresolusi penuh, jadi turunkan --pekerja bila memori terbatas.

── Mode lama (rancangan awal, tidak dipakai penelitian) ─────────────────

--titik menyamakan WebAssembly dengan SSIM yang dihasilkan Canvas pada satu kualitas
tetap, dan --target mencari kualitas terendah yang mencapai satu ambang. Keduanya
dipertahankan hanya agar kode lama tetap dapat dijalankan.
"""

import argparse
import csv
import json
import os
import re
import sys
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path

import numpy as np
from PIL import Image, ImageOps
from skimage.metrics import structural_similarity

PENDEKATAN = ["canvas", "wasm"]
BAWAH = 0.950
ATAS = 0.960
# batang nama -> nama berkas asli (dengan ekstensi), diisi main() dari folder asli/
NAMA_BERKAS: dict[str, str] = {}
POLA = re.compile(r"^q(\d+)__(.+)\.jpg$", re.IGNORECASE)


def muat_abu(path: Path) -> np.ndarray:
    """
    Membaca citra sebagai matriks luminansi 8 bit.

    Tag orientasi EXIF diterapkan, sama seperti peramban saat membaca berkas
    untuk dikompres. Foto potret dari kamera telepon genggam biasanya
    tersimpan lanskap dengan tag orientasi, sedangkan hasil kompresinya sudah
    berdimensi potret. Tanpa langkah ini, pasangan asli dan hasil berbeda
    dimensi dan SSIM tidak dapat dihitung.
    """
    with Image.open(path) as im:
        return np.asarray(ImageOps.exif_transpose(im).convert("L"), dtype=np.uint8)


def muat_warna(path: Path) -> np.ndarray:
    with Image.open(path) as im:
        return np.asarray(ImageOps.exif_transpose(im).convert("RGB"), dtype=np.uint8)


def hitung_ssim(acuan: np.ndarray, uji: np.ndarray, kanal_warna: bool = False) -> float:
    if acuan.shape != uji.shape:
        raise ValueError(
            f"dimensi berbeda: acuan {acuan.shape} lawan hasil {uji.shape}. "
            "Pastikan pendekatan kompresinya tidak mengubah ukuran citra."
        )
    return float(
        structural_similarity(
            acuan,
            uji,
            data_range=255,
            gaussian_weights=True,
            sigma=1.5,
            use_sample_covariance=False,
            **({"channel_axis": -1} if kanal_warna else {}),
        )
    )


def kualitas_untuk_target(titik: list[tuple[int, float]], target: float) -> int | None:
    """
    Kualitas terendah yang SSIM-nya mencapai target.

    Titik sapuan berjarak beberapa angka, jadi nilai tepatnya berada di
    antara dua titik. Nilai itu ditaksir dengan interpolasi lurus lalu
    dibulatkan ke atas, karena membulatkan ke bawah berarti menerima citra
    yang SSIM-nya di bawah ambang.
    """
    urut = sorted(titik)
    for (q0, s0), (q1, s1) in zip(urut, urut[1:]):
        if s0 < target <= s1:
            if s1 == s0:
                return q1
            bagian = (target - s0) / (s1 - s0)
            return int(np.ceil(q0 + bagian * (q1 - q0)))
    if urut and urut[0][1] >= target:
        return urut[0][0]
    return None


def ssim_pada_kualitas(titik: list[tuple[int, float]], q: int) -> float | None:
    """SSIM pada satu tingkat kualitas, ditaksir kalau tidak persis ada."""
    urut = sorted(titik)
    for qq, ss in urut:
        if qq == q:
            return ss
    for (q0, s0), (q1, s1) in zip(urut, urut[1:]):
        if q0 < q < q1:
            return s0 + (q - q0) / (q1 - q0) * (s1 - s0)
    return None


def cocokkan_per_citra(arg, acuan, kurva) -> int:
    """
    Menyetarakan kedua pendekatan per citra pada titik kerja tertentu.

    Canvas dijalankan pada kualitas tetap, SSIM yang dihasilkannya dibaca
    untuk citra itu, lalu dicari kualitas WebAssembly yang menghasilkan SSIM
    yang sama. Ambangnya dengan demikian tidak ditetapkan siapa pun,
    melainkan diturunkan dari pendekatan pembandingnya sendiri.
    """
    titik_kerja = [int(x) for x in str(arg.titik).split(",") if x.strip()]

    for tk in titik_kerja:
        peta: dict[str, dict[str, int]] = {p: {} for p in PENDEKATAN}
        gagal: list[str] = []

        print(f"\n{'='*66}")
        print(f"Titik kerja Canvas kualitas {tk}")
        print(f"{'='*66}")
        print(f"{'berkas':<22} {'SSIM Canvas':>12} {'q wasm':>8} {'SSIM wasm':>11}")
        print("-" * 66)

        for nama in sorted(acuan):
            s_canvas = ssim_pada_kualitas(kurva["canvas"].get(nama, []), tk)
            if s_canvas is None:
                gagal.append(f"{nama}: kualitas {tk} di luar rentang sapuan Canvas")
                continue

            q_wasm = kualitas_untuk_target(kurva["wasm"].get(nama, []), s_canvas)
            if q_wasm is None:
                gagal.append(
                    f"{nama}: WebAssembly tidak mencapai SSIM {s_canvas:.4f} "
                    "pada rentang sapuan"
                )
                print(f"{nama:<22} {s_canvas:>12.4f} {'tidak':>8} {'-':>11}")
                continue

            s_wasm = ssim_pada_kualitas(kurva["wasm"][nama], q_wasm) or 0.0
            peta["canvas"][NAMA_BERKAS.get(nama, f"{nama}.jpg")] = tk
            peta["wasm"][NAMA_BERKAS.get(nama, f"{nama}.jpg")] = q_wasm
            print(f"{nama:<22} {s_canvas:>12.4f} {q_wasm:>8} {s_wasm:>11.4f}")

        keluar = arg.peta.with_name(f"{arg.peta.stem}-t{tk}{arg.peta.suffix}")
        keluar.write_text(json.dumps(peta, indent=2), encoding="utf-8")
        print(f"\nPeta ditulis ke {keluar}")

        for g in gagal:
            print(f"  perhatian: {g}", file=sys.stderr)

    print("\nJalankan pengukuran sekali untuk tiap peta, dan tuliskan titik")
    print("kerjanya pada kolom Titik kerja di halaman riset supaya terekam")
    print("di CSV hasil pengukuran.")
    return 0


_CACHE_ACUAN: dict[str, np.ndarray] = {}


def _nilai_berkas(tugas):
    """Satu tugas: SSIM satu keluaran terhadap citra aslinya (dijalankan di proses anak)."""
    asli, uji, dengan_rgb = tugas
    if asli not in _CACHE_ACUAN:
        _CACHE_ACUAN.clear()
        _CACHE_ACUAN[asli] = muat_abu(Path(asli))
    luma = hitung_ssim(_CACHE_ACUAN[asli], muat_abu(Path(uji)))
    rgb = float("nan")
    if dengan_rgb:
        rgb = hitung_ssim(muat_warna(Path(asli)), muat_warna(Path(uji)), kanal_warna=True)
    return luma, rgb


def pilih_pasangan(kurva_canvas, kurva_wasm, bawah: float, atas: float):
    """
    Pasangan (q_canvas, q_wasm) dengan kedua SSIM di [bawah, atas] dan selisih terkecil.
    kurva_*: {kualitas: ssim}. Mengembalikan (selisih, q_canvas, q_wasm) atau None.
    """
    kandidat = [
        (abs(sc - sw), qc, qw)
        for qc, sc in kurva_canvas.items() if bawah <= sc <= atas
        for qw, sw in kurva_wasm.items() if bawah <= sw <= atas
    ]
    return min(kandidat) if kandidat else None


def mode_pasangan(arg, acuan, ukuran, kurva_ssim) -> int:
    """Aturan pasangan (Subbab 3.8): satu pasangan kualitas per citra."""
    peta: dict[str, dict[str, int]] = {p: {} for p in PENDEKATAN}
    baris = []
    gagal: list[str] = []

    print(f"Pasangan kualitas dengan SSIM di rentang {arg.bawah:.3f} sampai {arg.atas:.3f}, selisih terkecil:\n")
    print(f"{'berkas':<28} {'q canvas':>8} {'SSIM':>8} {'q wasm':>8} {'SSIM':>8} {'selisih':>9}")
    print("-" * 74)

    for nama in sorted(acuan):
        c = kurva_ssim.get((nama, "canvas"), {})
        w = kurva_ssim.get((nama, "wasm"), {})
        hasil = pilih_pasangan(c, w, arg.bawah, arg.atas)
        if hasil is None:
            gagal.append(nama)
            print(f"{NAMA_BERKAS.get(nama, nama):<28} {'tidak ada pasangan':>44}")
            continue
        selisih, qc, qw = hasil
        berkas = NAMA_BERKAS.get(nama, f"{nama}.jpg")
        peta["canvas"][berkas], peta["wasm"][berkas] = qc, qw
        baris.append({
            "berkas": berkas, "q_canvas": qc, "ssim_canvas": f"{c[qc]:.6f}", "byte_canvas": ukuran[(nama, "canvas", qc)],
            "q_wasm": qw, "ssim_wasm": f"{w[qw]:.6f}", "byte_wasm": ukuran[(nama, "wasm", qw)],
            "selisih_ssim": f"{selisih:.6f}",
        })
        print(f"{berkas:<28} {qc:>8} {c[qc]:>8.4f} {qw:>8} {w[qw]:>8.4f} {selisih:>9.4f}")

    arg.peta.write_text(json.dumps(peta, indent=2), encoding="utf-8")
    kolom = ["berkas", "q_canvas", "ssim_canvas", "byte_canvas", "q_wasm", "ssim_wasm", "byte_wasm", "selisih_ssim"]
    with arg.pilihan.open("w", encoding="utf-8", newline="") as f:
        pen = csv.DictWriter(f, fieldnames=kolom)
        pen.writeheader()
        pen.writerows(baris)

    print(f"\nPeta kualitas ditulis ke {arg.peta}; tabel pasangan ke {arg.pilihan}.")
    print("Tempelkan isi peta ke kolom Peta kualitas pada halaman /dashboard/riset.")
    if gagal:
        print("\nTidak ada pasangan pada rentang itu untuk:", file=sys.stderr)
        for g in gagal:
            print(f"  {g}", file=sys.stderr)
        print("Periksa rentang sapuan (kualitas 1 sampai 95) atau lebarkan --bawah dan --atas.", file=sys.stderr)
    return 0


def mode_target(arg, acuan, kurva) -> int:
    """Mode lama: kualitas terendah yang mencapai satu ambang, per pendekatan."""
    peta: dict[str, dict[str, int]] = {p: {} for p in PENDEKATAN}
    gagal: list[str] = []

    print(f"Kualitas yang dibutuhkan untuk mencapai SSIM {arg.target}:\n")
    print(f"{'berkas':<28} {'canvas':>8} {'wasm':>8}")
    print("-" * 46)

    for nama in sorted(acuan):
        kolom = []
        for pdk in PENDEKATAN:
            q = kualitas_untuk_target(kurva[pdk].get(nama, []), arg.target)
            if q is None:
                kolom.append("  tidak")
                gagal.append(f"{nama} pada {pdk}")
            else:
                peta[pdk][NAMA_BERKAS.get(nama, f"{nama}.jpg")] = q
                kolom.append(f"{q:>8}")
        print(f"{nama:<28} {kolom[0]} {kolom[1]}")

    arg.peta.write_text(json.dumps(peta, indent=2), encoding="utf-8")
    print(f"\nPeta kualitas ditulis ke {arg.peta}.")
    print("Tempelkan isinya ke kolom Peta kualitas pada halaman /dashboard/riset.")

    if gagal:
        print("\nAmbang tidak tercapai pada rentang sapuan untuk:", file=sys.stderr)
        for g in gagal:
            print(f"  {g}", file=sys.stderr)
        print("Perluas rentang kualitasnya, lalu jalankan sapuan ulang.", file=sys.stderr)

    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("folder", type=Path, help="folder hasil ekstrak zip kalibrasi")
    p.add_argument("--bawah", type=float, default=BAWAH, help="batas bawah SSIM pasangan (bawaan 0,950)")
    p.add_argument("--atas", type=float, default=ATAS, help="batas atas SSIM pasangan (bawaan 0,960)")
    p.add_argument("--pekerja", type=int, default=max(1, min(6, (os.cpu_count() or 2) - 2)),
                   help="jumlah proses paralel (bawaan 6; kurangi bila memori tidak cukup)")
    p.add_argument("--rgb", action="store_true",
                   help="hitung juga SSIM tiga kanal warna (kolom ssimRgb); menambah waktu hitung")
    p.add_argument("--titik", type=str, default=None, help="mode lama: titik kerja Canvas, misalnya 30,50,70")
    p.add_argument("--target", type=float, default=None, help="mode lama: ambang SSIM tunggal")
    p.add_argument("--metrik", choices=["luma", "rgb"], default="luma",
                   help="metrik untuk mode lama; rgb otomatis menyalakan --rgb")
    p.add_argument("--csv", type=Path, default=Path("kalibrasi-ssim.csv"), help="kurva SSIM seluruh keluaran")
    p.add_argument("--peta", type=Path, default=Path("peta-kualitas.json"))
    p.add_argument("--pilihan", type=Path, default=Path("pilihan-pasangan.csv"), help="tabel pasangan terpilih")
    arg = p.parse_args()
    dengan_rgb = arg.rgb or arg.metrik == "rgb"

    folder_asli = arg.folder / "asli"
    if not folder_asli.is_dir():
        print(f"Folder {folder_asli} tidak ada. Sudah diekstrak zipnya?", file=sys.stderr)
        return 1

    asli: dict[str, Path] = {}
    for berkas in sorted(folder_asli.iterdir()):
        if berkas.is_file():
            asli[berkas.stem] = berkas
            NAMA_BERKAS[berkas.stem] = berkas.name
    if not asli:
        print("Tidak ada citra di folder asli.", file=sys.stderr)
        return 1
    acuan = dict.fromkeys(asli)  # hanya daftar nama; citranya dimuat di proses anak
    print(f"{len(asli)} citra acuan.\n")

    tugas, label = [], []
    for pendekatan in PENDEKATAN:
        folder = arg.folder / pendekatan
        if not folder.is_dir():
            print(f"Lewat: folder {folder} tidak ada.", file=sys.stderr)
            continue
        for berkas in sorted(folder.iterdir()):
            cocok = POLA.match(berkas.name)
            if not cocok:
                continue
            batang = cocok.group(2)
            if batang not in asli:
                print(f"Lewat: {berkas.name} tidak punya citra acuan.", file=sys.stderr)
                continue
            tugas.append((str(asli[batang]), str(berkas), dengan_rgb))
            label.append((batang, pendekatan, int(cocok.group(1)), berkas.stat().st_size))

    if not tugas:
        print("Tidak ada hasil kompresi yang bisa dinilai.", file=sys.stderr)
        return 1

    # Tugas diurutkan per citra, sehingga satu proses memakai ulang citra acuannya.
    urut = sorted(range(len(tugas)), key=lambda i: tugas[i][0])
    print(f"Menghitung SSIM {len(tugas)} keluaran dengan {arg.pekerja} proses ...", flush=True)
    nilai = [None] * len(tugas)
    try:
        with ProcessPoolExecutor(max_workers=arg.pekerja) as ex:
            for k, hasil in zip(urut, ex.map(_nilai_berkas, [tugas[i] for i in urut], chunksize=4)):
                nilai[k] = hasil
    except BrokenProcessPool:
        # Biasanya karena memori habis: tiap proses memuat citra beresolusi penuh.
        print(f"Proses hitung berhenti mendadak, kemungkinan memori tidak cukup. "
              f"Ulangi dengan --pekerja lebih kecil dari {arg.pekerja}.", file=sys.stderr)
        return 1

    baris = []
    kurva: dict[str, dict[str, list[tuple[int, float]]]] = {p: {} for p in PENDEKATAN}
    kurva_ssim: dict[tuple[str, str], dict[int, float]] = {}
    ukuran: dict[tuple[str, str, int], int] = {}
    for (batang, pendekatan, q, uk), (luma, rgb) in zip(label, nilai):
        luma = round(luma, 6)
        baris.append((batang, pendekatan, q, luma, rgb, uk))
        dipakai = rgb if arg.metrik == "rgb" else luma
        kurva[pendekatan].setdefault(batang, []).append((q, dipakai))
        kurva_ssim.setdefault((batang, pendekatan), {})[q] = luma
        ukuran[(batang, pendekatan, q)] = uk

    with arg.csv.open("w", encoding="utf-8", newline="") as f:
        f.write("berkas,pendekatan,kualitas,ssimLuma,ssimRgb,ukuranByte\n")
        for b, pdk, q, sl, sr, uk in sorted(baris):
            f.write(f"{b},{pdk},{q},{sl:.5f},{'' if sr != sr else f'{sr:.5f}'},{uk}\n")
    print(f"Kurva lengkap ditulis ke {arg.csv} ({len(baris)} baris).\n")

    if arg.titik:
        return cocokkan_per_citra(arg, acuan, kurva)
    if arg.target is not None:
        return mode_target(arg, acuan, kurva)
    return mode_pasangan(arg, acuan, ukuran, kurva_ssim)


if __name__ == "__main__":
    raise SystemExit(main())
