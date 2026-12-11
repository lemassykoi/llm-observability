#!/usr/bin/env python3
"""collect.py — unified collector-dash for the LLM lanes (P4, the control node).

Merged live view of BOTH lanes' proxy audit logs (laneA .231 + laneB .234):
one requests table with an Engine column + engine filter, KPI tiles and health
tiles from both lanes. Data layer: merge.py (read-only ssh tails into bounded
RAM rings — the lane boxes are never written to, and this node keeps no
durable copy). Serve layer: this process on 127.0.0.1:3121, fronted by the
nginx vhost collector.example (80 → 301 https, 443 TLS → proxy_pass).

Security posture (same family as the per-box dash, dash.py):
  * HTTP basic auth on EVERY route except /healthz (open, non-sensitive JSON
    for Kuma) and /htmx.min.js (public vendored library). Credential file =
    user$salt$scrypt-hash; plaintext one-shot INITIAL-PASS read ON the machine
    then shredded (setup-auth.py). Fail-closed without a readable auth file.
  * Per-IP brute-force throttle (15 fails -> 60 s), keyed on X-Forwarded-For
    (nginx front) falling back to the socket peer.
  * Binds LOOPBACK only — nginx is the only way in; no LAN exposure of :3121.
  * All rendered content html.escape()'d (prompts/responses are untrusted).

Live transport (handoff §15): HTMX fragment polling every ~2 s. The live
region is an outerHTML-swapped div; the server embeds a content hash ("since")
in the wrapper's hx-get — when the fragment is unchanged the server answers
204 No Content (htmx 1.9.x skips the swap on 204; it would WRAP-empty-content
on 304, so 204 is the no-swap signal here). A real If-None-Match -> 304 is
honoured too for non-HTMX clients. Vendored htmx 1.9.12 (sha256 in README).

Views:  /               merged requests table (HTMX live region)
        /frag/requests  the polled fragment (204/304/200+ETag)
        /r/<rid>        detail (+ ?tab=conv|json, conversation pagination)
        /r/<rid>/meta.json|body.json   full-record downloads
        /people         owner cards + KEY x IP cross-tab + rejects (merged)
        /health         per-lane health tiles
        /healthz        open JSON liveness (Kuma)

Stdlib-only. Python 3.10+.
"""
from __future__ import annotations
import base64
import datetime
import hashlib
import hmac
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 2026-12-07: per-engine monitor tabs DROPPED (operator: focus on core features;
# possible later revival). Removed here: MON_ENGINES config, /monitor/*,
# /frag/monitor/* and /mon/*.css routes + their handlers, and the monitor_data
# import. The monitor code itself stays in the repo: lab/monitor/, lab/vllmmon/,
# lab/monitor_data.py (+ git history); the CT services llm-monitor/llm-monitor-
# vllm were stopped + disabled the same day.

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import logs as logmod          # noqa: E402  (aggregate_records reuse)
import merge                   # noqa: E402
import render                  # noqa: E402

VERSION = "0.1"
START = time.time()

BIND = os.environ.get("COLLECT_BIND", "127.0.0.1")
PORT = int(os.environ.get("COLLECT_PORT", "3121"))
AUTH_FILE = os.environ.get("COLLECT_AUTH_FILE", "/etc/coreme-llm-collect-dash/htpasswd")
PAGE_SIZE = int(os.environ.get("COLLECT_PAGE_SIZE", "100"))
CONV_PAGE = int(os.environ.get("COLLECT_CONV_PAGE", "50"))
POLL_S = float(os.environ.get("COLLECT_POLL_S", "2"))
RING_MAX = int(os.environ.get("COLLECT_RING_MAX", "20000"))
SSH_USER = os.environ.get("COLLECT_SSH_USER", "ssh-user")
SSH_KEY = os.path.expanduser(os.environ.get("COLLECT_SSH_KEY", "~/.ssh/id_ed25519_aiops"))
CTL_DIR = os.environ.get("COLLECT_CTL_DIR", "/run/coreme-llm-collect-dash")
RANGE_DAYS = {"today": 1, "7d": 7, "30d": 30, "365d": 365}
FAIL_LIMIT, FAIL_BLOCK_S = 15, 60
HTMX_PATH = os.path.join(HERE, "htmx.min.js")

# ------------------------------------------------------------------- lanes ---
def _load_lanes():
    lanes = []
    for n in range(1, 7):
        p = f"COLLECT_LANE_{n}_"
        name = os.environ.get(p + "NAME")
        if not name:
            continue
        health = os.environ.get(p + "HEALTH")
        metrics = os.environ.get(p + "METRICS") or (
            health.replace("/healthz", "/metrics")
            if health and "/healthz" in health else None)
        lanes.append(merge.LaneTail(
            name=name,
            host=os.environ.get(p + "HOST"),
            log_dir=os.environ.get(p + "LOG_DIR", "/var/log/llm-proxy"),
            mode=os.environ.get(p + "MODE", "ssh"),
            short=os.environ.get(p + "SHORT", name.split()[0]),
            health_url=health, metrics_url=metrics,
            ssh_user=SSH_USER, ssh_key=SSH_KEY, ctl_dir=CTL_DIR,
            ring_max=RING_MAX, poll_s=POLL_S))
    return lanes

LANES = _load_lanes()
store = merge.MergedStore(LANES)
CACHE_WINDOW_S = float(os.environ.get("COLLECT_CACHE_WINDOW_S", "300"))
store.cache_window_s = CACHE_WINDOW_S

# ------------------------------------------------------------------- auth ----
AUTH = None  # (user, salt_bytes, hash_bytes); loaded in main(), SIGHUP reload

def load_auth():
    try:
        with open(AUTH_FILE) as f:
            line = f.read().strip()
        user, salt_hex, hash_hex = line.split("$")
        return user, bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except Exception as e:
        print(f"[collect] auth file unreadable/malformed: {e}", flush=True)
        return None

def check_auth(headers):
    if not AUTH:
        return False
    h = headers.get("Authorization", "") or ""
    if not h.lower().startswith("basic "):
        return False
    try:
        dec = base64.b64decode(h[6:].strip(), validate=False).decode("utf-8")
    except Exception:
        return False
    user, _, pw = dec.partition(":")
    u, salt, hx = AUTH
    if not hmac.compare_digest(user, u):
        return False
    try:
        calc = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    except Exception:
        return False
    return hmac.compare_digest(calc, hx)

_fails = {}
_fails_lock = threading.Lock()

def throttled(ip):
    with _fails_lock:
        e = _fails.get(ip)
        return bool(e and e[1] > time.time())

def note_fail(ip):
    with _fails_lock:
        c, until = _fails.get(ip, (0, 0))
        c += 1
        _fails[ip] = (c, time.time() + FAIL_BLOCK_S if c >= FAIL_LIMIT else 0)

def note_ok(ip):
    with _fails_lock:
        _fails.pop(ip, None)

# ------------------------------------------------------- lane health cache ---
_health_cache = {}   # lane.name -> (mono, dict)
_health_lock = threading.Lock()

def lane_health(lane, ttl=1.5):
    """Cached fetch of a lane proxy's OPEN /healthz (node -> LAN, no ssh)."""
    if not lane.health_url:
        return {}
    with _health_lock:
        hit = _health_cache.get(lane.name)
        if hit and time.monotonic() - hit[0] < ttl:
            return hit[1]
    try:
        with urllib.request.urlopen(lane.health_url, timeout=2.5) as r:
            data = json.load(r)
    except Exception as e:
        data = {"ok": False, "error": f"{type(e).__name__}"}
    with _health_lock:
        _health_cache[lane.name] = (time.monotonic(), data)
    return data

def lane_up(lane):
    h = lane_health(lane)
    return bool(h.get("ok")) and bool(h.get("upstream_ok"))

def lanes_html():
    """Header status strip: one dot + short name per lane.
    2026-12-10: lane names carry a light per-engine tint (readability)."""
    parts = []
    for ln in LANES:
        up = lane_up(ln)
        tint = render.engine_tint(ln.name, ln.short)
        tint_style = f' style="color:{tint}"' if tint else ""
        parts.append(f'<span class="dot {"ok" if up else "bad"}" title="{render.E(ln.name)}"></span>'
                     f'<span{tint_style}>{render.E(ln.short)}</span>')
    return "".join(parts)


def _cache_window_cell(cw):
    """KPI cache-hit cell; clamps >100% (attribution artifact) + flags it."""
    if not cw:
        return "—"
    raw = cw["rate"] * 100
    clamped = raw > 100.0
    shown = min(raw, 100.0)
    title = (f' title="CLAMPED — raw window rate {raw:.1f}% (attribution artifact)"'
             if clamped else "")
    return (f'<span style="color:{render.cache_color(shown)}"{title}>'
            + f"{shown:.1f}%" + (" ⚠" if clamped else "") + "</span>")

# ------------------------------------------------------------- fragment -----
def _frag_inputs(q):
    rng = q.get("range", "today")
    note365 = rng == "365d"          # greyed in the seg; fall back to 30d
    if note365:
        rng = "30d"
    filters = {
        "range": rng,
        "owner": (q.get("owner") or "")[:64] or None,
        "status": (q.get("status") or "")[:8] or None,
        "auth": (q.get("auth") or "")[:16] or None,
        "model": (q.get("model") or "")[:64] or None,
        "engine": (q.get("engine") or "")[:64] or None,
        "path_sub": (q.get("path") or "")[:128] or None,
        "ip_sub": (q.get("ip") or "")[:64] or None,
        "q": (q.get("q") or "")[:128] or None,
    }
    showopen = q.get("showopen") in ("1", "true", "on")
    return filters, showopen, note365

def _keep(r):
    # R1ext view filter (2026-12-07): open passthroughs are monitoring
    # traffic on open endpoints (/metrics, /v1/models) — hidden by DEFAULT
    # in the requests table (and excluded from People & IPs entirely, where
    # they carry no identity anyway). Failed open passthroughs (engine-down
    # windows) used to surface as error rows; they are engine-health signal,
    # not event audit. Auth rejects (no-key/bad-key/disabled) stay visible:
    # they are the missed-client detector. Toggle reveals the open records.
    return r.get("auth") != "open"

def build_fragment(q):
    """The polled region's inner HTML (filters + KPIs + table + pager).
    Returns (html, content_hash) — the hash is the 'since' token."""
    filters, showopen, note365 = _frag_inputs(q)
    # `range` lives in filters for the seg control, but scan_meta does not
    # take it — strip before every query (500 on 2026-12-07 when it leaked)
    sf = {k: v for k, v in filters.items() if k != "range"}
    # Calendar-anchored windows (2026-12-08): today = [00:00, now); 7d/30d =
    # N calendar days including today; the KPI prev window = the preceding
    # calendar block of equal length. Same definition as the Stats tab.
    tz = render.DISPLAY_TZ
    now_d = datetime.datetime.now(tz) if tz else datetime.datetime.now().astimezone()
    n = {"today": 1, "7d": 7, "30d": 30}[filters.get("range", "today")]
    start = (now_d - datetime.timedelta(days=n - 1)).date()
    since = datetime.datetime(start.year, start.month, start.day,
                              tzinfo=now_d.tzinfo)
    recs = store.scan_meta(days=1, since=since, **sf)
    if not showopen:
        recs = [r for r in recs if _keep(r)]
    sort = q.get("sort", "ts")
    if sort == "tokens":
        recs.sort(key=lambda r: ((r.get("usage") or {}).get("total_tokens") or 0), reverse=True)
    elif sort == "dur":
        recs.sort(key=lambda r: (r.get("wallclock_s") or 0), reverse=True)
    agg = store.aggregates(recs)
    prev_recs = store.scan_meta(days=1, since=since - datetime.timedelta(days=n),
                                until=since, **sf)
    if not showopen:
        prev_recs = [r for r in prev_recs if _keep(r)]
    prev = store.aggregates(prev_recs)
    total_range = len(store.scan_meta(days=1, since=since, **sf))
    page = max(1, int(q.get("page", "1") or 1))
    npages = max(1, -(-len(recs) // PAGE_SIZE))
    page = min(page, npages)
    window = recs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
    ok = all(lane_up(ln) for ln in LANES)
    engines = store.engines(n)
    inner = render.requests_content(store, window, agg, filters, page, npages,
                                    store.owners(n), total_range, prev, showopen,
                                    engines=engines, engine_col=True,
                                    note365=note365)
    return inner, frag_hash(inner)

def frag_hash(html):
    return hashlib.sha256(html.encode("utf-8")).hexdigest()[:16]

# --------------------------------------------------------------- handler ----
RID_RE = re.compile(r"^/r/([A-Za-z0-9_-]{1,64})(/.+)?$")

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"coreme-llm-collect-dash/{VERSION}"

    def log_message(self, *a):  # quiet; journal carries errors only
        pass

    def _client_ip(self):
        xff = self.headers.get("X-Forwarded-For", "")
        if xff:
            return xff.split(",")[0].strip()
        return self.client_address[0]

    # -- senders --
    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=(), attach=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra_keys = {k.lower() for k, _ in extra}
        if "cache-control" not in extra_keys:
            self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in extra:
            self.send_header(k, v)
        if attach:
            self.send_header("Content-Disposition", f'attachment; filename="{attach}"')
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _deny_401(self):
        self._send(401, render.error_page("authentication required", 401,
                                          lanes_html=lanes_html()),
                   extra=[("WWW-Authenticate", 'Basic realm="coreme-llm-collect-dash"')])

    # -- verbs --
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        client = self._client_ip()

        # open, non-sensitive:
        if path == "/healthz":
            return self._healthz_json()
        if path == "/htmx.min.js":
            try:
                with open(HTMX_PATH, "rb") as f:
                    data = f.read()
            except OSError:
                return self._send(404, "htmx not vendored", "text/plain")
            return self._send(200, data, "application/javascript; charset=utf-8",
                              extra=[("Cache-Control", "public, max-age=86400")])

        if throttled(client):
            return self._send(429, render.error_page(
                f"too many failed auth attempts from {client} — blocked 60 s", 429))
        if not check_auth(self.headers):
            note_fail(client)
            return self._deny_401()
        note_ok(client)

        try:
            if path == "/":
                return self._view_requests(q)
            if path == "/frag/requests":
                return self._frag_requests(q)
            m = RID_RE.match(path)
            if m:
                rid, sub = m.group(1), m.group(2)
                if sub == "/meta.json":
                    return self._download(rid, "meta")
                if sub == "/body.json":
                    return self._download(rid, "body")
                if sub in (None, "", "/"):
                    return self._view_detail(rid, q)
            if path == "/people":
                return self._view_people(q)
            if path == "/stats":
                return self._view_stats(q)
            if path == "/health":
                return self._view_health()
        except Exception as e:
            print(f"[collect] ERROR handling {path}: {type(e).__name__}: {e}", flush=True)
            return self._send(500, render.error_page(f"internal error: {e}", 500,
                                                     lanes_html=lanes_html()))
        return self._send(404, render.error_page(f"not found: {path}", 404,
                                                 lanes_html=lanes_html()))

    # -- views --
    def _live_wrapper(self, inner, q, since):
        """The outerHTML-swapped live region. hx-get carries the current
        filters + the 'since' content hash of `inner`."""
        qs = dict(q)
        qs.pop("since", None)
        qs["since"] = since
        href = "/frag/requests?" + urllib.parse.urlencode(qs)
        return (f'<div id="live" hx-get="{render.E(href)}" '
                f'hx-trigger="every {POLL_S:g}s" hx-swap="outerHTML">{inner}</div>')

    def _view_requests(self, q):
        inner, h = build_fragment(q)
        page = render.chrome("requests", "req",
                             self._live_wrapper(inner, q, h) +
                             '<script src="/htmx.min.js"></script>',
                             all(lane_up(ln) for ln in LANES),
                             lanes_html=lanes_html())
        return self._send(200, page)

    def _frag_requests(self, q):
        inner, h = build_fragment(q)
        etag = f'"{h}"'
        inm = self.headers.get("If-None-Match", "")
        if inm and inm.strip() == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.end_headers()
            return
        if (q.get("since") or "") == h:
            self.send_response(204)   # htmx no-swap signal (unchanged content)
            self.end_headers()
            return
        body = self._live_wrapper(inner, q, h)
        return self._send(200, body, extra=[("ETag", etag)])

    def _view_detail(self, rid, q):
        meta = store.meta_by_rid(rid)
        if meta is None:
            return self._send(404, render.error_page(f"unknown rid: {rid}", 404,
                                                     lanes_html=lanes_html()))
        body = store.body_by_rid(rid)
        tab = q.get("tab") or ("conv" if body else "json")
        try:
            moff = max(0, int(q.get("m", "0") or 0))
        except ValueError:
            moff = 0
        return self._send(200, render.detail_page(meta, body, rid, tab, moff, CONV_PAGE,
                                                  all(lane_up(ln) for ln in LANES),
                                                  lanes_html=lanes_html()))

    def _download(self, rid, kind):
        if kind == "meta":
            rec = store.meta_by_rid(rid)
        else:
            rec = store.body_by_rid(rid)
        if rec is None:
            return self._send(404, render.error_page(f"no {kind} record for {rid}", 404,
                                                     lanes_html=lanes_html()))
        return self._send(200, json.dumps(rec, indent=1, ensure_ascii=False),
                          "application/json; charset=utf-8",
                          attach=f"{rid}-{kind}.json")

    def _view_people(self, q):
        days = RANGE_DAYS.get(q.get("range", "7d"), 7)
        filters = {
            "owner": (q.get("owner") or "")[:64] or None,
            "status": (q.get("status") or "")[:8] or None,
            "auth": (q.get("auth") or "")[:16] or None,
            "model": (q.get("model") or "")[:64] or None,
            "engine": (q.get("engine") or "")[:64] or None,
            "path_sub": (q.get("path") or "")[:128] or None,
            "ip_sub": (q.get("ip") or "")[:64] or None,
            "q": (q.get("q") or "")[:128] or None,
        }
        return self._send(200, render.people_page(store, days, filters,
                                                  all(lane_up(ln) for ln in LANES),
                                                  lanes_html=lanes_html()))

    def _view_stats(self, q):
        rng = q.get("range", "7d")
        if rng not in ("today", "7d", "30d", "month"):
            rng = "7d"
        metric = q.get("metric", "requests")
        if metric not in ("requests", "tokens"):
            metric = "requests"
        tz = render.DISPLAY_TZ
        now_d = datetime.datetime.now(tz) if tz else datetime.datetime.now().astimezone()
        start = render.stats_range_start(rng, now_d.date())
        since = datetime.datetime(start.year, start.month, start.day,
                                  tzinfo=now_d.tzinfo)
        recs = [r for r in store.scan_meta(days=1, since=since) if _keep(r)]
        return self._send(200, render.stats_page(
            recs, rng, metric, store.ring_oldest(),
            all(lane_up(ln) for ln in LANES), lanes_html=lanes_html()))

    def _view_health(self):
        up = time.time() - START
        # comparison matrix: one COLUMN per lane, one ROW per category — the
        # categories are aligned so the lanes compare side-by-side (2026-12-07,
        # replaces the per-engine band rows)
        labels = ["LLM proxy", "engine", "keys in table", "model label",
                  "records (RAM)", "ssh tail", "last record",
                  f"cache hit ({int(CACHE_WINDOW_S // 60)}m)"]
        cols = []
        for ln in LANES:
            h = lane_health(ln)
            st = next((s for s in store.stats() if s["name"] == ln.name), {})
            cw = ln.cache_window(CACHE_WINDOW_S)
            ok = bool(h.get("ok")) and bool(h.get("upstream_ok"))
            ring = (f'<div class="ring {"bad" if not ok else ""}">'
                    f'<div class="c">{"OK" if ok else "DOWN"}</div></div>')
            cells = [
                _bool_cell(h.get("ok", "—")),
                _bool_cell(h.get("upstream_ok", "—")),
                render.E(str(h.get("keys", "—"))),
                render.E(str(h.get("model_label", "—"))),
                f'{st.get("records", 0):,}',
                ('<b style="color:var(--ok)">ok</b>' if st.get("ssh_ok")
                 else f'<b style="color:var(--bad)" title="{render.E(str(st.get("last_error") or ""))}">'
                      f'{render.E(str(st.get("last_error") or "error")[:40])}</b>'),
                render.fmt_clock(st.get("last_record_ts")),
                _cache_window_cell(cw),
            ]
            cols.append((ln.name, ring, cells))
        rows = [(lab, [c[i] for _, _, c in cols]) for i, lab in enumerate(labels)]
        content = (f'<h1>Lanes health <span class="small">— merged view; '
                   f'collector reads both boxes over read-only ssh; this node '
                   f'stores nothing</span></h1>'
                   + render.health_matrix([(n, r) for n, r, _ in cols], rows)
                   + f'<p class="small">collector uptime '
                     f'{int(up)//3600}h{(int(up)%3600)//60:02d}m · poll {POLL_S:g}s · '
                     f'ring max {RING_MAX:,}/lane · Kuma: monitor on '
                     f'https://collector.example/healthz (ignoreTls)</p>')
        return self._send(200, render.chrome("health", "health", content,
                                             all(lane_up(ln) for ln in LANES),
                                             lanes_html=lanes_html()))

    def _healthz_json(self):
        lanes = []
        for ln in LANES:
            h = lane_health(ln)
            cw = ln.cache_window(CACHE_WINDOW_S)
            lanes.append({"name": ln.name, "host": ln.host, "mode": ln.mode,
                          "records": len(ln.ring),
                          "last_record_ts": next((r.get("ts") for r in reversed(ln.ring)), None),
                          "ssh_ok": ln.last_error is None,
                          "last_error": ln.last_error,
                          "proxy_ok": bool(h.get("ok")) and bool(h.get("upstream_ok")),
                          "cache_hit_window": (cw or {}).get("rate"),
                          "refreshes": ln.refreshes, "errors": ln.errors})
        return self._send(200, json.dumps({
            "ok": True, "version": VERSION,
            "all_ok": all(l["proxy_ok"] and l["ssh_ok"] for l in lanes),
            "uptime_s": round(time.time() - START, 1),
            "lanes": lanes,
        }), "application/json")

def _bool_cell(v):
    """Health-matrix cell for a True/False/— proxy value: honest text, heat color."""
    if v is True:
        return '<b style="color:var(--ok)">True</b>'
    if v is False:
        return '<b style="color:var(--bad)">False</b>'
    return render.E(str(v))

# ------------------------------------------------------------------ main ----
STOP = threading.Event()

def _reload_auth(*_a):
    global AUTH
    a = load_auth()
    if a:
        AUTH = a
        print("[collect] auth reloaded (SIGHUP)", flush=True)
    else:
        print("[collect] ERROR auth reload failed — keeping previous credential", flush=True)

def lane_loop(lane, idx):
    time.sleep(idx * POLL_S / 2)   # stagger
    lane.seed()
    print(f"[collect] lane {lane.name}: seeded ({len(lane.ring)} records)", flush=True)
    while not STOP.is_set():
        STOP.wait(lane.poll_s if lane.last_error is None else lane.poll_s * 3)
        try:
            lane.refresh()
        except Exception as e:
            lane.errors += 1
            lane.last_error = f"{type(e).__name__}: {e}"
            print(f"[collect] lane {lane.name} refresh error: {e}", flush=True)
        try:
            lane.sample_metrics()
        except Exception as e:
            lane.metrics_errors += 1
            print(f"[collect] lane {lane.name} metrics sample error: {e}",
                  flush=True)

def main():
    global AUTH
    AUTH = load_auth()
    if not AUTH:
        print("[collect] FATAL: no usable auth file (COLLECT_AUTH_FILE) — refusing "
              "to start (fail-closed). Run setup-auth.py.", flush=True)
        sys.exit(2)
    if not LANES:
        print("[collect] FATAL: no COLLECT_LANE_n_NAME entries in the env file", flush=True)
        sys.exit(2)
    signal.signal(signal.SIGHUP, _reload_auth)
    for i, ln in enumerate(LANES):
        t = threading.Thread(target=lane_loop, args=(ln, i), daemon=True,
                             name=f"lane-{ln.name}")
        t.start()
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"[coreme-llm-collect-dash] {BIND}:{PORT} lanes=" +
          ",".join(f"{ln.name}({ln.host or ln.log_dir},{ln.mode})" for ln in LANES) +
          f" poll={POLL_S:g}s ring={RING_MAX} v{VERSION} (read-only, zero storage)",
          flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        STOP.set()

if __name__ == "__main__":
    main()
