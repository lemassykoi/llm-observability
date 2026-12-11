#!/usr/bin/env python3
"""coreme-llm-dash — read-only observability dashboard for the laneA lane audit logs.

Sits NEXT TO the proxy on the lane box (.231) and reads /var/log/llm-proxy
directly (local files, zero ssh, zero sync). STRICTLY READ-ONLY: this process
never writes to the log dir or anywhere except its private tmp + journal.

Security posture:
  * HTTP basic auth on EVERY route except /healthz (open, non-sensitive JSON for
    Kuma) and /style.css. Credential file = user$salt$scrypt-hash (0640); the
    plaintext exists only in /etc/coreme-llm-dash/INITIAL-PASS for the operator
    to read ON the machine and shred (setup-auth.py). Refuses to start without
    a readable auth file (fail-closed).
  * Per-IP brute-force throttle: 15 failed auths -> 60 s block.
  * Runs as dedicated unprivileged user `lldash` (NOT llmproxy: physically
    cannot read the proxy's keys.json). Port 80 via systemd
    AmbientCapabilities=CAP_NET_BIND_SERVICE — never runs as root.
  * Plain HTTP on the LAN (fleet-accepted posture for internal tools: Kuma
    :3001, analyse-risque :3120). TLS upgrade path noted in README-Dash.md.
  * All rendered content is html.escape()'d (prompts/responses are untrusted).

Views:  /            requests table (filters, sorts, pagination, aggregates)
        /r/<rid>     detail (+ ?tab=conv|json, conversation pagination ?m=)
        /r/<rid>/meta.json|body.json   full-record downloads (attachment)
        /people      owner cards + KEY x IP cross-tab + rejects
        /health      tiles (proxy healthz, engine metrics via loopback, log stats)
        /healthz     open JSON liveness (Kuma)
        /proxy-metrics   raw engine metrics passthrough (auth required)

Stdlib-only (fleet doctrine for GPU boxes). Python 3.12+.
"""
from __future__ import annotations
import base64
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import logs as logmod
import render

VERSION = "0.1"
START = time.time()

BIND = os.environ.get("DASH_BIND", "0.0.0.0")
PORT = int(os.environ.get("DASH_PORT", "80"))
LOG_DIR = os.environ.get("DASH_LOG_DIR", "/var/log/llm-proxy")
AUTH_FILE = os.environ.get("DASH_AUTH_FILE", "/etc/coreme-llm-dash/htpasswd")
PAGE_SIZE = int(os.environ.get("DASH_PAGE_SIZE", "100"))
CONV_PAGE = int(os.environ.get("DASH_CONV_PAGE", "50"))
PROXY_HEALTH = os.environ.get("DASH_PROXY_HEALTH", "http://127.0.0.1:11474/healthz")
PROXY_METRICS = os.environ.get("DASH_PROXY_METRICS", "http://127.0.0.1:11474/metrics")
RANGE_DAYS = {"today": 1, "7d": 7, "30d": 30, "365d": 365}
FAIL_LIMIT, FAIL_BLOCK_S = 15, 60

store = logmod.LogStore(LOG_DIR)

# ------------------------------------------------------------------- auth ----
AUTH = None  # (user, salt_bytes, hash_bytes); loaded in main(), SIGHUP reload

def load_auth():
    try:
        with open(AUTH_FILE) as f:
            line = f.read().strip()
        user, salt_hex, hash_hex = line.split("$")
        return user, bytes.fromhex(salt_hex), bytes.fromhex(hash_hex)
    except Exception as e:
        print(f"[dash] auth file unreadable/malformed: {e}", flush=True)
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

# ------------------------------------------------------- upstream fetches ----
def fetch_json(url, timeout=4):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.load(r)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}

