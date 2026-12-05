"""chart.py -- grafik SVG server-side untuk PE Dashboard.

Diambil dari tren_scanner_routes.py (wa-dashboard, update175): svg_chart()
+ helpers-nya, tanpa dependensi CDN (harus jalan offline lewat tunnel SSH).
Ditambah: donut_chart() dan gauge_chart() untuk halaman Overview
(gaya Palantir tactical: garis seri terang di canvas gelap, grid
hairline, teks sumbu silver; semua SVG server-side, tanpa JavaScript
dan tanpa library eksternal).
"""

import datetime
import math

MAX_POINTS = 240
GAP_MIN_S = 300  # jeda > ini (atau > 3x lebar bucket) = garis putus

# Palet seri grafik -- urutan hue SAMA seperti palet lama (pemetaan
# seri->warna tidak berubah), tapi nadanya diterangkan supaya terbaca
# di canvas gelap. Seri = data, jadi warnanya fungsional, bukan dekorasi.
PALETTE = ["#ef5350", "#64b5f6", "#81c784", "#ffb74d", "#ba68c8",
           "#4dd0e1", "#ff8a65", "#7986cb", "#aed581", "#f06292"]

# Aksen Palantir: Forest Green HANYA dot penanda; jarum gauge putih,
# garis target silver. GREEN/AMBER/RED semantik data, TIDAK diubah.
ACCENT = "#2b5945"
ACCENT2 = "#aaaaaa"
ACCENT3 = "#767676"
GREEN = "#16a34a"
AMBER = "#d97706"
RED = "#dc2626"


def _fmt(v, dec):
    """Angka -> string desimal tetap (1 desimal suhu/meter, 2 slip/RPM)."""
    if v is None:
        return "❓"
    return ("%.*f" % (dec, v))


def _fmt_ts(ts, span):
    """Epoch -> label sumbu/waktu (server-local, sama dgn dashboard)."""
    dt = datetime.datetime.fromtimestamp(ts)
    if span > 24 * 3600:
        return dt.strftime("%d-%m %H:%M")
    return dt.strftime("%H:%M")


