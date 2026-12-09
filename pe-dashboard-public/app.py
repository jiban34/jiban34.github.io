#!/usr/bin/env python3
"""PE Dashboard Public -- Tuban Energy Digital Plant (versi PUBLIC).

SAMA dengan dashboard PE di server plant (tampilan + rute sama),
tapi data dibaca dari Supabase (cloud DB) via REST API, BUKAN dari
SQLite lokal server plant. Deploy ke Vercel (serverless Flask).

Halaman (semua terbuka tanpa login, read-only terhadap data):
    /                  Overview (KPI equipment Run + grafik + donut + gauge)
    /seec              SEEC per interval (1/6/12 jam, 1 hari)
    /stec              STEC (angka persis Power BI, dari Supabase)
    /stock /tsr /cleaning-inlet
                       Menu baru (user 29 Nov 2026) -- masih Coming Soon,
                       halaman placeholder under maintenance.

Sumber data (read-only, via Supabase REST API + anon key):
  - seec_daily / seec_hourly (SEEC harian + per jam)
  - prod_daily / prod_hourly (produksi agregat per section)
  - stec_daily (STEC: angka persis Power BI COP_rev1)
  Data di-sync per jam dari server plant oleh sync_to_supabase.py.

TANPA LOGIN: dashboard ini public untuk siapa saja (keputusan user
29 Nov 2026). HANYA dashboard PE yang public -- bot WA tetap private.

Env yang dibutuhkan (Vercel -> Environment Variables):
  SUPABASE_URL       (mis. https://xxx.supabase.co)
  SUPABASE_ANON_KEY  (anon/public key -- hanya baca)
"""

import argparse
import datetime
import os
import re
import sys
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, render_template, request

import cloud_data

APP_DIR = os.path.dirname(os.path.abspath(__file__))
app = Flask(__name__, template_folder=os.path.join(APP_DIR, "templates"),
            static_folder=os.path.join(APP_DIR, "static"))