def fetch_metrics_summary():
    """A few vllm:* families from the proxy's OPEN /metrics passthrough
    (loopback). Never fails the page — returns {} on any error."""
    try:
        with urllib.request.urlopen(PROXY_METRICS, timeout=5) as r:
            text = r.read().decode("utf-8", "replace")
    except Exception:
        return {}
    want = {"vllm:num_requests_running": "sum", "vllm:num_requests_waiting": "sum",
            "vllm:kv_cache_usage_perc": "last", "vllm:prefix_cache_hits_total": "sum",
            "vllm:prefix_cache_queries_total": "sum"}
    acc = {}
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        name = line.split("{")[0].split(" ")[0]
        if name not in want:
            continue
        try:
            v = float(line.rsplit(" ", 1)[1])
        except Exception:
            continue
        mode = want[name]
        if mode == "sum":
            acc[name] = acc.get(name, 0.0) + v
        else:
            acc[name] = v
    out = {}
    if "vllm:num_requests_running" in acc: out["running"] = int(acc["vllm:num_requests_running"])
    if "vllm:num_requests_waiting" in acc: out["waiting"] = int(acc["vllm:num_requests_waiting"])
    if "vllm:kv_cache_usage_perc" in acc: out["kv"] = acc["vllm:kv_cache_usage_perc"]
    h = acc.get("vllm:prefix_cache_hits_total"); q = acc.get("vllm:prefix_cache_queries_total")
    if h is not None and q: out["prefix"] = h / q
    return out

def raw_metrics_text():
    try:
        with urllib.request.urlopen(PROXY_METRICS, timeout=5) as r:
            return r.read()
    except Exception as e:
        return f"# fetch failed: {e}".encode()

def health_ok():
    h = fetch_json(PROXY_HEALTH, timeout=3)
    return bool(h.get("ok")) and bool(h.get("upstream_ok"))