def _fmt_full(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%d-%m-%Y %H:%M")


def _bucket(points, agg_max):
    """Downsampling: points [(ts, val)] non-None -> <= MAX_POINTS.

    hs_temp memakai MAX per bucket (peak tidak hilang); seri lain
    MEAN. Timestamp bucket = ts pertama di bucket itu.
    """
    if len(points) <= MAX_POINTS:
        return points
    width = -(-len(points) // MAX_POINTS)  # ceil
    out = []
    for i in range(0, len(points), width):
        chunk = points[i:i + width]
        vals = [v for _, v in chunk]
        out.append((chunk[0][0],
                    max(vals) if agg_max else sum(vals) / len(vals)))
    return out


def _segments(points, bucket_span):
    """Pecah points jadi segmen garis; putus bila jeda > ambang.

    Ambang = max(5 menit, 3x lebar bucket) — jeda lebih besar artinya
    sampler/influx sempat berhenti, bukan data yang hilang sebaris.
    """
    thresh = max(GAP_MIN_S, 3 * bucket_span) if bucket_span else GAP_MIN_S
    segs, cur, prev = [], [], None
    for ts, v in points:
        if prev is not None and ts - prev > thresh:
            if len(cur) >= 2:
                segs.append(cur)
            elif len(cur) == 1:
                segs.append(cur)
            cur = []
        cur.append((ts, v))
        prev = ts
    if cur:
        segs.append(cur)
    return segs


def _chart_geom(all_pts, width=920, height=300):
    """Geometri plot SVG (dipakai svg_chart + embed data tracker)."""
    pad_l, pad_r, pad_t, pad_b = 64, 16, 18, 34
    xs = [p[0] for p in all_pts]
    ys = [p[1] for p in all_pts]
    x0, x1 = min(xs), max(xs)
    y0, y1 = min(ys), max(ys)
    if y1 - y0 < 1e-9:
        y0, y1 = y0 - 1, y1 + 1
    pad = (y1 - y0) * 0.1
    y0, y1 = y0 - pad, y1 + pad
    # Sumbu Y jangan turun di bawah 0 bila semua nilai >= 0 (produk
    # kumulatif / SEEC / STEC tidak pernah negatif) — user 29 Nov 2026.
    if min(ys) >= 0:
        y0 = max(0.0, y0)
    if x1 - x0 < 1e-9:
        x0, x1 = x0 - 60, x1 + 60
    return {"x0": x0, "x1": x1, "y0": y0, "y1": y1,
            "pad_l": pad_l, "pad_r": pad_r, "pad_t": pad_t, "pad_b": pad_b,
            "width": width, "height": height}


def svg_chart(chart, span, width=920, height=300):
    """Satu grafik SVG server-rendered (tanpa JS, tanpa CDN).

    chart: {title, series: [{label, color, decimals, segments}]}.
    Seri tanpa titik -> pesan kecil di dalam SVG, bukan SVG kosong.
    """
    pad_l, pad_r, pad_t, pad_b = 64, 16, 18, 34
    plot_w, plot_h = width - pad_l - pad_r, height - pad_t - pad_b
    all_pts = [(ts, v) for s in chart["series"]
               for seg in s["segments"] for ts, v in seg]
    dec = chart["series"][0]["decimals"] if chart["series"] else 1
    title = chart["title"]
    if not all_pts:
        return ('<svg viewBox="0 0 %d %d" width="100%%" '
                'xmlns="http://www.w3.org/2000/svg" role="img" '
                'aria-label="%s (tidak ada data)">'
                '<text x="16" y="30" font-size="15" fill="#aaaaaa">'
                'Tidak ada data untuk grafik ini.</text></svg>'
                % (width, height, title))
    g = _chart_geom(all_pts, width, height)
    x0, x1, y0, y1 = g["x0"], g["x1"], g["y0"], g["y1"]

    def sx(ts):
        return pad_l + (ts - x0) / (x1 - x0) * plot_w

    def sy(v):
        return pad_t + (1 - (v - y0) / (y1 - y0)) * plot_h

    parts = ['<svg viewBox="0 0 %d %d" width="100%%" '
             'xmlns="http://www.w3.org/2000/svg" role="img" '
             'aria-label="%s">' % (width, height, title)]
    for i in range(5):
        yv = y0 + (y1 - y0) * i / 4
        y = sy(yv)
        parts.append('<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" '
                     'stroke="rgba(170,170,170,0.20)" stroke-width="1"/>' % (
                         pad_l, y, pad_l + plot_w, y))
        parts.append('<text x="%d" y="%.1f" font-size="12" fill="#aaaaaa" '
                     'text-anchor="end">%s</text>' % (
                         pad_l - 6, y + 4, _fmt(yv, dec)))
    for frac in (0.0, 0.5, 1.0):
        ts = x0 + (x1 - x0) * frac
        x = sx(ts)
        parts.append('<text x="%.1f" y="%d" font-size="12" fill="#aaaaaa" '
                     'text-anchor="middle">%s</text>' % (
                         x, height - 8, _fmt_ts(ts, span)))
    for s in chart["series"]:
        for seg in s["segments"]:
            if len(seg) == 1:
                ts, v = seg[0]
                parts.append('<circle cx="%.1f" cy="%.1f" r="4" '
                             'fill="%s"/>' % (sx(ts), sy(v), s["color"]))
                continue
            pts = " ".join("%.1f,%.1f" % (sx(ts), sy(v)) for ts, v in seg)
            parts.append('<polyline points="%s" fill="none" '
                         'stroke="%s" stroke-width="3.5" '
                         'stroke-linejoin="round"/>' % (pts, s["color"]))
    lx, ly = pad_l, 16
    for s in chart["series"]:
        parts.append('<rect x="%d" y="%d" width="12" height="12" '
                     'fill="%s"/>' % (lx, ly - 10, s["color"]))
        parts.append('<text x="%d" y="%d" font-size="13" fill="#e8e8e8">'
                     '%s</text>' % (lx + 18, ly, s["label"]))
        lx += 18 + 8 * len(s["label"]) + 44
    parts.append("</svg>")
    return "".join(parts)


def donut_chart(segments, width=280, height=280, center_label="",
                center_value=""):
    """Donut chart SVG server-side.

    segments: [(label, value, color)] -- nilai <= 0 diabaikan.
    Persentase dihitung dari total. Label + % ditampilkan sebagai
    legenda HTML di template (bukan di dalam SVG), supaya tetap
    terbaca di layar kecil.
    """
    segs = [(l, v, c) for l, v, c in segments if v and v > 0]
    cx, cy, r, hole = width / 2, height / 2, min(width, height) / 2 - 12, 0.58
    if not segs:
        return ('<svg viewBox="0 0 %d %d" width="100%%" '
                'xmlns="http://www.w3.org/2000/svg" role="img">'
                '<text x="16" y="30" font-size="15" fill="#aaaaaa">'
                'Tidak ada data.</text></svg>' % (width, height))
    total = sum(v for _, v, _ in segs)
    parts = ['<svg viewBox="0 0 %d %d" width="100%%" '
             'xmlns="http://www.w3.org/2000/svg" role="img" '
             'aria-label="Donut chart">' % (width, height)]
    a0 = -math.pi / 2
    for label, v, color in segs:
        frac = v / total
        a1 = a0 + frac * 2 * math.pi
        large = 1 if frac > 0.5 else 0
        x0, y0 = cx + r * math.cos(a0), cy + r * math.sin(a0)
        x1, y1 = cx + r * math.cos(a1), cy + r * math.sin(a1)
        xi0, yi0 = cx + r * hole * math.cos(a1), cy + r * hole * math.sin(a1)
        xi1, yi1 = cx + r * hole * math.cos(a0), cy + r * hole * math.sin(a0)
        parts.append(
            '<path d="M %.1f %.1f A %.1f %.1f 0 %d 1 %.1f %.1f '
            'L %.1f %.1f A %.1f %.1f 0 %d 0 %.1f %.1f Z" fill="%s">'
            '<title>%s: %.1f%%</title></path>' % (
                x0, y0, r, r, large, x1, y1,
                xi0, yi0, r * hole, r * hole, large, xi1, yi1,
                color, label, frac * 100))
        a0 = a1
    if center_label or center_value:
        parts.append('<text x="%.1f" y="%.1f" font-size="13" fill="#aaaaaa" '
                     'text-anchor="middle">%s</text>' % (
                         cx, cy - 4, center_label))
        parts.append('<text x="%.1f" y="%.1f" font-size="20" fill="#f2f3f3" '
                     'text-anchor="middle" font-weight="bold">%s</text>' % (
                         cx, cy + 20, center_value))
    parts.append("</svg>")
    return "".join(parts)


def gauge_chart(value, vmin, vmax, zones, width=300, height=180,
                unit="", target=None, value_text=None):
    """Gauge setengah lingkaran SVG server-side.

    value: nilai jarum (None -> gauge kosong). zones: [(sampai_frac,
    color)] -- pita warna dari kiri (0) ke kanan (1), frac kumulatif.
    target: garis target (nilai absolut) bila ada.
    value_text: bila diisi, teks tengah memakai ini (bukan nilai
    terformat) -- mis. '3.600' untuk tonase product.
    """
    cx, cy, r = width / 2, height - 18, min(width / 2, height - 24) - 6
    parts = ['<svg viewBox="0 0 %d %d" width="100%%" '
             'xmlns="http://www.w3.org/2000/svg" role="img" '
             'aria-label="Gauge">' % (width, height)]
    # Pita zona (busur tebal).
    a_start = math.pi  # kiri
    prev_frac = 0.0
    for frac, color in zones:
        a0 = a_start - prev_frac * math.pi
        a1 = a_start - frac * math.pi
        x0, y0 = cx + r * math.cos(a0), cy - r * math.sin(a0)
        x1, y1 = cx + r * math.cos(a1), cy - r * math.sin(a1)
        large = 1 if (frac - prev_frac) > 0.5 else 0
        parts.append('<path d="M %.1f %.1f A %.1f %.1f 0 %d 1 %.1f %.1f" '
                     'fill="none" stroke="%s" stroke-width="16" '
                     'stroke-linecap="butt"/>' % (
                         x0, y0, r, r, large, x1, y1, color))
        prev_frac = frac
    # Garis target.
    if target is not None and vmax > vmin:
        tf = (target - vmin) / (vmax - vmin)
        tf = max(0.0, min(1.0, tf))
        ta = a_start - tf * math.pi
        tx0, ty0 = cx + (r - 12) * math.cos(ta), cy - (r - 12) * math.sin(ta)
        tx1, ty1 = cx + (r + 12) * math.cos(ta), cy - (r + 12) * math.sin(ta)
        parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" '
                     'stroke="#aaaaaa" stroke-width="2.5"/>' % (
                         tx0, ty0, tx1, ty1))
    # Jarum.
    if value is not None and vmax > vmin:
        vf = (value - vmin) / (vmax - vmin)
        vf = max(0.0, min(1.0, vf))
        va = a_start - vf * math.pi
        nx, ny = cx + (r - 22) * math.cos(va), cy - (r - 22) * math.sin(va)
        parts.append('<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" '
                     'stroke="#f2f3f3" stroke-width="3.5" '
                     'stroke-linecap="round"/>' % (cx, cy, nx, ny))
        parts.append('<circle cx="%.1f" cy="%.1f" r="7" fill="#f2f3f3"/>' % (
            cx, cy))
    # Label min/max/nilai (gaya Indonesia: koma desimal).
    parts.append('<text x="14" y="%d" font-size="12" fill="#aaaaaa">%s</text>' % (
        height - 4, _fmt(vmin, 0).replace(".", ",")))
    parts.append('<text x="%d" y="%d" font-size="12" fill="#aaaaaa" '
                 'text-anchor="end">%s</text>' % (
                     width - 14, height - 4, _fmt(vmax, 0).replace(".", ",")))
    if value is not None:
        center = value_text if value_text is not None else (
            _fmt(value, 1).replace(".", ",") + unit)
        parts.append('<text x="%.1f" y="%.1f" font-size="22" fill="#f2f3f3" '
                     'text-anchor="middle" font-weight="bold">%s</text>' % (
                         cx, cy - 14, center))
    parts.append("</svg>")
    return "".join(parts)
