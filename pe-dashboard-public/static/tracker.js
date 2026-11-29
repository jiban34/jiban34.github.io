/* tren-tracker: pelacak nilai pada grafik (garis vertikal +
   horizontal + tooltip). Inline tulisan sendiri, tanpa library
   eksternal. Tanpa JS, halaman tetap tampil seperti biasa (grafik +
   tab + rentang jalan) karena elemen garis/tooltip hanya dibuat
   oleh skrip ini. Dipakai semua halaman yang menampilkan .tren-chart
   dengan data <script class="tren-points"> (JSON geom + series). */
(function () {
  function pad2(n) { return (n < 10 ? "0" : "") + n; }
  function fmtDT(ts) {
    var d = new Date(ts * 1000);
    return pad2(d.getDate()) + "-" + pad2(d.getMonth() + 1) + "-" +
      d.getFullYear() + " " + pad2(d.getHours()) + ":" +
      pad2(d.getMinutes());
  }
  function fmtVal(v, dec) {
    if (v === null || v === undefined) return "❓";
    return v.toFixed(dec);
  }
  /* Indeks titik terdekat terhadap waktu t; pts terurut naik menurut
     ts. Seri kosong -> -1. Seri imbang jarak -> indeks lebih awal. */
  function snapIdx(pts, t) {
    if (!pts.length) return -1;
    var lo = 0, hi = pts.length - 1;
    while (lo < hi) {
      var mid = (lo + hi + 1) >> 1;
      if (pts[mid][0] <= t) lo = mid; else hi = mid - 1;
    }
    var best = lo;
    if (lo + 1 < pts.length &&
        Math.abs(pts[lo + 1][0] - t) < Math.abs(pts[lo][0] - t)) {
      best = lo + 1;
    }
    return best;
  }
  function setup(box) {
    var dataEl = box.querySelector("script.tren-points");
    if (!dataEl) return;
    var data;
    try { data = JSON.parse(dataEl.textContent); } catch (e) { return; }
    var svg = box.querySelector("svg");
    if (!svg || !data.series || !data.series.length) return;
    var g = data.geom;
    var W = g.width, H = g.height;
    var plotW = W - g.pad_l - g.pad_r, plotH = H - g.pad_t - g.pad_b;
    function mkLine() {
      var ln = document.createElementNS(svg.namespaceURI, "line");
      ln.setAttribute("stroke", "#1e1b4b");
      ln.setAttribute("stroke-width", "1.5");
      ln.setAttribute("stroke-dasharray", "5,4");
      ln.style.pointerEvents = "none";
      ln.style.display = "none";
      svg.appendChild(ln);
      return ln;
    }
    var vLine = mkLine(), hLine = mkLine();
    var tip = document.createElement("div");
    tip.className = "tren-tip";
    box.appendChild(tip);
    function sx(ts) {
      return g.pad_l + (ts - g.x0) / (g.x1 - g.x0) * plotW;
    }
    function sy(v) {
      return g.pad_t + (1 - (v - g.y0) / (g.y1 - g.y0)) * plotH;
    }
    function hide() {
      vLine.style.display = "none";
      hLine.style.display = "none";
      tip.style.display = "none";
    }
    function showAt(clientX, clientY) {
      var rect = svg.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      var vx = (clientX - rect.left) / rect.width * W;
      if (vx < g.pad_l || vx > g.pad_l + plotW) { hide(); return; }
      var t = g.x0 + (vx - g.pad_l) / plotW * (g.x1 - g.x0);
      var tSnap = null, vSnap = null, bestD = null;
      data.series.forEach(function (s) {
        var i = snapIdx(s.points, t);
        if (i < 0) return;
        var d = Math.abs(s.points[i][0] - t);
        if (bestD === null || d < bestD) {
          bestD = d; tSnap = s.points[i][0]; vSnap = s.points[i][1];
        }
      });
      if (tSnap === null) { hide(); return; }
      var x = sx(tSnap), y = sy(vSnap);
      vLine.setAttribute("x1", x); vLine.setAttribute("x2", x);
      vLine.setAttribute("y1", g.pad_t);
      vLine.setAttribute("y2", g.pad_t + plotH);
      vLine.style.display = "";
      hLine.setAttribute("x1", g.pad_l);
      hLine.setAttribute("x2", g.pad_l + plotW);
      hLine.setAttribute("y1", y); hLine.setAttribute("y2", y);
      hLine.style.display = "";
      var html = "<b>" + fmtDT(tSnap) + "</b>";
      data.series.forEach(function (s) {
        var i = snapIdx(s.points, tSnap);
        var val = i < 0 ? null : s.points[i][1];
        html += "<br><span style=\"color:" + s.color + "\">●</span> " +
          s.label + ": <b>" + fmtVal(val, s.decimals) + "</b>";
      });
      tip.innerHTML = html;
      tip.style.display = "block";
      var tw = tip.offsetWidth, th = tip.offsetHeight;
      var px = x / W * rect.width, py = y / H * rect.height;
      var boxRect = box.getBoundingClientRect();
      var ox = rect.left - boxRect.left, oy = rect.top - boxRect.top;
      var left = ox + px + 14;
      if (px > rect.width * 0.6) left = ox + px - tw - 14;
      if (left < 0) left = 0;
      if (left + tw > box.clientWidth) left = box.clientWidth - tw;
      if (left < 0) left = 0;
      var top = oy + py - th / 2;
      if (top < 0) top = 0;
      if (top + th > box.clientHeight) top = box.clientHeight - th;
      if (top < 0) top = 0;
      tip.style.left = left + "px";
      tip.style.top = top + "px";
    }
    svg.addEventListener("mousemove", function (ev) {
      showAt(ev.clientX, ev.clientY);
    });
    svg.addEventListener("mouseleave", hide);
    svg.addEventListener("touchstart", function (ev) {
      if (ev.touches.length) {
        showAt(ev.touches[0].clientX, ev.touches[0].clientY);
      }
    }, { passive: true });
    svg.addEventListener("touchmove", function (ev) {
      if (ev.touches.length) {
        showAt(ev.touches[0].clientX, ev.touches[0].clientY);
      }
    }, { passive: true });
    svg.addEventListener("touchend", hide);
    svg.addEventListener("touchcancel", hide);
  }
  document.querySelectorAll(".tren-chart").forEach(setup);
})();
