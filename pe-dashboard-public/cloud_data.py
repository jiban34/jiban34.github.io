"""cloud_data.py -- loader data PE Dashboard Public (Vercel + Supabase).

Pengganti seec_data.py / prod_data.py / stec_data.py untuk deployment
PUBLIC: data dibaca dari Supabase (Postgres) via REST API (anon key,
read-only, RLS public read), BUKAN dari SQLite lokal server plant.

Fungsi + bentuk kembalian SAMA PERSIS dengan loader server, supaya
rute + template Flask tidak berubah:
  load_seec(dari, sampai)          -> dict {ok, cards, ...}
  load_seec_hourly(dari, sampai, interval, page) -> dict {ok, ...}
  daily_product_max(sampai, days)  -> {unit: max}
  load_product(dari, sampai, tuban) -> dict {ok, gauges, ...}
  load_stec(dari, sampai)          -> dict {ok, plants, rows, ...}
  _fmt_id / _fmt / _fmt_full / _fmt_day (format angka gaya Indonesia)

Sumber (di-sync per jam dari server plant oleh sync_to_supabase.py):
  seec_daily  (tanggal, unit, product_ton, kwh, seec)
  seec_hourly (tanggal, jam, unit, kwh, product_ton)
  prod_daily  (tanggal, section, kind, total)
  prod_hourly (tanggal, jam, section, kind, total)
  stec_daily  (tanggal, plant, parameter, fuel, fusion, ...)

Env yang dibutuhkan (di Vercel: Project Settings -> Environment Variables):
  SUPABASE_URL       (mis. https://xxx.supabase.co)
  SUPABASE_ANON_KEY  (anon/public key -- hanya baca, aman dipublish)
  -- atau, bila pakai Gateway on-premise (gantikan Supabase) --
  GATEWAY_URL        (mis. https://pe-gw.example.com -- Cloudflare Tunnel)
  GATEWAY_KEY        (kunci API gateway, header X-API-Key)
Bila GATEWAY_URL + GATEWAY_KEY diset, data dibaca dari Gateway
(on-premise) dan Supabase tidak dipakai; bila tidak,
tetap dari Supabase. Bentuk baris yang dikembalikan Gateway SAMA
dengan tabel Supabase, jadi rute + template tidak berubah.
"""

import datetime
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request

from chart import (
    PALETTE, _chart_geom, _fmt, _fmt_full, _segments, svg_chart,
)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").strip().rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "").strip()
# Gateway on-premise (opsional, gantikan Supabase bila diset).
GATEWAY_URL = os.environ.get("GATEWAY_URL", "").strip().rstrip("/")
GATEWAY_KEY = os.environ.get("GATEWAY_KEY", "").strip()

MAX_RANGE_DAYS = 31   # rentang tanggal maks
DEFAULT_DAYS = 7      # default: 7 hari terakhir
DEC_SEEC = 2          # desimal SEEC (kWh/ton)
DEC_KWH = 2           # desimal KWH
# Section yang belum ada datanya tapi tetap ditampilkan OFF tanpa
# angka product (user 29 Nov 2026): RM 1 + KILN 1 (Tuban 1).
# Nama pakai "RM 1" (bukan "RAWMILL 1") -- samakan dengan section
# user "RM 2". Begitu datanya masuk prod_daily, section asli yang
# tampil (STATIC_OFF hanya mengisi yang belum ada).
STATIC_OFF = {"tuban1": ["RM 1", "KILN 1"], "tuban2": []}

DEC_TON = 2           # desimal ton produksi

# Urutan tampil (sama dengan bot /seec + /seec34): Tuban 1, 2, 3, 4.
# CR 3 = gabungan Limestone 3 + Clay 3 (update213); di Supabase
# sudah tersimpan sebagai satu unit 'CR 3' (digabung saat sync),
# jadi Limestone 3 / Clay 3 TIDAK ada di sini.
ORDER = [
    "Limestone 1", "Clay 1", "RM 1", "Kiln 1", "CM 1", "NCM",
    "FM 1", "FM 2", "FM 9",
    "Limestone 2", "Clay 2", "RM 2", "Kiln 2", "CM 2", "FM 3", "FM 4",
    "CR 3", "RM 3", "Kiln 3", "CM 3", "FM 5", "FM 6",
    "CR 4", "RM 4", "Kiln 4", "CM 4", "FM 7", "FM 8",
]
# Unit tanpa SEEC di Power BI (hanya KWH). CM 3 & CM 4 PUNYA SEEC
# (beda dgn CM 1/2/NCM) -- jadi tidak masuk sini.
NO_SEEC = {"CM 1", "CM 2", "NCM"}
# Aturan CORR RM 3 (SEEC_SEU_RM3_CORR di PBI, sama dgn bot /seec34):
# 0 < SEEC < 1 -> 0,00. Diterapkan di load_seec_hourly (SEEC per
# blok dihitung di sini); SEEC harian sudah dikoreksi saat sync.
CORR_UNITS = {"RM 3"}
GROUPS = [("Tuban 1", ORDER[:9]), ("Tuban 2", ORDER[9:16]),
          ("Tuban 3", ORDER[16:22]), ("Tuban 4", ORDER[22:])]
# Jumlah unit: T1 = 9, T2 = 7, T3 = 6, T4 = 6 (total 28).
INTERVALS = [1, 6, 12, 24]  # jam; jarak antar titik tren (user 30 Nov 2026)
PLANTS = ["Tuban 1", "Tuban 2", "Tuban 3", "Tuban 4"]

# Target SEEC RKAP per equipment (kWh/ton) — dari user 29 Nov 2026.
# Realisasi = SEEC aktual / target * 100% (makin kecil makin hemat).
RKAP_SEEC = {
    "Limestone 1": 1.18, "Limestone 2": 1.18,
    "Clay 1": 1.18, "Clay 2": 1.18,
    "RM 1": 20.0, "RM 2": 20.0,
    "CM 1": 55.0, "CM 2": 55.0, "NCM": 55.0,
    "Kiln 1": 33.5, "Kiln 2": 32.0,
    "FM 1": 41.0, "FM 2": 42.0, "FM 9": 28.0,
    "FM 3": 36.5, "FM 4": 36.5,
}


# ------------------------------------------------------------------ util
def _fmt_id(x, dec=2):
    """Angka -> string gaya Indonesia (titik ribuan, koma desimal)."""
    if x is None:
        return "❓"
    if dec == 0:
        return "{:,}".format(int(round(x))).replace(",", ".")
    s = ("%.*f" % (dec, x)).replace(".", ",")
    ip, _, fp = s.partition(",")
    ip = "{:,}".format(int(ip)).replace(",", ".")
    return ip + "," + fp


