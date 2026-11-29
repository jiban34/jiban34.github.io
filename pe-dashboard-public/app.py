#!/usr/bin/env python3
"""PE Dashboard Public -- Tuban Energy Digital Plant (versi PUBLIC).

SAMA dengan dashboard PE di server plant (tampilan + rute sama),
tapi data dibaca dari Supabase (cloud DB) via REST API, BUKAN dari
SQLite lokal server plant. Deploy ke Vercel (serverless Flask).

Halaman (semua terbuka tanpa login, read-only terhadap data):
    /                  Overview (KPI + grafik + donut + gauge)
    /seec              SEEC per interval (1/3/8/16 jam, 1 hari)
    /product           Product Plant (gauge + tren harian + per jam)
    /stec              STEC (angka persis Power BI, dari Supabase)

Sumber data (read-only, via Supabase REST API + anon key):
  - seec_daily / seec_hourly (SEEC harian + per jam)
  - prod_daily / prod_hourly (produksi agregat per section)
  - stec_daily (STEC: angka persis Power BI STEC GoPO)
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

from flask import Flask, render_template, request

import cloud_data
from chart import donut_chart, gauge_chart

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


def _wavg_seec(rows):
    """SEEC rata-rata tertimbang produk dari baris kartu SEEC.

    rows: [{seec, product}] -- hanya baris dengan seec + product > 0.
    Kembali None bila tidak ada.
    """
    tot_kwh = 0.0
    tot_prod = 0.0
    for r in rows:
        if r.get("seec") is None or not r.get("product"):
            continue
        tot_kwh += r["seec"] * r["product"]
        tot_prod += r["product"]
    if tot_prod <= 0:
        return None
    return tot_kwh / tot_prod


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


def _group_section(name):
    """Klasifikasi section produksi -> grup donut/overview.

    Klinker (Kiln), Raw Meal (RM/Raw Mill), Batubara (Coal/CM/NCM/Atox),
    Semen (Finish Mill/FM). Tidak cocok -> 'Lainnya'.
    """
    n = (name or "").upper()
    if "KILN" in n:
        return "Klinker"
    if "RAW" in n or "RM" in n:
        return "Raw Meal"
    if "COAL" in n or "CM" in n or "NCM" in n or "ATOX" in n:
        return "Batubara"
    if "FINISH" in n or "FM" in n:
        return "Semen"
    return "Lainnya"


DONUT_COLORS = {
    "Klinker": "#e53935",
    "Raw Meal": "#fb8c00",
    "Batubara": "#3949ab",
    "Semen": "#43a047",
    "Lainnya": "#8e24aa",
}

TAB_LABEL = {"tuban1": "Tuban 1", "tuban2": "Tuban 2"}
# FM per tab + target SEEC rata-rata tab itu (dari Power BI:
# FM 1 = 31, FM 2 = 33, FM 3 = 29, FM 4 = 30).
FM_UNITS_BY_TAB = {"tuban1": ["FM 1", "FM 2"], "tuban2": ["FM 3", "FM 4"]}
FM_TARGET_BY_TAB = {"tuban1": 32.0, "tuban2": 29.5}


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
    fm_units = FM_UNITS_BY_TAB[tab]
    fm_target = FM_TARGET_BY_TAB[tab]

    # SEEC hari itu (kartu per unit, hari terbaru = tanggal itu).
    seec = None
    seec_err = None
    try:
        seec = cloud_data.load_seec(ds, ds)
        if not seec.get("ok"):
            seec_err = seec.get("error")
    except Exception as e:
        seec_err = "Gagal membaca history SEEC: %s" % e

    # Produksi hari itu (gauge per section + per jam) -- hanya
    # section Tuban yang dipilih.
    prod = None
    prod_err = None
    try:
        prod = cloud_data.load_product(ds, ds, tuban=tab)
        if not prod.get("ok"):
            prod_err = prod.get("error")
    except Exception as e:
        prod_err = "Gagal membaca history produksi: %s" % e

    # Donut: komposisi produksi per grup (PRODUCT, fallback FEED).
    donut_segs = []
    # Baris unit Tuban yang dipilih (untuk tabel detail + gauge SEEC FM).
    unit_rows = []
    fm_seec = None
    if seec and seec.get("ok") and seec.get("cards"):
        grp = next((g for g in seec["cards"]
                    if g["group"] == tab_label), None)
        if grp is not None:
            unit_rows = grp["rows"]
    if unit_rows:
        fm_rows = [r for r in unit_rows if r["unit"] in fm_units]
        fm_seec = _wavg_seec(fm_rows)
    if prod and prod.get("ok") and prod.get("gauges"):
        by_group = {}
        for g in prod["gauges"]:
            grp = _group_section(g["section"])
            # PRODUCT dulu; bila section tidak punya PRODUCT, pakai FEED.
            vals = [r["total"] for r in g["rows"]
                    if r["kind"] == "PRODUCT" and r["total"] is not None]
            if not vals:
                vals = [r["total"] for r in g["rows"]
                        if r["kind"] == "FEED" and r["total"] is not None]
            if vals:
                by_group[grp] = by_group.get(grp, 0.0) + sum(vals)
        order = ["Klinker", "Raw Meal", "Batubara", "Semen", "Lainnya"]
        # Grup bernilai 0 tidak ditampilkan (mis. Kiln 1 berhenti).
        donut_segs = [(grp, by_group[grp], DONUT_COLORS[grp])
                      for grp in order
                      if grp in by_group and by_group[grp] > 0]

    total_prod = sum(v for _, v, _ in donut_segs)
    donut_svg = None
    if donut_segs:
        donut_svg = donut_chart(
            donut_segs, center_label="Total Produksi",
            center_value=cloud_data._fmt_id(total_prod, 0) + " ton")

    gauge_svg = None
    if fm_seec is not None:
        gauge_svg = gauge_chart(
            fm_seec, 0, 60,
            [(fm_target / 60, "#16a34a"), (40.0 / 60, "#d97706"),
             (1.0, "#dc2626")],
            unit="", target=fm_target)

    # --- Gauge product per equipment (satu display per data) ---
    # Satu gauge per section Tuban yang dipilih, nilai = PRODUCT hari
    # itu (dari shift.db). Kiln pakai 'Clinker Prod Today' (sudah
    # dikenali sebagai PRODUCT di prod_data). Raw Mill belum punya tag
    # PRODUCT -- pakai FEED sementara (keputusan user 27 Nov 2026).
    # Skala = hari terbaik 30 hari terakhir (dari history SEEC; bila
    # belum ada, nilai hari ini sendiri). Urutan gauge: Raw Mill,
    # Kiln, Coal Mill, Finish Mill, Limestone, Clay, NCM.
    prod_gauges = []
    if prod and prod.get("ok") and prod.get("gauges"):
        try:
            seec_max = cloud_data.daily_product_max(tanggal, days=30)
        except Exception:
            seec_max = {}
        _RANK = {"rm": 0, "kiln": 1, "cm": 2, "fm": 3,
                 "limestone": 4, "clay": 5, "ncm": 6}
        _ranked = []
        for g in prod["gauges"]:
            section = g["section"]
            vals = [r["total"] for r in g["rows"]
                    if r["kind"] == "PRODUCT" and r["total"] is not None]
            if not vals:
                key = _equip_key(section)
                if key is not None and key[0] == "rm":
                    vals = [r["total"] for r in g["rows"]
                            if r["kind"] == "FEED"
                            and r["total"] is not None]
            if not vals:
                continue
            value = sum(vals)
            hist_max = seec_max.get(_section_to_seec_unit(section), 0.0)
            vmax = max(value, hist_max, 1.0)
            key = _equip_key(section)
            rank = (_RANK.get(key[0], 99), key[1] or 0) \
                if key is not None else (99, 0)
            _ranked.append((rank, {
                "title": "Product %s" % _equip_display(section),
                "svg": gauge_chart(
                    value, 0, vmax, [(1.0, "#4f46e5")],
                    width=260, height=160,
                    value_text=cloud_data._fmt_id(value, 0)),
            }))
        _ranked.sort(key=lambda item: item[0])
        prod_gauges = [g for _, g in _ranked]

    hourly_chart = (prod or {}).get("hourly", {}).get("chart") \
        if prod else None

    return render_template(
        "overview.html",
        tanggal_s=ds, tanggal_lbl=_fmt_day(tanggal),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1)).strftime("%Y-%m-%d"),
        tab=tab, tab_label=tab_label,
        unit_rows=unit_rows, prod_gauges=prod_gauges,
        donut_svg=donut_svg, donut_segs=donut_segs,
        donut_total=total_prod if donut_segs else None,
        gauge_svg=gauge_svg, fm_seec=fm_seec,
        fm_target=fm_target, fm_units_lbl=" / ".join(fm_units),
        hourly_chart=hourly_chart,
        hourly_date=_fmt_day((prod or {}).get("hourly", {}).get("date", tanggal))
        if prod else _fmt_day(tanggal),
        seec_err=seec_err, prod_err=prod_err,
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/seec")
def seec_page():
    data = cloud_data.load_seec(request.args.get("dari", ""),
                               request.args.get("sampai", ""))
    jam_data = cloud_data.load_seec_hourly(
        request.args.get("dari", ""),
        request.args.get("sampai", ""),
        request.args.get("interval", "1"),
        request.args.get("hal", "1"))
    today = datetime.date.today()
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
        clamped=data.get("clamped", False),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1))
        .strftime("%Y-%m-%d"),
        dari7_s=(today - datetime.timedelta(days=6))
        .strftime("%Y-%m-%d"),
        dari30_s=(today - datetime.timedelta(days=30))
        .strftime("%Y-%m-%d"),
        cards=data.get("cards", []),
        jam_ok=jam_data.get("ok", False),
        jam_error=jam_data.get("error"),
        jam_note=jam_data.get("note"),
        jam_dari_s=jam_data.get("dari_s", ""),
        jam_sampai_s=jam_data.get("sampai_s", ""),
        jam_dari_lbl=jam_data.get("dari_lbl", ""),
        jam_sampai_lbl=jam_data.get("sampai_lbl", ""),
        jam_interval=jam_data.get("interval", 1),
        jam_interval_lbl=jam_data.get("interval_lbl", "1 Jam"),
        jam_seec_charts=jam_data.get("seec_charts", []),
        jam_kwh_charts=jam_data.get("kwh_charts", []),
        jam_table=jam_data.get("table", []),
        jam_page=jam_data.get("page", 1),
        jam_pages=jam_data.get("pages", 0),
        jam_blok_lbl=jam_data.get("blok_lbl", ""),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/product")
def product_page():
    # Tab per Tuban (user 29 Nov 2026): sama seperti Overview --
    # Tuban 1 dan Tuban 2 dipisah. Default Tuban 1.
    tab = (request.args.get("tab", "") or "").strip().lower()
    if tab not in ("tuban1", "tuban2"):
        tab = "tuban1"
    tab_label = TAB_LABEL[tab]
    data = cloud_data.load_product(request.args.get("dari", ""),
                                  request.args.get("sampai", ""),
                                  tuban=tab)
    today = datetime.date.today()
    return render_template(
        "product.html",
        tab=tab, tab_label=tab_label,
        ok=data.get("ok", False),
        error=data.get("error"),
        note=data.get("note"),
        dari_s=data.get("dari_s", ""),
        sampai_s=data.get("sampai_s", ""),
        dari_lbl=cloud_data._fmt_day(data["dari"]) if data.get("dari") else "",
        sampai_lbl=cloud_data._fmt_day(data["sampai"])
        if data.get("sampai") else "",
        kemarin_lbl=cloud_data._fmt_day(
            data["dari"] - datetime.timedelta(days=1))
        if data.get("dari") else "",
        clamped=data.get("clamped", False),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1))
        .strftime("%Y-%m-%d"),
        dari7_s=(today - datetime.timedelta(days=6))
        .strftime("%Y-%m-%d"),
        dari30_s=(today - datetime.timedelta(days=30))
        .strftime("%Y-%m-%d"),
        gauges=data.get("gauges", []),
        prod_max=data.get("prod_max"),
        hourly=data.get("hourly", {}),
        daily_chart=data.get("daily_chart"),
        tersedia_sejak=data.get("tersedia_sejak"),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/product/tren")
def product_tren_page():
    # Tren dipisah ke halaman sendiri (user 29 Nov 2026): /product
    # hanya gauge; grafik harian + per jam dibuka lewat link "Tren".
    # `section` (opsional) = tren HANYA section yang diklik di /product
    # (mis. klik KILN 2 -> tren Kiln 2 saja).
    tab = (request.args.get("tab", "") or "").strip().lower()
    if tab not in ("tuban1", "tuban2"):
        tab = "tuban1"
    tab_label = TAB_LABEL[tab]
    section = (request.args.get("section", "") or "").strip()
    data = cloud_data.load_product(request.args.get("dari", ""),
                                  request.args.get("sampai", ""),
                                  tuban=tab, section=section or None)
    today = datetime.date.today()
    return render_template(
        "product_tren.html",
        tab=tab, tab_label=tab_label,
        section=section,
        ok=data.get("ok", False),
        error=data.get("error"),
        note=data.get("note"),
        dari_s=data.get("dari_s", ""),
        sampai_s=data.get("sampai_s", ""),
        dari_lbl=cloud_data._fmt_day(data["dari"]) if data.get("dari") else "",
        sampai_lbl=cloud_data._fmt_day(data["sampai"])
        if data.get("sampai") else "",
        kemarin_lbl=cloud_data._fmt_day(
            data["dari"] - datetime.timedelta(days=1))
        if data.get("dari") else "",
        clamped=data.get("clamped", False),
        today_s=today.strftime("%Y-%m-%d"),
        kemarin_s=(today - datetime.timedelta(days=1))
        .strftime("%Y-%m-%d"),
        dari7_s=(today - datetime.timedelta(days=6))
        .strftime("%Y-%m-%d"),
        dari30_s=(today - datetime.timedelta(days=30))
        .strftime("%Y-%m-%d"),
        gauges=data.get("gauges", []),
        prod_max=data.get("prod_max"),
        hourly=data.get("hourly", {}),
        daily_chart=data.get("daily_chart"),
        tersedia_sejak=data.get("tersedia_sejak"),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full)


@app.route("/stec")
def stec_page():
    # v6 (29 Nov 2026): halaman STEC sendiri. Data = angka persis
    # Power BI STEC GoPO dari cloud_data.json (di-upload manual),
    # bukan hitung ulang -- supaya hasilnya sama persis dengan PBI.
    data = cloud_data.load_stec(request.args.get("dari", ""),
                               request.args.get("sampai", ""))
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
        plant_cards=[{"plant": p, "row": data.get("plants", {}).get(p)}
                     for p in cloud_data.PLANTS],
        rows=data.get("rows", []),
        fmt_id=cloud_data._fmt_id, fmt=cloud_data._fmt,
        fmt_full=cloud_data._fmt_full,
        active="stec")


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--port", type=int, default=8082)
    p.add_argument("--host", default="0.0.0.0")
    args = p.parse_args()
    app.run(host=args.host, port=args.port)