# --------------------------------------------------------------- handler ----
RID_RE = re.compile(r"^/r/([A-Za-z0-9_-]+)(/.+)?$")

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"coreme-llm-dash/{VERSION}"

    def log_message(self, *a):  # quiet; journal carries errors only
        pass

    # -- senders --
    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=(), attach=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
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
        self._send(401, render.error_page("authentication required", 401),
                   extra=[("WWW-Authenticate", 'Basic realm="coreme-llm-dash"')])

    # -- verbs --
    def do_GET(self):
        u = urllib.parse.urlsplit(self.path)
        path = u.path
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        client = self.client_address[0]

        # open, non-sensitive:
        if path == "/healthz":
            return self._healthz_json()
        if path == "/style.css":
            return self._send(200, render.CSS, "text/css; charset=utf-8",
                              extra=[("Cache-Control", "public, max-age=3600")])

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
            if path == "/health":
                return self._view_health()
            if path == "/proxy-metrics":
                return self._send(200, raw_metrics_text(), "text/plain; charset=utf-8")
        except Exception as e:
            print(f"[dash] ERROR handling {path}: {type(e).__name__}: {e}", flush=True)
            return self._send(500, render.error_page(f"internal error: {e}", 500))
        return self._send(404, render.error_page(f"not found: {path}", 404))

    # -- views --
    def _view_requests(self, q):
        days = RANGE_DAYS.get(q.get("range", "today"), 1)
        filters = {
            "owner": (q.get("owner") or "")[:64] or None,
            "status": (q.get("status") or "")[:8] or None,
            "auth": (q.get("auth") or "")[:16] or None,
            "model": (q.get("model") or "")[:64] or None,
            "path_sub": (q.get("path") or "")[:128] or None,
            "ip_sub": (q.get("ip") or "")[:64] or None,
            "q": (q.get("q") or "")[:128] or None,
        }
        showopen = q.get("showopen") in ("1", "true", "on")

        def _keep(r):
            return not (r.get("auth") == "open" and r.get("http_status") == 200)

        recs = store.scan_meta(days, **filters)
        if not showopen:
            recs = [r for r in recs if _keep(r)]
        sort = q.get("sort", "ts")
        if sort == "tokens":
            recs.sort(key=lambda r: ((r.get("usage") or {}).get("total_tokens") or 0), reverse=True)
        elif sort == "dur":
            recs.sort(key=lambda r: (r.get("wallclock_s") or 0), reverse=True)
        # else: scan_meta already newest-first
        agg = store.aggregates(recs)
        prev_recs = store.scan_meta(days, back=days, **filters)
        if not showopen:
            prev_recs = [r for r in prev_recs if _keep(r)]
        prev = store.aggregates(prev_recs)
        total_range = sum(len(store.records(p)) for _d, p in store.date_files("requests", days))
        page = max(1, int(q.get("page", "1") or 1))
        npages = max(1, -(-len(recs) // PAGE_SIZE))
        page = min(page, npages)
        window = recs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE]
        ok = health_ok()
        html = render.requests_page(store, window, agg, filters, page, npages,
                                    store.owners(days), ok, total_range, prev, showopen)
        return self._send(200, html)  # page serves regardless; the header dot shows lane state

    def _view_detail(self, rid, q):
        meta = store.meta_by_rid(rid)
        if meta is None:
            return self._send(404, render.error_page(f"unknown rid: {rid}", 404))
        body = store.body_by_rid(rid)
        tab = q.get("tab") or ("conv" if body else "json")
        try:
            moff = max(0, int(q.get("m", "0") or 0))
        except ValueError:
            moff = 0
        return self._send(200, render.detail_page(meta, body, rid, tab, moff, CONV_PAGE, health_ok()))

    def _download(self, rid, kind):
        if kind == "meta":
            rec = store.meta_by_rid(rid)
        else:
            rec = store.body_by_rid(rid)
        if rec is None:
            return self._send(404, render.error_page(f"no {kind} record for {rid}", 404))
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
            "path_sub": (q.get("path") or "")[:128] or None,
            "ip_sub": (q.get("ip") or "")[:64] or None,
            "q": (q.get("q") or "")[:128] or None,
        }
        return self._send(200, render.people_page(store, days, filters, health_ok()))

    def _view_health(self):
        logstats = store.log_dir_stats()
        up = time.time() - START
        hdata = {"proxy": fetch_json(PROXY_HEALTH, timeout=3),
                 "engine": fetch_metrics_summary(),
                 "dash_uptime": (f"{int(up)//3600}h{(int(up)%3600)//60:02d}m"
                                 if up >= 60 else f"{int(up)}s")}
        return self._send(200, render.health_page(hdata, logstats, health_ok()))

    def _healthz_json(self):
        today_files = store.date_files("requests", 1)
        n_today = sum(len(store.records(p)) for _d, p in today_files)
        ls = store.log_dir_stats()
        return self._send(200, json.dumps({
            "ok": True, "version": VERSION, "logs_readable": store.readable(),
            "records_today": n_today, "last_record_ts": ls.get("last_record_ts"),
            "uptime_s": round(time.time() - START, 1),
        }), "application/json")

# ------------------------------------------------------------------ main ----
def _reload_auth(*_a):
    global AUTH
    a = load_auth()
    if a:
        AUTH = a
        print("[dash] auth reloaded (SIGHUP)", flush=True)
    else:
        print("[dash] ERROR auth reload failed — keeping previous credential", flush=True)

def main():
    global AUTH
    AUTH = load_auth()
    if not AUTH:
        print("[dash] FATAL: no usable auth file (DASH_AUTH_FILE) — refusing to start "
              "(fail-closed). Run setup-auth.py.", flush=True)
        sys.exit(2)
    if not store.readable():
        print(f"[dash] WARNING: log dir not readable ({LOG_DIR}) — pages will show "
              "errors until it is", flush=True)
    signal.signal(signal.SIGHUP, _reload_auth)
    srv = ThreadingHTTPServer((BIND, PORT), Handler)
    srv.daemon_threads = True
    print(f"[coreme-llm-dash] {BIND}:{PORT} logs={LOG_DIR} auth={AUTH_FILE} "
          f"page={PAGE_SIZE} conv={CONV_PAGE} v{VERSION} (read-only)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