def _parse_date(s, default):
    try:
        return datetime.datetime.strptime(
            (s or "").strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return default


def _fmt_day(d):
    return d.strftime("%d-%m-%Y")


# WIB (UTC+7, tanpa DST) -- untuk label "sync terakhir".
_WIB = datetime.timezone(datetime.timedelta(hours=7))


def _parse_sync_ts(s):
    """Parse timestamp ISO (mis. dari sync_meta.last_sync) -> datetime
    WIB (aware). Kembali None bila tak bisa diparse."""
    if not s:
        return None
    try:
        dt = datetime.datetime.fromisoformat(str(s).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(_WIB)


def _fmt_sync(dt):
    """Format datetime WIB -> '29-11-2026 21:50 WIB'."""
    if dt is None:
        return ""
    return dt.strftime("%d-%m-%Y %H:%M WIB")


def _sync_times():
    """Baca sync_meta -> {nama_tabel: datetime WIB last_sync}.

    Gagal (tabel belum dibuat / Supabase belum dikonfigurasi) =
    {} (dashboard tetap jalan, label sync disembunyikan).
    """
    try:
        rows = _sb_select("sync_meta", "key,last_sync")
    except RuntimeError:
        return {}
    out = {}
    for r in rows or []:
        k = (r.get("key") or "").strip()
        dt = _parse_sync_ts(r.get("last_sync"))
        if k and dt is not None:
            out[k] = dt
    return out


def _noon_ts(d):
    return datetime.datetime(d.year, d.month, d.day, 12).timestamp()


def _parse_interval(s, default=1):
    try:
        v = int(s) if isinstance(s, int) else int((s or "").strip())
    except (ValueError, TypeError):
        return default
    return v if v in INTERVALS else default


def _interval_lbl(interval):
    return "1 Hari" if interval == 24 else "%d Jam" % interval


# ------------------------------------------------------------------ Supabase
# Cache hasil query Supabase (TTL 5 menit) supaya satu halaman yang
# manggil _sb_select berkali-kali (overview manggil seec_daily 2x,
# prod_daily/hourly, dll) tidak bolak-balik ke Supabase tiap load.
# Data sync per jam dari server plant, jadi cache 5 menit aman.
_CACHE_TTL = 300  # detik
_cache = {}  # key -> (timestamp, rows)


# ------------------------------------------------------------------ Gateway
# Gateway on-premise (Express Gateway, port 3005).
# Bila GATEWAY_URL + GATEWAY_KEY diset, _sb_select() membaca dari
# Gateway (Flask pe_gateway.py, port 8083, via Cloudflare Tunnel)
# dan Supabase tidak dipakai. Gateway mengembalikan bentuk baris
# yang SAMA dengan tabel Supabase; filter/order/limit diterapkan
# client-side di sini karena Gateway hanya menerima param `days`
# (N hari terakhir s/d hari ini) -- bukan filter arbitrer.
_GW_PATHS = {
    "seec_daily": "/api/seec/daily",
    "seec_hourly": "/api/seec/hourly",
    "prod_daily": "/api/prod/daily",
    "prod_hourly": "/api/prod/hourly",
    "stec_daily": "/api/stec/daily",
    "stec_hourly": "/api/stec/hourly",
}


def _gw_ok():
    return bool(GATEWAY_URL and GATEWAY_KEY)


def _apply_filters(rows, filters):
    """Terapkan filter Supabase (eq/gte/lte/gt/lt/neq) client-side.

    Semua filter di aplikasi ini hanya pada kolom `tanggal`
    (string YYYY-MM-DD), jadi perbandingan string sudah benar.
    """
    if not filters:
        return list(rows)
    out = []
    for r in rows:
        ok = True
        for col, expr in filters:
            v = r.get(col)
            if "." not in expr:
                continue
            op, _, val = expr.partition(".")
            sv = "" if v is None else str(v)
            if op == "eq":
                if sv != val:
                    ok = False
                    break
            elif op == "gte":
                if v is None or sv < val:
                    ok = False
                    break
            elif op == "lte":
                if v is None or sv > val:
                    ok = False
                    break
            elif op == "gt":
                if v is None or sv <= val:
                    ok = False
                    break
            elif op == "lt":
                if v is None or sv >= val:
                    ok = False
                    break
            elif op == "neq":
                if sv == val:
                    ok = False
                    break
        if ok:
            out.append(r)
    return out


def _apply_order(rows, order):
    """Terapkan order Supabase ("kolom.asc,kolom.desc") client-side."""
    if not order:
        return list(rows)
    keys = []
    for part in order.split(","):
        part = part.strip()
        if not part:
            continue
        if "." in part:
            col, direction = part.rsplit(".", 1)
        else:
            col, direction = part, "asc"
        keys.append((col.strip(), direction.strip().lower() == "desc"))
    out = list(rows)
    for col, desc in reversed(keys):
        out.sort(key=lambda r, c=col: (r.get(c) is None, r.get(c)),
                 reverse=desc)
    return out


def _gw_fetch(table, select="*", filters=None, order=None, limit=1000):
    """GET rows dari PE Gateway (on-premise). Kembali list[dict].

    `days` dihitung agar mencakup tanggal yang diminta (Gateway
    menghitung mundur dari hari ini): days = (today - gte).days + 1.
    Tanpa filter tanggal -> 90 hari (riwayat selengkap mungkin).
    """
    if table not in _GW_PATHS:
        raise RuntimeError("Gateway tidak punya tabel %s" % table)
    fkey = tuple(filters) if filters else ()
    key = ("gw", table, select, fkey, order, limit)
    now_ts = time.time()
    hit = _cache.get(key)
    if hit is not None:
        ts, cached = hit
        if now_ts - ts < _CACHE_TTL:
            return cached
    today = datetime.date.today()
    days = 90  # tanpa filter tanggal: riwayat selengkap mungkin
    gte = None
    for col, expr in (filters or []):
        if col != "tanggal":
            continue
        if expr.startswith("gte."):
            gte = expr[4:]
        elif expr.startswith("eq."):
            gte = expr[3:]
    if gte:
        try:
            d0 = datetime.datetime.strptime(gte, "%Y-%m-%d").date()
            days = max(1, min((today - d0).days + 1, 90))
        except ValueError:
            pass
    q = [("days", str(days))]
    if table == "prod_hourly":
        q.append(("hourly_days", str(days)))
    url = "%s%s?%s" % (GATEWAY_URL, _GW_PATHS[table],
                       urllib.parse.urlencode(q))
    req = urllib.request.Request(url, method="GET")
    req.add_header("X-API-Key", GATEWAY_KEY)
    req.add_header("Accept", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            payload = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")[:300]
        raise RuntimeError("Gateway %s gagal (HTTP %d): %s"
                           % (table, e.code, body))
    except urllib.error.URLError as e:
        raise RuntimeError("Gateway %s tidak terjangkau: %s"
                           % (table, e.reason))
    rows = payload.get("data", []) if isinstance(payload, dict) else []
    if not isinstance(rows, list):
        raise RuntimeError("Gateway %s: respons bukan list" % table)
    rows = _apply_filters(rows, filters)
    rows = _apply_order(rows, order)
    if select and select != "*":
        cols = [c.strip() for c in select.split(",") if c.strip()]
        rows = [{k: r.get(k) for k in cols} for r in rows]
    rows = rows[:limit]
    _cache[key] = (now_ts, rows)
    return rows


def _sb_select(table, select="*", filters=None, order=None, limit=1000,
               max_rows=None):
    """GET semua baris dari Supabase REST API (paginasi otomatis).

    filters: list [(kolom, "op.nilai")] -- list supaya kolom yang sama
    bisa difilter dua kali, mis. [("tanggal", "gte.2026-11-01"),
    ("tanggal", "lte.2026-11-30")].
    `limit` = ukuran halaman per request. `max_rows` = batas total
    baris yang dikembalikan (None = semua). WAJIB pakai `max_rows`
    bila hanya butuh sedikit baris (mis. 1 baris pertama): `limit`
    saja TIDAK membatasi total -- tanpa `max_rows`, fungsi ini
    mem-paginasi SELURUH tabel (limit=1 = ambil tabel 1 baris demi
    1 baris, ribuan request, sampai timeout).
    Kembali list[dict]. Raise RuntimeError bila config/API gagal.
    Bila GATEWAY_URL + GATEWAY_KEY diset, baca dari Gateway
    (on-premise) dan Supabase tidak dipakai. Bila Gateway GAGAL
    (mis. URL ngrok sudah ganti karena tunnel restart), fallback
    otomatis ke Supabase bila dikonfigurasi -- supaya dashboard
    tetap jalan (data Supabase di-sync per jam dari server plant),
    bukan halaman error.
    """
    if _gw_ok():
        try:
            return _gw_fetch(table, select, filters, order, limit)
        except RuntimeError:
            # Gateway gagal -> fallback Supabase (bila ada).
            if not (SUPABASE_URL and SUPABASE_ANON_KEY):
                raise
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise RuntimeError("SUPABASE_URL / SUPABASE_ANON_KEY belum diset")
    fkey = tuple(filters) if filters else ()
    key = (table, select, fkey, order, limit, max_rows)
    now_ts = time.time()
    hit = _cache.get(key)
    if hit is not None:
        ts, cached = hit
        if now_ts - ts < _CACHE_TTL:
            return cached
    rows = []
    offset = 0
    while True:
        q = [("select", select), ("limit", str(limit)),
             ("offset", str(offset))]
        if filters:
            q.extend(filters)
        if order:
            q.append(("order", order))
        url = "%s/rest/v1/%s?%s" % (
            SUPABASE_URL, table, urllib.parse.urlencode(q))
        req = urllib.request.Request(url, method="GET")
        req.add_header("apikey", SUPABASE_ANON_KEY)
        req.add_header("Authorization", "Bearer " + SUPABASE_ANON_KEY)
        req.add_header("Accept", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                chunk = json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")[:300]
            raise RuntimeError("Supabase %s gagal (HTTP %d): %s"
                               % (table, e.code, body))
        except urllib.error.URLError as e:
            raise RuntimeError("Supabase %s tidak terjangkau: %s"
                               % (table, e.reason))
        if not isinstance(chunk, list):
            raise RuntimeError("Supabase %s: respons bukan list" % table)
        rows.extend(chunk)
        if max_rows is not None and len(rows) >= max_rows:
            rows = rows[:max_rows]
            break
        if len(chunk) < limit:
            break
        offset += len(chunk)
    _cache[key] = (now_ts, rows)
    return rows


def _sb_ok():
    return bool((SUPABASE_URL and SUPABASE_ANON_KEY) or _gw_ok())


def _sb_err():
    return ("Data cloud belum dikonfigurasi -- set SUPABASE_URL + "
            "SUPABASE_ANON_KEY, atau GATEWAY_URL + GATEWAY_KEY "
            "di environment.")


def _data_source():
    """Sumber data aktif: 'Gateway' (on-premise) atau 'Supabase'."""
    return "Gateway" if _gw_ok() else "Supabase"


# ------------------------------------------------------------------ SEEC harian
def build_seec_cards(by_unit, running_by_unit=None):
    """Kartu SEEC per unit dari dict {unit: {seec, kwh, product}}.

    Dipakai load_seec (harian, hari terbaru) dan halaman /seec saat
    interval < 24 jam (blok jam terbaru dari seec_hourly, user 1 Des
    2026: kartu ikut interval). Bentuk hasil sama persis supaya
    Overview (ranking harian) tidak berubah.

    `running_by_unit` (opsional) = {unit: bool} status jalan dari
    jam terakhir seec_hourly (diisi load_seec). Bila diberikan,
    `running` pakai itu; bila tidak, fallback ke product > 0
    (dipakai kartu blok jam di /seec, yang product-nya sudah blok
    jam terbaru).
    """
    cards = []
    for gname, gunits in GROUPS:
        grows = []
        for u in gunits:
            rkap = RKAP_SEEC.get(u)
            r = by_unit.get(u)
            if r is None:
                grows.append({"unit": u, "seec": None, "kwh": None,
                              "product": None, "running": False,
                              "ada": False, "rkap": rkap,
                              "realisasi": None, "selisih": None})
                continue
            prod = r.get("product")
            seec = r.get("seec")
            realisasi = None
            selisih = None
            if seec is not None and rkap:
                realisasi = seec / rkap * 100.0
                selisih = seec - rkap
            # Status jalan: bila running_by_unit diberikan (kartu
            # harian dari load_seec), pakai product JAM TERAKHIR.
            # FM 9 off tapi product harian 2 ton tetap tampil Run
            # karena running dulu = product harian > 0. Unit yang
            # tidak ada di running_by_unit -> fallback product > 0.
            if running_by_unit is not None and u in running_by_unit:
                running = bool(running_by_unit[u])
            else:
                running = bool(prod and prod > 0)
            grows.append({
                "unit": u, "seec": seec, "kwh": r.get("kwh"),
                "product": prod,
                "running": running,
                "ada": True, "rkap": rkap,
                "realisasi": realisasi, "selisih": selisih,
            })
        cards.append({"group": gname, "rows": grows})
    return cards


def _latest_hour_running(tanggal_ds):
    """Status jalan per unit dari jam terakhir di seec_hourly.

    FM 9 off tapi product harian > 0 tetap tampil Run karena
    running dulu = product harian > 0. Sekarang running = product
    jam terakhir > 0. Unit yang ada di seec_hourly tapi tidak ada
    di jam terakhir = product jam terakhir 0 = tidak jalan.
    Return None bila tidak ada data jam untuk tanggal itu (caller
    fallback ke product harian) atau bila query gagal.
    """
    try:
        rows = _sb_select(
            "seec_hourly", "jam,unit,product_ton",
            [("tanggal", "eq.%s" % tanggal_ds)],
            order="jam.desc,unit.asc")
    except RuntimeError:
        return None
    if not rows:
        return None
    jam_max = max(r["jam"] for r in rows)
    running = {}
    seen = set()
    for r in rows:
        seen.add(r["unit"])
        if r["jam"] == jam_max:
            running[r["unit"]] = bool(
                r.get("product_ton") and r["product_ton"] > 0)
    for u in seen:
        running.setdefault(u, False)
    return running


def load_seec(dari_s="", sampai_s="", now=None, need_first=True):
    """Data SEEC Trend untuk rentang tanggal (dari seec_daily).

    `need_first=False` = lewati query tanggal-terawal (untuk
    `tersedia_sejak`/`note`); dipakai halaman yang tidak menampilkan
    note (mis. Overview) supaya hemat 1 round-trip ke Supabase.
    """
    today = (now or datetime.datetime.now()).date()
    sampai = _parse_date(sampai_s, today)
    dari = _parse_date(dari_s, today - datetime.timedelta(days=DEFAULT_DAYS - 1))
    if sampai < dari:
        dari, sampai = sampai, dari
    clamped = False
    if (sampai - dari).days > MAX_RANGE_DAYS - 1:
        sampai = dari + datetime.timedelta(days=MAX_RANGE_DAYS - 1)
        clamped = True
    ndays = (sampai - dari).days + 1
    day_list = [dari + datetime.timedelta(days=i) for i in range(ndays)]
    ds0 = dari.strftime("%Y-%m-%d")
    ds1 = sampai.strftime("%Y-%m-%d")

    if not _sb_ok():
        return {"ok": False, "dari": dari, "sampai": sampai,
                "error": _sb_err()}
    try:
        rows = _sb_select(
            "seec_daily", "tanggal,unit,product_ton,kwh,seec",
            [("tanggal", "gte.%s" % ds0), ("tanggal", "lte.%s" % ds1)],
            order="tanggal.asc,unit.asc")
        first = _sb_select("seec_daily", "tanggal",
                           {}, order="tanggal.asc", limit=1,
                           max_rows=1) \
            if need_first else []
    except RuntimeError as e:
        return {"ok": False, "dari": dari, "sampai": sampai,
                "error": str(e)}

    by_day = {}
    for r in rows:
        by_day.setdefault(r["tanggal"], {})[r["unit"]] = {
            "product": r.get("product_ton"), "kwh": r.get("kwh"),
            "seec": r.get("seec"),
        }
    tersedia_sejak = None
    if first:
        try:
            tersedia_sejak = datetime.datetime.strptime(
                first[0]["tanggal"], "%Y-%m-%d").date()
        except ValueError:
            tersedia_sejak = None

    latest = None
    for d in reversed(day_list):
        if d.strftime("%Y-%m-%d") in by_day:
            latest = d
            break

    cards = []
    if latest is not None:
        latest_ds = latest.strftime("%Y-%m-%d")
        cards = build_seec_cards(
            by_day[latest_ds], _latest_hour_running(latest_ds))

    def _series(units, field, decimals):
        out = []
        for u in units:
            pts = []
            for d in day_list:
                r = by_day.get(d.strftime("%Y-%m-%d"), {}).get(u)
                if r is None:
                    continue
                v = r[field]
                if v is None:
                    continue
                pts.append((_noon_ts(d), round(v, decimals)))
            if not pts:
                continue
            pts.sort()
            span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                      if len(pts) > 1 else 0)
            vals = [v for _, v in pts]
            out.append({
                "key": "%s_%s" % (field, u), "label": u, "decimals": decimals,
                "color": PALETTE[len(out) % len(PALETTE)],
                "points": pts, "segments": _segments(pts, span_b),
                "last": vals[-1] if vals else None,
                "total": round(sum(vals), decimals) if vals else None,
                "max": max(vals) if vals else None,
                "max_ts": (pts[vals.index(max(vals))][0] if vals else None),
            })
        return out

    def _chart(title, series, span):
        if not series:
            return None
        chart = {"title": title, "series": series}
        all_pts = [(ts, v) for s in series
                   for seg in s["segments"] for ts, v in seg]
        plot = None
        if all_pts:
            plot = {
                "geom": _chart_geom(all_pts),
                "series": [{
                    "label": s["label"], "decimals": s["decimals"],
                    "color": s["color"],
                    "points": [[ts, v] for ts, v in s["points"]],
                } for s in series],
            }
        return {"title": title, "svg": svg_chart(chart, span),
                "series": series, "plot": plot}

    span = int(ndays * 86400)
    seec_charts = []
    kwh_charts = []
    for gname, gunits in GROUPS:
        s_series = _series([u for u in gunits if u not in NO_SEEC],
                           "seec", DEC_SEEC)
        ch = _chart("SEEC — %s (kWh/ton)" % gname, s_series, span)
        if ch:
            seec_charts.append(ch)
        k_series = _series(gunits, "kwh", DEC_KWH)
        ch = _chart("KWH — %s (kWh)" % gname, k_series, span)
        if ch:
            kwh_charts.append(ch)

    table = []
    for d in reversed(day_list):
        ds = d.strftime("%Y-%m-%d")
        for u in ORDER:
            r = by_day.get(ds, {}).get(u)
            if r is None:
                continue
            table.append({"tanggal": d, "tanggal_s": ds, "unit": u,
                          "seec": r["seec"], "kwh": r["kwh"],
                          "product": r["product"]})

    note = None
    if tersedia_sejak and tersedia_sejak > dari:
        note = ("History SEEC tersedia sejak %s — rentang ini menampilkan "
                "semua data yang ada (tanpa backfill)."
                % _fmt_day(tersedia_sejak))
    if latest is None:
        note = ((note + " " if note else "") +
                "Tidak ada data SEEC dalam rentang %s s/d %s."
                % (_fmt_day(dari), _fmt_day(sampai)))
    return {"ok": True, "dari": dari, "sampai": sampai,
            "dari_s": ds0, "sampai_s": ds1,
            "clamped": clamped, "days": day_list,
            "latest": latest, "cards": cards,
            "seec_charts": seec_charts, "kwh_charts": kwh_charts,
            "table": table, "note": note,
            "tersedia_sejak": tersedia_sejak,
            "diperbarui": _fmt_sync(
                _sync_times().get("seec_daily"))}


def daily_product_max(sampai, days=30):
    """Max product_ton harian per unit dalam `days` hari terakhir."""
    if not _sb_ok():
        return {}
    dari = sampai - datetime.timedelta(days=days - 1)
    try:
        rows = _sb_select(
            "seec_daily", "unit,product_ton",
            [("tanggal", "gte.%s" % dari.strftime("%Y-%m-%d")),
             ("tanggal", "lte.%s" % sampai.strftime("%Y-%m-%d"))],
            order="unit.asc")
    except RuntimeError:
        return {}
    out = {}
    for r in rows:
        v = r.get("product_ton")
        if v is None:
            continue
        u = r["unit"]
        out[u] = v if u not in out else max(out[u], v)
    return {u: (m if m is not None else 0.0) for u, m in out.items()}


# ------------------------------------------------------------------ SEEC per interval
def load_seec_hourly(dari_s="", sampai_s="", interval=1, page=1, now=None):
    """Data SEEC Trend per interval (dari seec_hourly).

    Rentang (dari/sampai) yang dipilih user menentukan data yang
    tampil; interval = jarak antar titik tren (1/6/12 jam, 1 hari).
    """
    today = (now or datetime.datetime.now()).date()
    sampai = _parse_date(sampai_s, today)
    dari = _parse_date(dari_s, today)
    if sampai < dari:
        dari, sampai = sampai, dari
    if (sampai - dari).days > MAX_RANGE_DAYS - 1:
        sampai = dari + datetime.timedelta(days=MAX_RANGE_DAYS - 1)
    ds0 = dari.strftime("%Y-%m-%d")
    ds1 = sampai.strftime("%Y-%m-%d")
    interval = _parse_interval(interval, 1)
    ilbl = _interval_lbl(interval)
    base_ts = datetime.datetime(dari.year, dari.month, dari.day).timestamp()
    base = {"dari": dari, "sampai": sampai, "dari_s": ds0, "sampai_s": ds1,
            "dari_lbl": _fmt_day(dari), "sampai_lbl": _fmt_day(sampai),
            "interval": interval, "interval_lbl": ilbl}

    if not _sb_ok():
        return dict(base, ok=False, error=_sb_err())
    try:
        rows = _sb_select(
            "seec_hourly", "tanggal,jam,unit,kwh,product_ton",
            [("tanggal", "gte.%s" % ds0), ("tanggal", "lte.%s" % ds1)],
            order="tanggal.asc,jam.asc,unit.asc")
    except RuntimeError as e:
        return dict(base, ok=False, error=str(e))

    def _block_idx(tanggal_s, jam):
        d = datetime.datetime.strptime(tanggal_s, "%Y-%m-%d").date()
        total_jam = (d - dari).days * 24 + jam
        return total_jam // interval

    def _block_ts(bi):
        return base_ts + bi * interval * 3600

    def _block_lbl(bi):
        t0 = datetime.datetime.fromtimestamp(_block_ts(bi))
        t1 = datetime.datetime.fromtimestamp(
            _block_ts(bi) + interval * 3600)
        if interval == 24:
            return t0.strftime("%d-%m-%Y")
        return "%s %s-%s" % (t0.strftime("%d-%m"),
                             t0.strftime("%H:%M"), t1.strftime("%H:%M"))

    by_block = {}
    for r in rows:
        bi = _block_idx(r["tanggal"], r["jam"])
        kwh = r.get("kwh") or 0.0
        prod = r.get("product_ton") or 0.0
        b = by_block.setdefault(bi, {}).setdefault(
            r["unit"], {"kwh": 0.0, "product": 0.0})
        b["kwh"] += kwh
        b["product"] += prod
    for b in by_block.values():
        for u in b:
            prod = b[u]["product"]
            seec = (b[u]["kwh"] / prod) if prod and prod > 0 else None
            if (seec is not None and u in CORR_UNITS
                    and 0.0 < seec < 1.0):
                seec = 0.0  # CORR RM 3: 0 < SEEC < 1 -> 0,00
            b[u]["seec"] = seec
    blocks = sorted(by_block.keys())

    def _series(units, field, decimals):
        out = []
        for u in units:
            pts = []
            for bi in blocks:
                r = by_block.get(bi, {}).get(u)
                if r is None:
                    continue
                v = r[field]
                if v is None:
                    continue
                pts.append((_block_ts(bi), round(v, decimals)))
            if not pts:
                continue
            pts.sort()
            span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                      if len(pts) > 1 else 0)
            vals = [v for _, v in pts]
            out.append({
                "key": "jam_%s_%s" % (field, u), "label": u,
                "decimals": decimals,
                "color": PALETTE[len(out) % len(PALETTE)],
                "points": pts, "segments": _segments(pts, span_b),
                "last": vals[-1] if vals else None,
                "total": round(sum(vals), decimals) if vals else None,
                "max": max(vals) if vals else None,
                "max_ts": (pts[vals.index(max(vals))][0] if vals else None),
            })
        return out

    def _chart(title, series, span):
        if not series:
            return None
        chart = {"title": title, "series": series}
        all_pts = [(ts, v) for s in series
                   for seg in s["segments"] for ts, v in seg]
        plot = None
        if all_pts:
            plot = {
                "geom": _chart_geom(all_pts),
                "series": [{
                    "label": s["label"], "decimals": s["decimals"],
                    "color": s["color"],
                    "points": [[ts, v] for ts, v in s["points"]],
                } for s in series],
            }
        return {"title": title, "svg": svg_chart(chart, span),
                "series": series, "plot": plot}

    ndays = (sampai - dari).days + 1
    span = int(ndays * 86400)
    seec_charts = []
    kwh_charts = []
    for gname, gunits in GROUPS:
        s_series = _series([u for u in gunits if u not in NO_SEEC],
                           "seec", DEC_SEEC)
        ch = _chart("SEEC per %s — %s (kWh/ton)" % (ilbl, gname),
                    s_series, span)
        if ch:
            seec_charts.append(ch)
        k_series = _series(gunits, "kwh", DEC_KWH)
        ch = _chart("KWH per %s — %s (kWh)" % (ilbl, gname),
                    k_series, span)
        if ch:
            kwh_charts.append(ch)

    try:
        page = int(page)
    except (ValueError, TypeError):
        page = 1
    pages = len(blocks)
    if pages == 0:
        page = 1
        page_block = None
    else:
        page = max(1, min(page, pages))
        page_block = blocks[-page]
    table = []
    blok_lbl = None
    if page_block is not None:
        blok_lbl = _block_lbl(page_block)
        for u in ORDER:
            r = by_block.get(page_block, {}).get(u)
            if r is None:
                continue
            table.append({"blok": blok_lbl, "unit": u,
                          "seec": r["seec"], "kwh": r["kwh"],
                          "product": r["product"]})

    note = None
    if not blocks:
        note = ("Tidak ada data SEEC per %s dalam rentang %s s/d %s."
                % (ilbl.lower(), _fmt_day(dari), _fmt_day(sampai)))
    # Kartu = N jam terakhir per grup (user 9 Des 2026: "1 jam = 1 jam
    # terakhir, 6 jam = 6 jam terakhir"). Jendela trailing berakhir
    # di jam terakhir yang ada datanya untuk grup itu -- BUKAN blok
    # kalender terakhir. Sebelumnya kartu memakai blok terakhir global
    # (blocks[-1]); bila blok itu belum ada datanya untuk grup yang
    # dibuka (mis. jam 18:00 baru ada baris Tuban 3/4, Tuban 2 belum),
    # semua kartu grup itu tampil Stop + "?" padahal datanya ada di
    # blok sebelumnya. Tren/tabel di bawah tetap memakai blok kalender.
    # Unit yang tidak punya satu pun baris di jendela tidak masuk
    # latest_block (kartunya tetap "?" seperti sebelumnya); unit yang
    # ada barisnya tapi product 0 tetap masuk dengan angka 0.
    hourly = {}
    for r in rows:
        try:
            dt = (datetime.datetime.strptime(r["tanggal"], "%Y-%m-%d")
                  + datetime.timedelta(hours=int(r["jam"])))
        except (KeyError, TypeError, ValueError):
            continue
        e = hourly.setdefault(dt, {}).setdefault(
            r["unit"], [0.0, 0.0])
        e[0] += r.get("kwh") or 0.0
        e[1] += r.get("product_ton") or 0.0
    latest_block = {}
    latest_blok_lbl = {}
    for gname, gunits in GROUPS:
        gset = set(gunits)
        cand = [dt for dt, m in hourly.items()
                if any(u in m for u in gset)]
        if not cand:
            continue
        h = max(cand)
        win = [h - datetime.timedelta(hours=i)
               for i in range(interval - 1, -1, -1)]
        t0 = win[0]
        t1 = h + datetime.timedelta(hours=1)
        latest_blok_lbl[gname] = ("%s %s-%s"
                                  % (t0.strftime("%d-%m"),
                                     t0.strftime("%H:%M"),
                                     t1.strftime("%H:%M")))
        for u in gunits:
            if not any(u in hourly.get(d, {}) for d in win):
                continue
            kwh = sum(hourly.get(d, {}).get(u, (0.0, 0.0))[0]
                      for d in win)
            prod = sum(hourly.get(d, {}).get(u, (0.0, 0.0))[1]
                       for d in win)
            seec = (kwh / prod) if prod and prod > 0 else None
            if (seec is not None and u in CORR_UNITS
                    and 0.0 < seec < 1.0):
                seec = 0.0  # CORR RM 3: 0 < SEEC < 1 -> 0,00
            latest_block[u] = {"seec": seec, "kwh": kwh,
                               "product": prod}
    return dict(base, ok=True, seec_charts=seec_charts,
                kwh_charts=kwh_charts, table=table, page=page,
                pages=pages, blok_lbl=blok_lbl, note=note,
                latest_block=latest_block,
                latest_blok_lbl=latest_blok_lbl)


# ------------------------------------------------------------------ Product
def _section_tuban(name):
    """Nama section -> 'tuban1' / 'tuban2' / None (sama dgn prod_data)."""
    n = (name or "").upper()
    if "TUBAN 1" in n:
        return "tuban1"
    if "TUBAN 2" in n:
        return "tuban2"
    if "NCM" in n or "ATOX" in n or "NEW COAL" in n:
        return "tuban1"
    m = re.search(r"(\d+)\s*$", n)
    if not m:
        return None
    num = int(m.group(1))
    if "FINISH" in n or re.search(r"\bFM\b", n):
        if num in (1, 2, 9):
            return "tuban1"
        if num in (3, 4):
            return "tuban2"
        return None
    if num == 1:
        return "tuban1"
    if num == 2:
        return "tuban2"
    return None


def _section_rank(name):
    """Urutan tampil section (sama dgn Overview server)."""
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
        return (99, 0)
    m = re.search(r"(\d+)\s*$", n)
    num = int(m.group(1)) if m else 0
    rank = {"rm": 0, "kiln": 1, "cm": 2, "fm": 3,
            "limestone": 4, "clay": 5, "ncm": 6}.get(kind, 99)
    return (rank, num)


def load_product(dari_s="", sampai_s="", now=None, tuban=None,
                 section=None, need_first=True):
    """Produksi per section dari Supabase (prod_daily + prod_hourly).
    `section` (opsional) = hanya section itu yang tampil (dipakai
    halaman tren saat user klik satu section di /product).
    `need_first=False` = lewati query tanggal-terawal (untuk
    `tersedia_sejak`/`note`); dipakai halaman yang tidak menampilkan
    note (mis. Overview) supaya hemat 1 round-trip ke Supabase."""
    """Data Product Plant untuk rentang tanggal (dari prod_daily/hourly)."""
    today = (now or datetime.datetime.now()).date()
    dari = _parse_date(dari_s, today)
    sampai = _parse_date(sampai_s, today)
    if sampai < dari:
        dari, sampai = sampai, dari
    clamped = False
    if (sampai - dari).days > MAX_RANGE_DAYS - 1:
        sampai = dari + datetime.timedelta(days=MAX_RANGE_DAYS - 1)
        clamped = True
    ndays = (sampai - dari).days + 1
    day_list = [dari + datetime.timedelta(days=i) for i in range(ndays)]
    ds0 = dari.strftime("%Y-%m-%d")
    ds1 = sampai.strftime("%Y-%m-%d")
    base = {"dari": dari, "sampai": sampai, "dari_s": ds0,
            "sampai_s": ds1, "clamped": clamped, "days": day_list}

    if not _sb_ok():
        return dict(base, ok=False, error=_sb_err())
    try:
        # Satu hari sebelum rentang (untuk "kemarin" di gauge).
        dmin = (dari - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
        draw = _sb_select(
            "prod_daily", "tanggal,section,kind,total",
            [("tanggal", "gte.%s" % dmin), ("tanggal", "lte.%s" % ds1)],
            order="tanggal.asc,section.asc")
        hrow = _sb_select(
            "prod_hourly", "tanggal,jam,section,kind,total",
            [("tanggal", "eq.%s" % ds1)],
            order="jam.asc,section.asc")
        first = _sb_select("prod_daily", "tanggal",
                           {}, order="tanggal.asc", limit=1,
                           max_rows=1) \
            if need_first else []
    except RuntimeError as e:
        return dict(base, ok=False, error=str(e))

    # by_day[date][section][kind] = total ; kemarin = hari sebelum dari.
    by_day = {}
    for r in draw:
        by_day.setdefault(r["tanggal"], {}).setdefault(
            r["section"], {})[r["kind"]] = r.get("total")
    kemarin_ds = (dari - datetime.timedelta(days=1)).strftime("%Y-%m-%d")
    sections = sorted({s for d in by_day.values() for s in d},
                      key=_section_rank)
    if tuban in ("tuban1", "tuban2"):
        sections = [s for s in sections if _section_tuban(s) == tuban]
        # Section yang belum ada datanya tapi tetap ditampilkan OFF
        # (user 29 Nov 2026): RM 1 + KILN 1 (Tuban 1, data
        # belum ada) -- tampil "Stop" tanpa angka product.
        for s in STATIC_OFF.get(tuban, []):
            if s not in sections:
                sections.append(s)
        sections.sort(key=_section_rank)
    # Tren satu section saja (user klik section di /product):
    # saring ke section itu (cocokkan tanpa peduli huruf besar/kecil).
    if section:
        sec_norm = (section or "").strip().upper()
        sections = [s for s in sections if s.upper() == sec_norm]

    # Status jalan per section dari JAM TERAKHIR prod_hourly
    # (bukan total periode). FM 9 off tapi product hari ini 2 ton
    # tetap tampil Run karena running dulu = total periode > 0.
    # hrow = jam-jam tanggal terakhir (ds1). Section yang ada di
    # hrow tapi tidak ada di jam terakhir = product jam terakhir
    # 0 = tidak jalan. Section yang tidak ada di hrow sama sekali
    # -> tidak masuk dict, fallback ke total periode di loop.
    _hour_running = {}
    if hrow:
        _prod_rows = [r for r in hrow if r.get("kind") == "PRODUCT"]
        if _prod_rows:
            _jam_max = max(r["jam"] for r in _prod_rows)
            _seen = set()
            for r in _prod_rows:
                _seen.add(r["section"])
                if r["jam"] == _jam_max:
                    _hour_running[r["section"]] = bool(
                        r.get("total") and r["total"] > 0)
            for _s in _seen:
                _hour_running.setdefault(_s, False)

    gauges = []
    prod_max = None
    for s in sections:
        rows = []
        for kind in ("PRODUCT",):
            tot = None
            any_day = False
            for d in day_list:
                v = by_day.get(d.strftime("%Y-%m-%d"), {}).get(s, {}).get(kind)
                if v is not None:
                    tot = (tot or 0.0) + v
                    any_day = True
            kem = by_day.get(kemarin_ds, {}).get(s, {}).get(kind)
            label = ("Clinker Prod Today" if kind == "PRODUCT"
                     and "KILN" in s.upper()
                     else "%s %s" % (kind, s))
            rows.append({"kind": kind, "label": label, "unit": "ton",
                         "total": tot if any_day else None,
                         "kemarin": kem})
        if not any(r["total"] is not None for r in rows):
            # Section tanpa data sama sekali di rentang ini -- tetap
            # tampil bila ada baris (supaya gauge kosong konsisten).
            if not rows:
                continue
        for r in rows:
            if r["kind"] == "PRODUCT" and r["total"] is not None:
                prod_max = r["total"] if prod_max is None \
                    else max(prod_max, r["total"])
        # Status run: PRODUCT JAM TERAKHIR > 0 = jalan (bukan total
        # periode). Section yang tidak ada di data jam -> fallback
        # ke total periode (data jam tidak tersedia untuk section
        # itu).
        if s in _hour_running:
            running = _hour_running[s]
        else:
            running = any(r["kind"] == "PRODUCT"
                          and r["total"] is not None
                          and r["total"] > 0 for r in rows)
        # Stop + PRODUCT periode ini 0 = sembunyikan angka product
        # (kartu cuma tampil "Section Stop").
        prod_total = next((r["total"] for r in rows
                           if r["kind"] == "PRODUCT"), None)
        hide_product = (not running) and (prod_total is None
                                          or prod_total == 0)
        gauges.append({"section": s, "rows": rows, "running": running,
                       "hide_product": hide_product})

    # Grafik produksi per jam: hari terakhir rentang, seri PRODUCT.
    # (user 29 Nov 2026) Tren KUMULATIF Product Today per jam -- bukan
    # laju per jam. Tiap titik = total produk dari 00:00 s/d jam itu,
    # jadi garis naik terus sepanjang hari.
    jam_day = sampai
    h0 = datetime.datetime(
        jam_day.year, jam_day.month, jam_day.day).timestamp()
    by_hour = {}
    for r in hrow:
        if r.get("kind") != "PRODUCT":
            continue
        by_hour.setdefault(r["section"], {})[r["jam"]] = r.get("total")
    hourly_series = []
    for s in sections:
        pts = []
        cum = 0.0
        for h in sorted(by_hour.get(s, {})):
            v = by_hour[s][h]
            if v is not None:
                cum += v
                pts.append((h0 + h * 3600, round(cum, DEC_TON)))
        if not pts:
            continue
        pts.sort()
        span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                  if len(pts) > 1 else 0)
        vals = [v for _, v in pts]
        hourly_series.append({
            "key": "prod_%s" % s, "label": s, "decimals": DEC_TON,
            "color": PALETTE[len(hourly_series) % len(PALETTE)],
            "points": pts, "segments": _segments(pts, span_b),
            # Kumulatif: last = total hari ini = nilai akhir.
            "last": vals[-1] if vals else None,
            "total": vals[-1] if vals else None,
            "max": vals[-1] if vals else None,
            "max_ts": (pts[-1][0] if vals else None),
        })
    hours_with_data = len({int((ts - h0) // 3600)
                           for s in hourly_series for ts, _ in s["points"]})

    def _chart_block(chart, span):
        all_pts = [(ts, v) for s in chart["series"]
                   for seg in s["segments"] for ts, v in seg]
        plot = None
        if all_pts:
            plot = {
                "geom": _chart_geom(all_pts),
                "series": [{
                    "label": s["label"], "decimals": s["decimals"],
                    "color": s["color"],
                    "points": [[ts, v] for ts, v in s["points"]],
                } for s in chart["series"]],
            }
        return {"title": chart["title"], "svg": svg_chart(chart, span),
                "series": chart["series"], "plot": plot}

    hourly_chart_block = None
    if hourly_series:
        hourly_chart_block = _chart_block(
            {"title": "Tren Product Today — %s (Ton, kumulatif)"
                      % _fmt_day(jam_day),
             "series": hourly_series}, 86400)

    # Tren produksi HARIAN: seri PRODUCT per section, titik tengah hari.
    span = int(ndays * 86400)
    daily_series = []
    for s in sections:
        pts = []
        for d in day_list:
            v = by_day.get(d.strftime("%Y-%m-%d"), {}).get(s, {}).get("PRODUCT")
            if v is not None:
                pts.append((_noon_ts(d), round(v, DEC_TON)))
        if not pts:
            continue
        pts.sort()
        span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                  if len(pts) > 1 else 0)
        vals = [v for _, v in pts]
        daily_series.append({
            "key": "day_%s" % s, "label": s, "decimals": DEC_TON,
            "color": PALETTE[len(daily_series) % len(PALETTE)],
            "points": pts, "segments": _segments(pts, span_b),
            "last": vals[-1] if vals else None,
            "total": round(sum(vals), DEC_TON) if vals else None,
            "max": max(vals) if vals else None,
            "max_ts": (pts[vals.index(max(vals))][0] if vals else None),
        })
    daily_chart = None
    if daily_series:
        daily_chart = _chart_block(
            {"title": "Produksi Harian (Ton/hari)",
             "series": daily_series}, span)

    tersedia_sejak = None
    if first:
        try:
            tersedia_sejak = datetime.datetime.strptime(
                first[0]["tanggal"], "%Y-%m-%d").date()
            tersedia_sejak = datetime.datetime(
                tersedia_sejak.year, tersedia_sejak.month,
                tersedia_sejak.day).timestamp()
        except ValueError:
            tersedia_sejak = None
    note = None
    if tersedia_sejak and tersedia_sejak > datetime.datetime(
            dari.year, dari.month, dari.day).timestamp():
        note = ("Arsip produksi tersedia sejak %s — rentang ini "
                "menampilkan semua data yang ada (tanpa backfill)."
                % _fmt_full(tersedia_sejak))
    if not gauges and not hourly_series and not daily_series:
        note = ((note + " " if note else "") +
                "Tidak ada data produksi dalam rentang %s s/d %s."
                % (_fmt_day(dari), _fmt_day(sampai)))
    return dict(base, ok=True, gauges=gauges, prod_max=prod_max,
                hourly={"date": jam_day, "chart": hourly_chart_block,
                        "hours_with_data": hours_with_data},
                daily_chart=daily_chart,
                tersedia_sejak=tersedia_sejak, note=note)


# ------------------------------------------------------------------ STEC
def _norm_plant(p):
    s = (p or "").strip().lower().replace(" ", "")
    if s in ("tuban1", "t1", "1"):
        return "Tuban 1"
    if s in ("tuban2", "t2", "2"):
        return "Tuban 2"
    if s in ("tuban3", "t3", "3"):
        return "Tuban 3"
    if s in ("tuban4", "t4", "4"):
        return "Tuban 4"
    return None


def load_stec(dari_s="", sampai_s=""):
    """Data STEC (dari stec_daily). Bentuk sama dgn stec_data.load_stec.

    Rentang (dari/sampai) yang dipilih user menentukan data yang
    tampil; tren STEC + Parameter per JAM (dari stec_hourly),
    fallback harian bila belum ada data per jam.
    """
    out = {"ok": False, "error": None, "note": None, "plants": {},
           "rows": [], "dari": None, "sampai": None, "latest": None,
           "sumber": "Power BI COP_rev1",
           "diperbarui": ""}
    if not _sb_ok():
        out["error"] = _sb_err()
        return out
    try:
        rows = _sb_select(
            "stec_daily",
            "tanggal,plant,parameter,fuel,fusion,fusion_atas,"
            "fusion_bawah,produksi,batubara,af,ido,temp_exit,tad,co",
            {}, order="tanggal.desc,plant.asc")
    except RuntimeError as e:
        out["error"] = str(e)
        return out
    if not rows:
        out["error"] = ("Tabel stec_daily masih kosong -- jalankan "
                        "sync_to_supabase.py di server plant.")
        return out

    clean = []
    for r in rows:
        d = _parse_date(r.get("tanggal"), None)
        plant = _norm_plant(r.get("plant"))
        if d is None or plant is None:
            continue
        clean.append({
            "tanggal": d, "tanggal_s": d.strftime("%Y-%m-%d"),
            "tanggal_lbl": _fmt_day(d), "plant": plant,
            "parameter": r.get("parameter"), "fuel": r.get("fuel"),
            "fusion": r.get("fusion"),
            "fusion_atas": r.get("fusion_atas"),
            "fusion_bawah": r.get("fusion_bawah"),
            "produksi": r.get("produksi"), "batubara": r.get("batubara"),
            "af": r.get("af"), "ido": r.get("ido"),
            "temp_exit": r.get("temp_exit"), "tad": r.get("tad"),
            "co": r.get("co"),
        })
    if not clean:
        out["error"] = "stec_daily tidak berisi baris yang valid."
        return out
    clean.sort(key=lambda r: (r["tanggal"], r["plant"]), reverse=True)
    latest = max(r["tanggal"] for r in clean)
    out["latest"] = latest
    out["latest_s"] = latest.strftime("%Y-%m-%d")
    out["latest_lbl"] = _fmt_day(latest)
    # Jam sync terakhir (dari sync_meta, ditulis sync_to_supabase.py).
    _st = _sync_times().get("stec_daily")
    out["diperbarui"] = _fmt_sync(_st) if _st else ""
    for plant in PLANTS:
        cand = [r for r in clean if r["plant"] == plant]
        if cand:
            out["plants"][plant] = cand[0]
    dari = _parse_date(dari_s, latest - datetime.timedelta(days=6))
    sampai = _parse_date(sampai_s, latest)
    if dari > sampai:
        dari, sampai = sampai, dari
    if (sampai - dari).days > MAX_RANGE_DAYS - 1:
        dari = sampai - datetime.timedelta(days=MAX_RANGE_DAYS - 1)
        out["note"] = "Rentang dibatasi %d hari." % MAX_RANGE_DAYS
    out["dari7_s"] = (latest - datetime.timedelta(days=6)) \
        .strftime("%Y-%m-%d")
    out["dari30_s"] = (latest - datetime.timedelta(days=29)) \
        .strftime("%Y-%m-%d")
    # --- Tren STEC (user 29 Nov 2026, ala "STEC by Plant" PBI) ---
    # UTAMA: per JAM dari stec_hourly (24 titik/hari, persis PBI).
    # Fallback: per hari dari stec_daily bila belum ada data hourly.
    # Nilai fusion None / <= 0 (kiln stop, mis. Tuban 1 = 0 sepanjang
    # 2026) dilewat supaya garis tidak datar di 0.
    # Parameter (Temp/TAD/CO) juga per JAM dari stec_hourly
    # (user 30 Nov 2026: jarak antar titik tren = 1 jam).
    fetch_dari, fetch_sampai = dari, sampai
    hourly_pts = {}  # plant -> [(ts, fusion)]
    hourly_param = {}  # plant -> [(ts, temp, tad, co)]
    try:
        hrows = _sb_select(
            "stec_hourly", "tanggal,jam,plant,fusion,temp_exit,tad,co",
            [("tanggal", "gte.%s" % fetch_dari.strftime("%Y-%m-%d")),
             ("tanggal", "lte.%s" % fetch_sampai.strftime("%Y-%m-%d"))],
            order="tanggal.asc,jam.asc")
    except RuntimeError:
        # Kolom temp/tad/co belum ada (migrasi belum jalan) -- ambil
        # fusion saja supaya tren STEC tetap per jam; Parameter
        # fallback ke harian dari stec_daily.
        try:
            hrows = _sb_select(
                "stec_hourly", "tanggal,jam,plant,fusion",
                [("tanggal", "gte.%s" % fetch_dari.strftime("%Y-%m-%d")),
                 ("tanggal", "lte.%s" % fetch_sampai.strftime("%Y-%m-%d"))],
                order="tanggal.asc,jam.asc")
        except RuntimeError:
            hrows = []
    for r in (hrows or []):
        d = _parse_date(r.get("tanggal"), None)
        plant = _norm_plant(r.get("plant"))
        if d is None or plant is None:
            continue
        try:
            jam = int(r.get("jam"))
            v = float(r.get("fusion"))
        except (TypeError, ValueError):
            continue
        if v <= 0 or not (0 <= jam <= 23):
            continue
        ts = datetime.datetime(
            d.year, d.month, d.day, jam).timestamp()
        hourly_pts.setdefault(plant, []).append((ts, round(v, 2)))
        try:
            _t = float(r.get("temp_exit"))
            _ta = float(r.get("tad"))
            _c = float(r.get("co"))
        except (TypeError, ValueError):
            continue
        hourly_param.setdefault(plant, []).append(
            (ts, round(_t, 2), round(_ta, 2), round(_c, 4)))
    out["dari"] = dari
    out["sampai"] = sampai
    out["dari_s"] = dari.strftime("%Y-%m-%d")
    out["sampai_s"] = sampai.strftime("%Y-%m-%d")
    out["dari_lbl"] = _fmt_day(dari)
    out["sampai_lbl"] = _fmt_day(sampai)
    out["rows"] = [r for r in clean if dari <= r["tanggal"] <= sampai]
    ndays = (sampai - dari).days + 1
    span = int(ndays * 86400)
    stec_series = []
    for plant in PLANTS:
        pts = hourly_pts.get(plant)
        if not pts:
            # Fallback harian (titik tengah hari).
            pts = []
            for r in out["rows"]:
                if r["plant"] != plant:
                    continue
                v = r.get("fusion")
                if v is None:
                    continue
                try:
                    v = float(v)
                except (TypeError, ValueError):
                    continue
                if v <= 0:
                    continue
                pts.append((_noon_ts(r["tanggal"]), round(v, 2)))
        if not pts:
            continue
        pts.sort()
        span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                  if len(pts) > 1 else 0)
        vals = [v for _, v in pts]
        stec_series.append({
            "key": "stec_%s" % plant, "label": plant, "decimals": 2,
            "color": PALETTE[len(stec_series) % len(PALETTE)],
            "points": pts, "segments": _segments(pts, span_b),
            "last": vals[-1] if vals else None,
            "total": None,
            "max": max(vals) if vals else None,
            "max_ts": (pts[vals.index(max(vals))][0] if vals else None),
        })
    # Tren per plant (tab Tuban 1 / Tuban 2, user 29 Nov 2026): satu
    # chart per plant (satu seri), bukan lagi gabungan "STEC by Plant".
    out["plant_charts"] = {}
    for s in stec_series:
        _chart = {"title": "STEC %s — %s s/d %s (kCal/kg klinker)"
                           % (s["label"], _fmt_day(dari),
                              _fmt_day(sampai)),
                  "series": [s]}
        all_pts = [(ts, v) for seg in s["segments"] for ts, v in seg]
        plot = None
        if all_pts:
            plot = {
                "geom": _chart_geom(all_pts),
                "series": [{
                    "label": s["label"], "decimals": s["decimals"],
                    "color": s["color"],
                    "points": [[ts, v] for ts, v in s["points"]],
                }],
            }
        out["plant_charts"][s["label"]] = {
            "title": _chart["title"],
            "svg": svg_chart(_chart, span),
            "series": [s], "plot": plot}
    # --- Parameter (Temp Exit / TAD / CO) per plant (user 29 Nov 2026) ---
    # Sumber: halaman STEC COP_rev1 (bukan GoPO) — rata-rata harian.
    # Kartu = nilai terbaru yang ada; tren = harian dari stec_daily.
    # Suhu (Temp+TAD, °C) dan CO dipisah karena skalanya jauh beda.
    out["param_latest"] = {}
    for plant in PLANTS:
        cand = [r for r in clean if r["plant"] == plant
                and r.get("temp_exit") is not None]
        if cand:
            out["param_latest"][plant] = cand[0]
    out["param_charts"] = {}
    for plant in PLANTS:
        prows = [r for r in out["rows"] if r["plant"] == plant]
        # Titik per JAM dari stec_hourly bila ada (user 30 Nov 2026:
        # jarak antar titik tren = 1 jam); fallback harian dari
        # stec_daily bila hourly belum berisi temp/tad/co.
        hparam = hourly_param.get(plant)
        if not prows and not hparam:
            continue

        def _mk_series(key, label, field, decimals, color):
            pts = []
            if hparam:
                idx = {"temp_exit": 1, "tad": 2, "co": 3}[field]
                for p in hparam:
                    pts.append((p[0], round(p[idx], decimals)))
            else:
                for r in prows:
                    v = r.get(field)
                    if v is None:
                        continue
                    try:
                        v = float(v)
                    except (TypeError, ValueError):
                        continue
                    pts.append((_noon_ts(r["tanggal"]), round(v, decimals)))
            if not pts:
                return None
            pts.sort()
            span_b = ((pts[-1][0] - pts[0][0]) / max(1, len(pts) - 1)
                      if len(pts) > 1 else 0)
            vals = [v for _, v in pts]
            return {"key": key, "label": label, "decimals": decimals,
                    "color": color, "points": pts,
                    "segments": _segments(pts, span_b),
                    "last": vals[-1] if vals else None,
                    "total": None,
                    "max": max(vals) if vals else None,
                    "max_ts": (pts[vals.index(max(vals))][0]
                               if vals else None)}

        def _mk_chart(title, series):
            _ch = {"title": title, "series": series}
            _all = [(ts, v) for s in series for seg in s["segments"]
                    for ts, v in seg]
            _plot = None
            if _all:
                _plot = {"geom": _chart_geom(_all),
                         "series": [{"label": s["label"],
                                     "decimals": s["decimals"],
                                     "color": s["color"],
                                     "points": [[ts, v] for ts, v in s["points"]]}
                                    for s in series]}
            return {"title": title, "svg": svg_chart(_ch, span),
                    "series": series, "plot": _plot}

        # Satu tren untuk 3 parameter (user 29 Nov 2026): CO memang
        # kecil jadi garisnya rata di bawah — tidak apa-apa, yang
        # penting nilainya bisa di-track trennya.
        charts = {}
        all3 = [s for s in (
            _mk_series("temp_%s" % plant, "Preheater Exit Temp",
                       "temp_exit", 2, PALETTE[0]),
            _mk_series("tad_%s" % plant, "TAD Temperature",
                       "tad", 2, PALETTE[1]),
            _mk_series("co_%s" % plant, "Preheater Exit CO",
                       "co", 4, PALETTE[2])) if s]
        if all3:
            charts["all"] = _mk_chart(
                "Parameter %s — %s s/d %s"
                % (plant, _fmt_day(dari), _fmt_day(sampai)), all3)
        if charts:
            out["param_charts"][plant] = charts
    out["ok"] = True
    return out