# ------------------------------------------------------------------ helpers
def _parse_date(s, default):
    try:
        return datetime.datetime.strptime(
            (s or "").strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return default


def _fmt_day(d):
    return d.strftime("%d-%m-%Y")


def _equip_key(name):
    """Nama section/unit -> (jenis, nomor) kanonis.

    Menangani dua penamaan di server: 'KILN 2'/'Kiln 2' -> ('kiln', 2);
    'RM 2'/'Raw Mill 2' -> ('rm', 2); 'COAL MILL 2'/'Coal Mill 2' ->
    ('cm', 2); 'FM 1'/'Finish Mill 1' -> ('fm', 1); 'Limestone 2' ->
    ('limestone', 2); 'Clay 2' -> ('clay', 2); 'NCM'/'Atox' ->
    ('ncm', None). Nama tak dikenal -> None.
    """
    n = (name or "").upper().strip()
    if "KILN" in n:
        kind = "kiln"
    elif n.startswith("RM") or "RAW MILL" in n:
        kind = "rm"
    elif "COAL MILL" in n:
        kind = "cm"
    elif "FINISH MILL" in n or re.search(r"\bFM\b", n):
        kind = "fm"
    elif "LIMESTONE" in n:
        kind = "limestone"
    elif "CLAY" in n:
        kind = "clay"
    elif "NCM" in n or "ATOX" in n:
        kind = "ncm"
    else:
        return None
    m = re.search(r"(\d+)\s*$", n)
    num = int(m.group(1)) if m else None
    return (kind, num)


def _equip_display(name):
    """Nama section/unit -> nama tampil ('KILN 2' -> 'Kiln 2',
    'RM 2' -> 'Raw Mill 2', 'FM 1' -> 'Finish Mill 1')."""
    k = _equip_key(name)
    if not k:
        return (name or "").strip()
    kind, num = k
    base = {"kiln": "Kiln", "rm": "Raw Mill", "cm": "Coal Mill",
            "fm": "Finish Mill", "limestone": "Limestone",
            "clay": "Clay", "ncm": "NCM"}.get(kind, kind)
    return "%s %d" % (base, num) if num is not None else base


def _section_to_seec_unit(section):
    """Nama section prod_data -> unit SEEC ('KILN 2'/'Kiln 2' -> 'Kiln 2',
    'RM 2'/'Raw Mill 2' -> 'RM 2', 'COAL MILL 2' -> 'CM 2',
    'FM 1'/'Finish Mill 1' -> 'FM 1'). Dipakai untuk skala gauge product."""
    k = _equip_key(section)
    if not k:
        return (section or "").strip()
    kind, num = k
    short = {"kiln": "Kiln", "rm": "RM", "cm": "CM", "fm": "FM",
             "limestone": "Limestone", "clay": "Clay",
             "ncm": "NCM"}.get(kind)
    if short is None:
        return (section or "").strip()
    return "%s %d" % (short, num) if num is not None else short


def _short_section(name):
    """Nama section panjang -> nama pendek kartu equipment.

    "Raw Mill 1" -> "RM 1", "Coal Mill 1" -> "CM 1",
    "Finish Mill 1" -> "FM 1", "Kiln 1" -> "Kiln 1",
    "New Coal Mill"/"NCM"/"Atox" -> "NCM". Dipakai untuk
    mencocokkan gauge produksi (nama section) dengan baris SEEC
    (nama unit pendek) di kartu per equipment.
    """
    n = (name or "").strip()
    u = n.upper()
    m = re.search(r"(\d+)\s*$", u)
    num = m.group(1) if m else ""
    if "RAW" in u:
        return ("RM %s" % num) if num else n
    if "FINISH" in u or re.search(r"\bFM\b", u):
        return ("FM %s" % num) if num else n
    if "KILN" in u:
        return ("Kiln %s" % num) if num else n
    if "NCM" in u or "NEW COAL" in u or "ATOX" in u:
        return "NCM"
    if "COAL" in u:
        return ("CM %s" % num) if num else n
    return n


TAB_LABEL = {"tuban1": "Tuban 1", "tuban2": "Tuban 2", "tuban3": "Tuban 3", "tuban4": "Tuban 4"}


# ------------------------------------------------------------------ rute
@app.route("/")
def overview_page():
    today = datetime.date.today()
    tanggal = _parse_date(request.args.get("tanggal", ""), today)
    ds = tanggal.strftime("%Y-%m-%d")
    # Tab per Tuban (user 27 Nov 2026): overview TIDAK ditotal lagi,
    # isinya per Tuban yang dipilih. Default Tuban 1.
    tab = (request.args.get("tab", "") or "").strip().lower()
    if tab not in ("tuban1", "tuban2"):
        tab = "tuban1"
    tab_label = TAB_LABEL[tab]

    # SEEC hari itu (kartu per unit, hari terbaru = tanggal itu) dan
    # Produksi hari itu (gauge per section + per jam) -- hanya
    # section Tuban yang dipilih. Keduanya independen, jadi diambil
    # PARALEL (2 thread) supaya total tunggu = yang paling lama,
    # bukan jumlah keduanya. need_first=False: query tanggal-terawal
    # (untuk note "tersedia sejak") tidak dipakai di Overview, jadi
    # dilewati -- hemat 2 round-trip ke Supabase per load.
    seec = None
    seec_err = None
    prod = None
    prod_err = None
    with ThreadPoolExecutor(max_workers=2) as ex:
        f_seec = ex.submit(cloud_data.load_seec, ds, ds,
                           need_first=False)
        f_prod = ex.submit(cloud_data.load_product, ds, ds, tuban=tab,
                           need_first=False)
        try:
            seec = f_seec.result()
            if not seec.get("ok"):
                seec_err = seec.get("error")
        except Exception as e:
            seec_err = "Gagal membaca history SEEC: %s" % e
        try:
            prod = f_prod.result()
            if not prod.get("ok"):
                prod_err = prod.get("error")
        except Exception as e:
            prod_err = "Gagal membaca history produksi: %s" % e

    # Jam sync terakhir (dari sync_meta) -- tampil di bawah tab,
    # sama seperti /seec dan /stec. Yang terbaru dari seec_daily /
    # prod_daily (sync menulis keduanya berurutan, bisa beda menit
    # bila sync melewati batas menit). Panggilan ke-2 ini cache-hit
    # (load_seec sudah baca sync_meta), jadi tanpa HTTP tambahan.
    _st = cloud_data._sync_times()
    _times = [_st[k] for k in ("seec_daily", "prod_daily") if k in _st]
    diperbarui = cloud_data._fmt_sync(max(_times)) if _times else ""

    # Baris unit Tuban yang dipilih (untuk tabel detail + ranking SEEC).
    unit_rows = []
    if seec and seec.get("ok") and seec.get("cards"):
        grp = next((g for g in seec["cards"]
                    if g["group"] == tab_label), None)
        if grp is not None:
            unit_rows = grp["rows"]
    # --- Ranking SEEC (user 29 Nov 2026): ganti gauge FM ---
    # Ranking = Realisasi RKAP = SEEC aktual / Target RKAP * 100%.
    # Urut dari realisasi TERKECIL (paling hemat relatif thd target).
    # Hanya unit yang jalan + punya SEEC + punya target RKAP.
    # CM 1 / CM 2 / NCM tidak punya SEEC di Power BI (hanya KWH) ->
    # TIDAK masuk ranking (user 29 Nov 2026).
    seec_ranking = []
    if unit_rows:
        _ranked = [r for r in unit_rows
                   if r.get("running") and r.get("seec") is not None
                   and r.get("realisasi") is not None
                   and r["unit"] not in ("CM 1", "CM 2", "NCM")]
        _ranked.sort(key=lambda r: r["realisasi"])
        seec_ranking = [{"rank": i + 1, "unit": r["unit"],
                         "seec": r["seec"],
                         "rkap": r.get("rkap"),
                         "realisasi": r.get("realisasi"),
                         "selisih": r.get("selisih"),
                         "product": r.get("product"),
                         "kwh": r.get("kwh")}
                        for i, r in enumerate(_ranked)]
    # Donut Komposisi Produksi DIHAPUS (user 29 Nov 2026).

    # --- Kartu KPI equipment (user 29 Nov 2026) ---
    # Product Plant dihapus; status equipment pindah ke Overview.
    # SEMUA equipment tampil (Run + Off). Yang Off ditulis "Off"
    # + garis merah (kpi-off). Tiap kartu: nama equipment + status +
    # Product Today (besar) + Product Lastday.
    # Sumber = gauge PRODUCT di prod (today + kemarin).
    # (Gauge product SVG dihapus -- diganti kartu KPI.)
    equip_cards = []
    if prod and prod.get("ok") and prod.get("gauges"):
        _RANK = {"rm": 0, "kiln": 1, "cm": 2, "fm": 3,
                 "limestone": 4, "clay": 5, "ncm": 6}
        _cards = []
        for g in prod["gauges"]:
            prow = next((r for r in g["rows"]
                         if r["kind"] == "PRODUCT"), None)
            if prow is None:
                continue
            key = _equip_key(g["section"])
            rank = (_RANK.get(key[0], 99), key[1] or 0) \
                if key is not None else (99, 0)
            _cards.append((rank, {
                "section": g["section"],
                "display": _equip_display(g["section"]),
                "running": bool(g.get("running")),
                "today": prow.get("total"),
                "kemarin": prow.get("kemarin"),
            }))
        _cards.sort(key=lambda item: item[0])
        equip_cards = [c for _, c in _cards]

    hourly_chart = (prod or {}).get("hourly", {}).get("chart") \
        if prod else None

    return render_template(
        "overview.html",
        tanggal_s=ds, tanggal_lbl=_fmt_day(tanggal),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
        tab=tab, tab_label=tab_label,
        diperbarui=diperbarui,
        equip_cards=equip_cards,
        seec_ranking=seec_ranking,
        hourly_chart=hourly_chart,
        hourly_date=_fmt_day((prod or {}).get("hourly", {}).get("date", tanggal))
        if prod else _fmt_day(tanggal),
        seec_err=seec_err, prod_err=prod_err,
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/seec")
def seec_page():
    # Tab per plant (user 29 Nov 2026): satu plant per tab.
    # Default Tuban 2 (kiln jalan; Tuban 1 stop sepanjang 2026).
    # Tuban 3 & 4 ditambah update218 (6 Des 2026).
    tab = (request.args.get("tab", "") or "").strip().lower()
    if tab not in ("tuban1", "tuban2", "tuban3", "tuban4"):
        tab = "tuban2"
    tab_label = TAB_LABEL[tab]
    tab_units = dict(cloud_data.GROUPS)[tab_label]
    data = cloud_data.load_seec(request.args.get("dari", ""),
                               request.args.get("sampai", ""))
    jam_data = cloud_data.load_seec_hourly(
        request.args.get("dari", ""),
        request.args.get("sampai", ""),
        request.args.get("interval", "1"),
        request.args.get("hal", "1"))
    today = datetime.date.today()
    # Kartu ikut interval (user 1 Des 2026): interval < 24 jam ->
    # kartu = blok jam terbaru (per jam); interval 1 hari -> harian.
    jam_interval = jam_data.get("interval", 1)
    cards = [g for g in data.get("cards", [])
             if g["group"] == tab_label]
    cards_lbl = cloud_data._fmt_day(data["latest"]) \
        if data.get("latest") else ""
    if jam_interval < 24 and jam_data.get("ok") \
            and jam_data.get("latest_block"):
        cards = [g for g in cloud_data.build_seec_cards(
                     jam_data["latest_block"])
                 if g["group"] == tab_label]
        cards_lbl = ((jam_data.get("latest_blok_lbl") or {})
                     .get(tab_label) or cards_lbl)

    # Rekap SEEC harian (user 1 Des 2026): SEEC per tanggal, per unit
    # (rekap bulanan saat rentang 30 hari). Hanya unit ber-SEEC.
    recap_units = [u for u in tab_units if u not in cloud_data.NO_SEEC]
    _recap = {}
    for row in data.get("table", []):
        if row["unit"] not in tab_units:
            continue
        _recap.setdefault(row["tanggal_s"], {})[row["unit"]] = \
            row.get("seec")
    daily_recap = []
    for ds in sorted(_recap.keys(), reverse=True):
        _d = datetime.datetime.strptime(ds, "%Y-%m-%d").date()
        daily_recap.append({
            "tanggal_s": ds,
            "tanggal_lbl": cloud_data._fmt_day(_d),
            "per_unit": _recap[ds],
        })

    return render_template(
        "seec.html",
        ok=data.get("ok", False),
        error=data.get("error"),
        note=data.get("note"),
        dari_s=data.get("dari_s", ""),
        sampai_s=data.get("sampai_s", ""),
        dari_lbl=cloud_data._fmt_day(data["dari"]) if data.get("dari") else "",
        sampai_lbl=cloud_data._fmt_day(data["sampai"])
        if data.get("sampai") else "",
        latest_lbl=cloud_data._fmt_day(data["latest"])
        if data.get("latest") else "",
        diperbarui=data.get("diperbarui", ""),
        clamped=data.get("clamped", False),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1))
        .strftime("%Y-%m-%d"),
        dari7_s=(today - datetime.timedelta(days=6))
        .strftime("%Y-%m-%d"),
        dari30_s=(today - datetime.timedelta(days=30))
        .strftime("%Y-%m-%d"),
        tab=tab, tab_label=tab_label,
        cards=cards,
        cards_lbl=cards_lbl,
        daily_recap=daily_recap,
        recap_units=recap_units,
        jam_ok=jam_data.get("ok", False),
        jam_error=jam_data.get("error"),
        jam_note=jam_data.get("note"),
        jam_dari_s=jam_data.get("dari_s", ""),
        jam_sampai_s=jam_data.get("sampai_s", ""),
        jam_dari_lbl=jam_data.get("dari_lbl", ""),
        jam_sampai_lbl=jam_data.get("sampai_lbl", ""),
        jam_interval=jam_data.get("interval", 1),
        jam_interval_lbl=jam_data.get("interval_lbl", "1 Jam"),
        jam_seec_charts=[ch for ch in jam_data.get("seec_charts", [])
                         if tab_label in ch.get("title", "")],
        jam_kwh_charts=[ch for ch in jam_data.get("kwh_charts", [])
                        if tab_label in ch.get("title", "")],
        jam_table=[row for row in jam_data.get("table", [])
                   if row["unit"] in tab_units],
        jam_page=jam_data.get("page", 1),
        jam_pages=jam_data.get("pages", 0),
        jam_blok_lbl=jam_data.get("blok_lbl", ""),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/stec")
def stec_page():
    # v6 (29 Nov 2026): halaman STEC sendiri. Data = angka persis
    # Power BI COP_rev1 dari cloud_data.json (di-upload manual),
    # bukan hitung ulang -- supaya hasilnya sama persis dengan PBI.
    data = cloud_data.load_stec(request.args.get("dari", ""),
                               request.args.get("sampai", ""))
    # Tab per plant (user 29 Nov 2026): satu plant per tab.
    # Default Tuban 2 (kiln jalan; Tuban 1 stop sepanjang 2026).
    tab = (request.args.get("tab", "") or "").strip().lower()
    if tab not in ("tuban1", "tuban2", "tuban3", "tuban4"):
        tab = "tuban2"
    tab_label = TAB_LABEL[tab]
    latest = data.get("latest")
    return render_template(
        "stec.html",
        ok=data.get("ok", False),
        error=data.get("error"),
        note=data.get("note"),
        dari_s=data.get("dari_s", ""),
        sampai_s=data.get("sampai_s", ""),
        dari_lbl=data.get("dari_lbl", ""),
        sampai_lbl=data.get("sampai_lbl", ""),
        latest_s=data.get("latest_s", ""),
        latest_lbl=data.get("latest_lbl", ""),
        dari7_s=data.get("dari7_s", ""),
        dari30_s=data.get("dari30_s", ""),
        sumber=data.get("sumber", ""),
        diperbarui=data.get("diperbarui", ""),
        tab=tab, tab_label=tab_label,
        plant_card={"plant": tab_label,
                    "row": data.get("plants", {}).get(tab_label)},
        plant_rows=[r for r in data.get("rows", [])
                    if r["plant"] == tab_label],
        plant_chart=(data.get("plant_charts") or {}).get(tab_label),
        param_card=(data.get("param_latest") or {}).get(tab_label),
        param_charts=(data.get("param_charts") or {}).get(tab_label),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full,
        active="stec")


# ------------------------------------------------------------------ menu baru
# Menu Stock / TSR / Cleaning Inlet (user 29 Nov 2026): baru ditambahkan
# sebagai placeholder Coming Soon / Under Maintenance. Belum ada data
# atau modul di belakangnya -- halaman hanya menampilkan penanda bahwa
# modulnya sedang disiapkan. Rute + nav sengaja dibuat sekarang supaya
# strukturnya sudah ada saat modulnya dibangun nanti.
def _coming_soon(title, icon, desc, active):
    return render_template(
        "coming_soon.html",
        page_title=title, page_icon=icon, page_desc=desc,
        active=active)


@app.route("/stock")
def stock_page():
    return _coming_soon(
        "Stock", "📦",
        "Stok Alternatif Fuel.",
        "stock")


@app.route("/tsr")
def tsr_page():
    return _coming_soon(
        "TSR", "📊",
        "Thermal Substitution Rate.",
        "tsr")


@app.route("/cleaning-inlet")
def cleaning_inlet_page():
    return _coming_soon(
        "Cleaning Inlet", "🧹",
        "Jadwal & laporan cleaning inlet.",
        "cleaning")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8082)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args()
    app.run(host=args.host, port=args.port)
