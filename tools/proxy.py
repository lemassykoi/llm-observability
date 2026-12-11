#!/usr/bin/env python3
"""LLM observability proxy — laneA production lane (:11474 -> :11500).

LAB DERIVED COPY (2026-12-06, rec R1 / ARCHITECTURE-STUDY §3.3; extended
2026-12-07 with R1ext): this file is tools/proxy.py @ sha256
4bf9fc102bb3… (vendored snapshot 08915a7, NEVER edited in place —
PROVENANCE.md) + guarded changes: OPEN passthroughs (/metrics, /v1/models)
write NO JSONL audit record at the source — successful ones since R1, and
since R1ext ALSO failed ones (engine down => ConnectionRefused/Reset is
engine-health signal for Prometheus `up` / Kuma, not event audit; open
endpoints carry no inference, so an open record there is never
missed-client evidence). They are a time-series concern, not event audit.
Journal-only; env LP_AUDIT_OPEN_PASSTHROUGH=1 restores the old behaviour.
Upstream-fix candidates: lab/upstream-patches/0001-*.patch (R1) +
0004-*.patch (R1ext) (prepared, NOT submitted). Deployed to both lab lanes;
rollback = the .bak copies on-box.

Lean-core adaptation of the laneA vllm-monitor proxy (staged as
proxy.py.pgpx1-orig, md5 5e7d425352698267d8d9b6d2d5ca540f). Stdlib-only, one
process, three jobs:

  1. Auth reverse-proxy   0.0.0.0:11474 -> 127.0.0.1:11500 (vLLM engine,
     loopback-only). Per-identity Bearer keys validated against a sha256 table
     (LP_KEYS_FILE); the ENGINE key replaces the client's on every upstream
     call. Rejects (401/403) are audit-logged with the source IP — they are
     also the post-cutover "missed client" detector.
  2. Audit logging        dual JSONL under LP_LOG_DIR: metadata (always, one
     record per request incl. rejects) + bodies (per-key opt-out, untruncated,
     plain during the day, gzipped by the housekeeping thread the next day).
     Daily rotation by date-stamped filenames; retention purge (bodies 30 d,
     metadata 365 d defaults). FAIL-OPEN: a logging bug can never break
     inference; every logging failure is a loud journal ERROR.
  3. Passthrough          /healthz (local, 503 when the engine port is
     unreachable — Kuma pages on that), /metrics + /v1/models (open on LAN,
     decision 6). Every other path requires a valid key.

Streaming mechanics kept VERBATIM from the reference (proven on the laneA daily
and, for parity, on the retired KV-pool router): chunk-for-chunk SSE tee (never
buffers a full generation), client-gone safe (keeps teeing upstream when the
client vanishes), stream_options.include_usage injection, usage/TTFT/finish-
reason/content-reasoning parsing, best-effort try/except everywhere.

Differences vs the laneA reference (by design — the upstream proxy handoff §5):
  * auth INVERTED: the client Bearer is validated HERE and never forwarded;
    the engine key (VM_PROVIDER_KEY_FILE) is injected upstream instead.
  * in-RAM ring -> persistent JSONL audit log (untruncated bodies).
  * UI layer stripped (poller, status_json, hardware telemetry, static host,
    CORS, DASH_TOKEN).
  * added: max request-body cap (413), SIGHUP key reload, per-key capture
    flag, retention + disk guard, /healthz upstream liveness.

Deployment (see README-Proxy.md): /opt/coreme-llm-proxy/proxy.py, user
llmproxy, unit coreme-llm-proxy.service. Refuses to start without the engine
key or the key table — the lane is either fully wired or down loudly.
"""
from __future__ import annotations
import datetime
import gzip
import hashlib
import hmac
import json
import os
import re
import signal
import shutil
import socket
import sys
import threading
import time
import urllib.parse
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---------------------------------------------------------------- config ----
def _b(v, d=False):
    if v is None: return d
    return str(v).strip().lower() in ("1", "true", "yes", "on")

BIND        = os.environ.get("VM_BIND", "0.0.0.0")
PORT        = int(os.environ.get("VM_PORT", "11474"))
UP_HOST     = os.environ.get("VM_UPSTREAM_HOST", "127.0.0.1")
UP_PORT     = int(os.environ.get("VM_UPSTREAM_PORT", "11500"))
UP_TIMEOUT  = float(os.environ.get("VM_UPSTREAM_TIMEOUT", "1800"))  # stall reaper
KEYS_FILE   = os.environ.get("LP_KEYS_FILE", "/etc/coreme-llm-proxy/keys.json")
LOG_DIR     = os.environ.get("LP_LOG_DIR", "/var/log/llm-proxy")
MAX_BODY    = int(os.environ.get("LP_MAX_BODY_MB", "128")) * 1024 * 1024
CAPTURE     = _b(os.environ.get("LP_CAPTURE_BODIES"), True)   # global kill-switch
BODY_DAYS   = int(os.environ.get("LP_BODY_RETENTION_DAYS", "30"))
META_DAYS   = int(os.environ.get("LP_META_RETENTION_DAYS", "365"))
MODEL_LABEL = os.environ.get("VM_MODEL_LABEL", "qwen4-35b-a3b-nvfp4")
HOUSEKEEP_INTERVAL = float(os.environ.get("LP_HOUSEKEEP_INTERVAL", "3600"))
ENGINE_LABEL = os.environ.get("PROXY_ENGINE_LABEL") or os.uname().nodename

def _self_sha():
    """build id = sha256[:8] of THIS file — deploy-parity checks become a
    healthz curl (2026-12-11 review; the static "version" was useless)."""
    try:
        with open(os.path.abspath(__file__), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()[:8]
    except Exception:
        return "?"

BUILD_ID = _self_sha()

# Cache attribution (vLLM lane, 2026-12-06): the engine does NOT report
# per-request cache hits in the usage (verified against the image build), but
# vllm:prefix_cache_{hits,queries}_total are cumulative counters on its
# /metrics. A background sampler timestamps them (zero request-path latency);
# at finalize the delta between consecutive finalize anchors is attributed to
# the request that just completed — ONLY when its window was CLEAN (no other
# capture request started or finished inside it). Overlapping windows consume
# the delta unattributed and stamp `cache_note`, so the dash shows an honest
# dash instead of a mis-attributed number. Engine-reported cached_tokens always
# win. Env-gated (LP_METRICS_SAMPLE); SGLang lanes keep the --enable-cache-report
# path and leave this off.
METRICS_SAMPLE = _b(os.environ.get("LP_METRICS_SAMPLE"), False)

# LAB R1 (ARCHITECTURE-STUDY §3.3) + R1ext (2026-12-07): segregate monitoring
# noise AT THE SOURCE. OPEN passthroughs (row is None => no key presented;
# only OPEN_GET_PATHS = /metrics + /v1/models ever reach the unauthenticated
# branch, incl. any future /mcp-class infra path) write NO JSONL audit record
# — journal-only — WHETHER the engine answered 2xx or refused the connection
# (R1ext: a ConnectionRefused during an engine outage is engine-health
# signal — Prometheus `up`, Kuma — not event audit; open endpoints carry no
# inference, so an open record there is never missed-client evidence). Kept
# as records: every AUTHENTICATED passthrough, every auth reject
# (401/403/403-drill — the missed-client detector), everything on the capture
# path. LP_AUDIT_OPEN_PASSTHROUGH=1 restores the legacy behaviour (one record
# per open passthrough) — the kill-switch for the change.
AUDIT_OPEN_PASSTHROUGH = _b(os.environ.get("LP_AUDIT_OPEN_PASSTHROUGH"), False)

INFERENCE_PATHS = ("/v1/chat/completions", "/v1/completions", "/v1/embeddings")
OPEN_GET_PATHS  = ("/metrics", "/v1/models")   # decision 6: LAN-open, documented

class BodyTooLarge(Exception): pass

def _journal(msg):
    print(f"[coreme-llm-proxy] {msg}", flush=True)

# ------------------------------------------------------------ engine key ----
def _load_engine_key():
    """VM_PROVIDER_KEY_FILE may be a bare key file or a docker --env-file
    (KEY=VALUE lines). Both supported; VLLM_API_KEY= wins when present,
    SGLANG_API_KEY= next (the laneB lane's SGLang reads that name; the generator
    writes both lines with one value)."""
    p = os.environ.get("VM_PROVIDER_KEY_FILE", "")
    if not p:
        return None
    try:
        with open(p) as f:
            txt = f.read()
    except Exception as e:
        _journal(f"FATAL: engine key file unreadable: {p}: {e}")
        return None
    for line in txt.splitlines():
        line = line.strip()
        for prefix in ("VLLM_API_KEY=", "SGLANG_API_KEY="):
            if line.startswith(prefix):
                v = line.split("=", 1)[1].strip().strip('"').strip("'")
                if v:
                    return v
    s = txt.strip()
    return s or None

ENGINE_KEY = None   # set in main(); refuses to start when missing

# --------------------------------------------- cache attribution machinery ----
# Synchronous counter scrape at finalize (after the response is delivered —
# never on the client path) + a one-shot baseline thread at startup. Background
# sampling races fast requests (their increment may not be in the last sample
# yet -> silent drop); the sync-at-finalize read is exact for any duration.
# Race found 2026-12-06 with instant stub responses.
# 2026-12-11 review fix: the dirty-flag GAP race (a request starting between
# _if_end and the scrape contaminates the delta — the 12-08 over-attribution
# anomaly) is closed by the _add_seq re-check inside _cache_attribute, plus a
# cached<=prompt clamp. Upstream: lab/upstream-patches/0007.
_cache_last = None          # (mono, hits, queries) of the last finalize anchor
_cache_lock = threading.RLock()
_active = []                # in-flight capture records (carrying _if_dirty)
_active_lock = threading.Lock()
_add_seq = 0                # membership-event counter — gap-race re-check (2026-12-11)


def _parse_cache_counters(text):
    """(hits, queries) from the vllm:prefix_cache_*_total families, or None
    when the engine exposes none (SGLang has no such counters)."""
    hits = queries = None
    for line in text.splitlines():
        if not line or line[0] == "#":
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        try:
            v = float(line.rsplit(" ", 1)[1])
        except Exception:
            continue
        if name == "vllm:prefix_cache_hits_total":
            hits = (hits or 0.0) + v
        elif name == "vllm:prefix_cache_queries_total":
            queries = (queries or 0.0) + v
    if hits is None or queries is None:
        return None
    return hits, queries


def _scrape_counters():
    """One synchronous read of the engine /metrics counters; None on any
    failure (engine restarting, timeout...) — attribution skips gracefully."""
    try:
        conn = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=2.0)
        conn.request("GET", "/metrics",
                     headers={"Authorization": f"Bearer {ENGINE_KEY}"})
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", "replace")
        conn.close()
        return _parse_cache_counters(text)
    except Exception:
        return None


def _cache_baseline():
    """One-shot: seed the first attribution anchor as soon as the engine
    answers, so the very first request's window is attributed too."""
    global _cache_last
    while True:
        pq = _scrape_counters()
        if pq:
            with _cache_lock:
                if _cache_last is None:
                    _cache_last = (time.monotonic(), pq[0], pq[1])
                    _journal(f"cache baseline set (hits={pq[0]:.0f} "
                             f"queries={pq[1]:.0f})")
            return
        time.sleep(0.2)


def _if_add(rec):
    """Register an in-flight capture request; every already-active request
    becomes dirty (this one's window overlaps theirs)."""
    global _add_seq
    with _active_lock:
        for a in _active:
            a["_if_dirty"] = True
        rec["_if_dirty"] = False
        _active.append(rec)
        _add_seq += 1
        rec["_seq_end"] = _add_seq


def _if_end(rec):
    global _add_seq
    with _active_lock:
        if rec in _active:
            _active.remove(rec)
        for a in _active:
            a["_if_dirty"] = True
        _add_seq += 1
        rec["_seq_end"] = _add_seq
    return rec.get("_if_dirty", False)


def _cache_attribute(rec, dirty):
    """At finalize: synchronous counter scrape -> delta vs the previous
    finalize anchor -> usage.cached_tokens on CLEAN windows only. The anchor
    always advances, so a dirty window DROPS its delta instead of mis-assigning
    it to a later request.

    Gap-race re-check (2026-12-11 review): _if_dirty is computed at _if_end,
    BEFORE the scrape — a request starting in that gap never dirties this
    record, yet its engine cache activity lands in the scraped delta (the
    12-08 anomaly: 4224 cached attributed to a 497-token prompt). Any
    membership event since this record's end => dirty."""
    global _cache_last   # rebinding below — without this the read is UnboundLocal
    cur = _scrape_counters()
    if cur is None:
        return
    with _active_lock:
        if _add_seq != rec.get("_seq_end"):
            dirty = True
    with _cache_lock:
        last = _cache_last
        _cache_last = (time.monotonic(), cur[0], cur[1])
        if rec.get("auth") != "ok" or rec.get("fmt") == "passthrough":
            return
        if dirty:
            rec["cache_note"] = ("concurrent requests — cache hit not "
                                 "attributable (overlapping window)")
            return
        if last is None:
            return
        dh = cur[0] - last[1]
        dq = cur[1] - last[2]
        if dq <= 0 or not (0 <= dh <= dq):
            return
        u = rec.get("usage")
        # sanity clamp: cached can never exceed the request's own prompt
        # (belt for the gap-race re-check above; 12-08 anomaly shape)
        pt = (u or {}).get("prompt_tokens")
        if isinstance(pt, int) and pt > 0 and dh > pt:
            dh = pt
        if u is None:
            rec["usage"] = {"prompt_tokens": int(dq), "completion_tokens": None,
                            "total_tokens": None, "reasoning_tokens": None,
                            "cached_tokens": int(dh)}
        elif u.get("cached_tokens") is None:
            u["cached_tokens"] = int(dh)

# ------------------------------------------------------------- key table ----
lock = threading.RLock()

class KeyTable:
    """sha256 -> row. Plaintext keys are NEVER stored; lookup hashes the
    bearer and compares against the table (compare_digest on the hex)."""
    def __init__(self, path):
        self.path = path
        self.by_hash = {}
        self.count = 0
        self.load()

    def load(self):
        with open(self.path) as f:
            doc = json.load(f)
        rows = doc.get("keys") or []
        by = {}
        for r in rows:
            h = (r.get("sha256") or "").lower()
            if h:
                by[h] = r
        with lock:
            self.by_hash = by
            self.count = len(rows)
        return len(rows)

    def lookup(self, bearer):
        h = hashlib.sha256(bearer.encode("utf-8", "replace")).hexdigest()
        with lock:
            row = self.by_hash.get(h)
            if row is None:
                return None, "bad-key"
            if not hmac.compare_digest(h, (row.get("sha256") or "").lower()):
                return None, "bad-key"
            if not row.get("enabled", True):
                return row, "disabled"
            exp = row.get("expires")
            if exp:
                try:
                    if datetime.date.today() > datetime.date.fromisoformat(str(exp)):
                        return row, "expired"
                except Exception:
                    pass
            return row, "ok"

KEYS = None   # set in main()

# ----------------------------------------------------------- audit logging --
def _today():
    return time.strftime("%Y%m%d")

def _ts_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="milliseconds")

def _append_jsonl(name, obj):
    """Best-effort append; raises on failure (caller journals loudly)."""
    path = os.path.join(LOG_DIR, name)
    line = json.dumps(obj, ensure_ascii=False, default=str) + "\n"
    with open(path, "a", encoding="utf-8") as f:
        f.write(line)

# Logging-failure visibility (2026-12-11 review, handoff §5.5): fail-open
# stays (a logging bug can never break inference), but the counters surface
# in /healthz — Kuma can watch `log_errors` instead of trusting `ok` alone
# (the 12-08 logging-gap incident survived unnoticed behind a green healthz).
_log_errors = 0
_log_last_error = None
_log_errors_lock = threading.Lock()

def _log_fail(kind, e, rid):
    global _log_errors, _log_last_error
    with _log_errors_lock:
        _log_errors += 1
        _log_last_error = _ts_iso()
    _journal(f"ERROR {kind}-log write failed ({type(e).__name}: {e}) rid={rid}")

def log_meta(rec):
    try:
        _append_jsonl(f"requests-{_today()}.jsonl", rec)
    except Exception as e:
        _log_fail("meta", e, rec.get("rid"))

def log_body(rec):
    try:
        _append_jsonl(f"bodies-{_today()}.jsonl", rec)
    except Exception as e:
        _log_fail("body", e, rec.get("rid"))

def _filedate(name):
    m = re.match(r".*-(\d{8})(\.jsonl\.gz|\.jsonl)?$", name)
    return m.group(1) if m else None

def housekeeping_once():
    """Gzip yesterday-and-older body files; purge by retention; disk guard.
    Never touches today's files (the data path only appends to those)."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
    except Exception as e:
        _journal(f"ERROR housekeeping: log dir unusable: {e}")
        return
    today_s = time.strftime("%Y%m%d")
    body_cutoff = (datetime.date.today() - datetime.timedelta(days=BODY_DAYS)).strftime("%Y%m%d")
    meta_cutoff = (datetime.date.today() - datetime.timedelta(days=META_DAYS)).strftime("%Y%m%d")
    try:
        for name in sorted(os.listdir(LOG_DIR)):
            d = _filedate(name)
            if d is None:
                continue
            # gzip past-day plain body files (atomic: .gz temp -> replace -> unlink)
            if re.fullmatch(r"bodies-\d{8}\.jsonl", name) and d < today_s:
                src = os.path.join(LOG_DIR, name)
                tmp = src + ".gz.tmp"
                dst = os.path.join(LOG_DIR, name + ".gz")
                try:
                    with open(src, "rb") as raw, open(tmp, "wb") as out:
                        with gzip.GzipFile(fileobj=out, mode="wb") as gz:
                            shutil.copyfileobj(raw, gz)
                    os.replace(tmp, dst)
                    os.unlink(src)
                    _journal(f"housekeeping: gzipped {name} -> {name}.gz")
                except Exception as e:
                    _journal(f"ERROR housekeeping gzip failed for {name}: {e}")
                    try: os.unlink(tmp)
                    except Exception: pass
            # retention purge
            if d < body_cutoff and (name.startswith("bodies-")):
                try:
                    os.unlink(os.path.join(LOG_DIR, name))
                    _journal(f"housekeeping: purged {name} (>{BODY_DAYS}d)")
                except Exception as e:
                    _journal(f"ERROR housekeeping purge failed {name}: {e}")
            elif d < meta_cutoff and name.startswith("requests-"):
                try:
                    os.unlink(os.path.join(LOG_DIR, name))
                    _journal(f"housekeeping: purged {name} (>{META_DAYS}d)")
                except Exception as e:
                    _journal(f"ERROR housekeeping purge failed {name}: {e}")
        # disk guard (throttled: this runs hourly)
        try:
            du = shutil.disk_usage(LOG_DIR)
            if du.free / du.total < 0.20:
                _journal(f"ERROR disk guard: log volume below 20% free "
                         f"({du.free / 1e9:.1f} GB free of {du.total / 1e9:.1f} GB)")
        except Exception:
            pass
    except Exception as e:
        _journal(f"ERROR housekeeping: {type(e).__name}: {e}")

class Housekeeper(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True, name="housekeeper")
        self.stop_evt = threading.Event()

    def run(self):
        while not self.stop_evt.is_set():
            housekeeping_once()
            self.stop_evt.wait(HOUSEKEEP_INTERVAL)

# ------------------------------------------------------- record machinery ---
def _sess_key(payload, client):
    """Fingerprint a conversation from its opening messages (reference L74-88,
    kept): opencode replays the FULL history each turn, so this distinguishes
    concurrent sessions on one box."""
    try:
        msgs = payload.get("messages") or []
        parts = []
        for m in msgs[:3]:
            c = m.get("content")
            if isinstance(c, list):
                c = "".join(p.get("text", "") for p in c if isinstance(p, dict))
            parts.append(f"{m.get('role')}:{(c or '')[:200]}")
        return hashlib.sha1((client + "\x00" + "|".join(parts)).encode("utf-8", "replace")).hexdigest()[:12]
    except Exception:
        return client

def _req_max_tokens(payload):
    """The completion cap the client requested, normalised to one field.

    OpenAI's newer parameter name (max_completion_tokens) is accepted too —
    vLLM/SGLang honour both; whichever the client sent lands as `max_tokens`
    on the metadata record (None = no cap requested). Additive schema field."""
    p = payload or {}
    mt = p.get("max_tokens")
    if mt is None:
        mt = p.get("max_completion_tokens")
    return mt if isinstance(mt, int) else None


def new_record(rid, path, model, stream, payload, entry, client, auth, fmt):
    body_text = None
    try:
        body_text = json.dumps(payload, ensure_ascii=False)
    except Exception:
        body_text = None
    return {
        "rid": rid, "ts": _ts_iso(), "vllm_id": None,
        "key_id": (entry or {}).get("key_id"), "owner": (entry or {}).get("owner"),
        "client_ip": client, "path": path, "model": model,
        "engine": ENGINE_LABEL,
        "state": "active", "started_at": time.time(), "stream": bool(stream),
        "fmt": fmt, "tools": bool((payload or {}).get("tools")),
        "max_tokens": _req_max_tokens(payload),
        "auth": auth, "http_status": None,
        "wallclock_s": None, "first_token_s": None,
        "usage": None, "timings": None,
        "finish_reason": None, "error": None,
        "sess": _sess_key(payload or {}, client),
        "_req_payload": payload,          # for the body record (not in meta)
        "_out": [], "_rea": [], "_events": 0,
        "_first_content_t": None, "_last_content_t": None,
        "_captured": False,
    }

def _sse_apply(buf, rec):
    """Parse complete SSE events from buf; return leftover and update rec.
    (Reference L558-613, kept verbatim in behaviour.)"""
    out_parts, rea_parts = rec["_out"], rec["_rea"]
    while True:
        idx = buf.find("\n\n")
        if idx < 0:
            break
        event, buf = buf[:idx], buf[idx + 2:]
        for line in event.splitlines():
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]" or not payload:
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            try:
                if not rec["vllm_id"] and obj.get("id"):
                    rec["vllm_id"] = obj["id"]
                u = obj.get("usage")
                if u:
                    det = u.get("completion_tokens_details") or {}
                    ptd = u.get("prompt_tokens_details") or {}
                    rec["usage"] = {
                        "prompt_tokens": u.get("prompt_tokens"),
                        "completion_tokens": u.get("completion_tokens"),
                        "total_tokens": u.get("total_tokens"),
                        "reasoning_tokens": det.get("reasoning_tokens"),
                        "cached_tokens": ptd.get("cached_tokens"),
                    }
                ch = (obj.get("choices") or [{}])[0]
                delta = ch.get("delta") or {}
                c = delta.get("content"); r = delta.get("reasoning")
                if r is None:
                    r = delta.get("reasoning_content")
                if c or r:
                    now = time.time()
                    if rec["_first_content_t"] is None:
                        rec["_first_content_t"] = now
                    if rec["first_token_s"] is None:
                        rec["first_token_s"] = round(now - rec["started_at"], 3)
                    rec["_last_content_t"] = now
                if c:
                    out_parts.append(c)
                if r:
                    rea_parts.append(r)
                if ch.get("finish_reason"):
                    rec["finish_reason"] = ch["finish_reason"]
                rec["_events"] += 1
            except Exception:
                pass
    return buf

def _usage_from_json(j):
    u = j.get("usage")
    if not u:
        return None
    det = u.get("completion_tokens_details") or {}
    ptd = u.get("prompt_tokens_details") or {}
    return {"prompt_tokens": u.get("prompt_tokens"),
            "completion_tokens": u.get("completion_tokens"),
            "total_tokens": u.get("total_tokens"),
            "reasoning_tokens": det.get("reasoning_tokens"),
            "cached_tokens": ptd.get("cached_tokens")}

def finalize(rec, status, out_parts, rea_parts, usage, vllm_id, finish,
             resp_text, err, response_raw=None):
    """Close a record: persist metadata (+ body record when capturing).
    Never raises — every failure is a loud journal line (fail-open)."""
    now = time.time()
    rec["state"] = "error" if err else ("completed" if status and 200 <= status < 400 else "error")
    rec["http_status"] = status
    rec["wallclock_s"] = round(now - rec["started_at"], 3)
    if vllm_id:
        rec["vllm_id"] = vllm_id
    if usage:
        rec["usage"] = usage
    if finish:
        rec["finish_reason"] = finish
    # decode speed + prefill from engine-observable fields
    n = (usage or {}).get("completion_tokens")
    first, last = rec.get("_first_content_t"), rec.get("_last_content_t")
    if n and first and last and last > first:
        rec["timings"] = {"predicted_n": n, "predicted_ms": int((last - first) * 1000),
                          "predicted_per_second": round(n / (last - first), 1)}
    pt = (usage or {}).get("prompt_tokens"); fts = rec.get("first_token_s")
    if pt and fts and fts > 0:
        pre = pt / fts
        # near-instant first_token => prompt was prefix-cached: cache artifact,
        # blank the "prefill speed" (reference L539-544).
        rec["prefill_tps"] = round(pre, 1) if pre <= 8000 else None
    if err:
        rec["error"] = {"message": err}

    # Cache attribution AFTER the usage assignments above: the hook mutates or
    # creates rec["usage"]; running it before `if usage: rec["usage"] = usage`
    # let the caller's fresh engine dict (non-stream path) clobber it — found
    # live on .231 2026-12-06 (stream path shared the dict object, so the suite
    # missed it until T19 was extended to the non-stream shape).
    if METRICS_SAMPLE and not rec.get("_if_done"):
        rec["_if_done"] = True
        _cache_attribute(rec, _if_end(rec))

    # ---- body record (before stripping internals from the meta record) ----
    want_body = (CAPTURE and (rec.get("_key_row") or {}).get("capture", True)
                 and rec["auth"] == "ok")
    body_rec = None
    if want_body:
        try:
            body_rec = {
                "rid": rec["rid"], "ts": rec["ts"], "key_id": rec.get("key_id"),
                "owner": rec.get("owner"), "client_ip": rec.get("client_ip"),
                "path": rec.get("path"),
                "request": rec.get("_req_payload"),
                "response_text": "".join(out_parts) if out_parts else None,
                "reasoning_text": "".join(rea_parts) if rea_parts else None,
                "response_raw": response_raw,
            }
            rec["_captured"] = True
        except Exception as e:
            _journal(f"ERROR body record build failed rid={rec.get('rid')}: {e}")

    # ---- metadata record ----
    meta = {k: v for k, v in rec.items() if not k.startswith("_")}
    meta.pop("started_at", None)
    meta["captured"] = rec["_captured"]
    if body_rec is not None:
        log_body(body_rec)
    log_meta(meta)

# --------------------------------------------------------------- handler ----
HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
              "te", "trailers", "transfer-encoding", "upgrade", "content-length",
              "content-encoding", "date", "server"}

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "coreme-llm-proxy/2.0"
    headers_sent = False

    def log_message(self, *a):  # quiet (journal carries the audit trail)
        pass

    # -- helpers --
    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def send_response(self, code, message=None):
        self.headers_sent = True
        return super().send_response(code, message)

    def _split(self):
        u = urllib.parse.urlsplit(self.path)
        return u.path, urllib.parse.parse_qs(u.query)

    def _read_body(self):
        """Content-Length OR chunked, capped at MAX_BODY (raises BodyTooLarge
        BEFORE buffering more than the cap)."""
        te = (self.headers.get("Transfer-Encoding", "") or "").lower()
        if "chunked" in te:
            data = bytearray()
            while True:
                line = self.rfile.readline().strip()
                if not line:
                    break
                try:
                    size = int(line.split(b";")[0], 16)
                except Exception:
                    break
                if size == 0:
                    self.rfile.readline()
                    break
                if len(data) + size > MAX_BODY:
                    raise BodyTooLarge()
                data += self.rfile.read(size)
                self.rfile.readline()
            return bytes(data)
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > MAX_BODY:
            raise BodyTooLarge()
        return self.rfile.read(n) if n else b""

    def _upstream_conn(self):
        return http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=UP_TIMEOUT)

    def _fwd_headers(self):
        """AUTH INVERSION (handoff §5): the client's Authorization is stripped
        and replaced by the engine key on EVERY call. Hop-by-hop + framing
        headers dropped (reference L773-782 behaviour)."""
        out = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in ("host", "connection", "keep-alive", "content-length",
                      "transfer-encoding", "accept-encoding",
                      "authorization", "proxy-authorization"):
                continue
            out[k] = v
        if ENGINE_KEY:
            out["Authorization"] = f"Bearer {ENGINE_KEY}"
        client = self.client_address[0]
        xff = out.get("X-Forwarded-For")
        out["X-Forwarded-For"] = f"{xff}, {client}" if xff else client
        return out

    # -- auth --
    def _log_body_reject(self, path, row, status, msg):
        """413 etc. AFTER auth: still audit-worthy (post-auth reject)."""
        client = self.client_address[0]
        log_meta({
            "rid": f"obs-{int(time.time()*1000):x}-{os.urandom(2).hex()}",
            "ts": _ts_iso(), "vllm_id": None,
            "key_id": (row or {}).get("key_id"), "owner": (row or {}).get("owner"),
            "client_ip": client, "path": path, "model": None,
            "engine": ENGINE_LABEL,
            "state": "rejected", "stream": None, "fmt": None, "tools": None,
            "auth": "ok", "http_status": status,
            "wallclock_s": 0.0, "first_token_s": None, "usage": None,
            "timings": None, "finish_reason": None,
            "error": {"message": msg}, "sess": None, "captured": False,
        })
        _journal(f"BODY REJECT {status} from {client} path={path}: {msg}")

    def _deny(self, code, row, reason, path, auth="ok"):
        """401/403 + audit record (source IP is the completeness detector)."""
        client = self.client_address[0]
        rid = f"obs-{int(time.time()*1000):x}-{os.urandom(2).hex()}"
        rec = {
            "rid": rid, "ts": _ts_iso(), "vllm_id": None,
            "key_id": (row or {}).get("key_id"), "owner": (row or {}).get("owner"),
            "client_ip": client, "path": path, "model": None,
            "engine": ENGINE_LABEL,
            "state": "rejected", "stream": None, "fmt": None, "tools": None,
            "auth": reason, "http_status": code,
            "wallclock_s": 0.0, "first_token_s": None, "usage": None,
            "timings": None, "finish_reason": None,
            "error": {"message": f"auth {reason}"}, "sess": None, "captured": False,
        }
        log_meta(rec)
        _journal(f"AUTH REJECT {reason} from {client} path={path} "
                 f"key_id={(row or {}).get('key_id')}")
        # Self-diagnosing reject body (2026-12-09, client-a no-key 401s): the
        # no-key case is the client-misconfig signature (opencode with a
        # missing/empty apiKey {file:} ref sends NO Authorization header at
        # all). Name the bug in the body so the client UI surfaces the fix
        # instead of an opaque "unauthorized". Record message stays "auth <r>".
        hints = {
            "no-key": ("unauthorized — no Authorization header presented; if this "
                       "is opencode: check the provider apiKey {file:…} reference "
                       "and that the key file exists and is non-empty"),
            "bad-key": ("unauthorized — Authorization header presented but it does "
                        "not match any enabled key"),
        }
        msg = hints.get(reason) or ("unauthorized" if code == 401
                                    else ("key disabled" if reason == "disabled"
                                          else "key expired"))
        self._json({"error": {"message": msg, "type": "authentication_error"}}, code)

    def _auth(self, path):
        """Returns the key row on success; sends the deny response otherwise."""
        h = self.headers.get("Authorization", "") or ""
        tok = h[7:].strip() if h.lower().startswith("bearer ") else h.strip()
        if not tok:
            self._deny(401, None, "no-key", path)
            return None
        row, reason = KEYS.lookup(tok)
        if reason != "ok":
            self._deny(403 if reason in ("disabled", "expired") else 401, row, reason, path)
            return None
        return row

    # -- verbs --
    def do_GET(self):
        path, _ = self._split()
        if path == "/healthz":
            return self._healthz()
        if path in OPEN_GET_PATHS:
            return self._passthrough("GET", self.path, None, None)
        # everything else requires a key
        row = self._auth(path)
        if row is None:
            return
        return self._passthrough("GET", self.path, None, row)

    def do_POST(self):
        path, _ = self._split()
        if path in INFERENCE_PATHS:
            row = self._auth(path)          # auth BEFORE buffering any body
            if row is None:
                return
            return self._proxy_capture(path, row)
        # unknown POST: gated, passed through, minimal audit record
        row = self._auth(path)
        if row is None:
            return
        try:
            body = self._read_body()
        except BodyTooLarge:
            self._log_body_reject(path, row, 413, "request body too large")
            return self._json({"error": {"message": "request body too large"}}, 413)
        except Exception as e:
            return self._json({"error": {"message": f"body read error: {e}"}}, 400)
        return self._passthrough("POST", self.path, body, row)

    def _healthz(self):
        ok = False
        try:
            with socket.create_connection((UP_HOST, UP_PORT), timeout=1.0):
                ok = True
        except Exception:
            pass
        with lock:
            nkeys = KEYS.count if KEYS else 0
        with _log_errors_lock:
            log_errors, log_last_error = _log_errors, _log_last_error
        self._json({"ok": True, "upstream_ok": ok, "keys": nkeys,
                    "model_label": MODEL_LABEL, "build": BUILD_ID,
                    "log_errors": log_errors,
                    "log_last_error": log_last_error,
                    "version": "0.1"},
                   200 if ok else 503)

    # -- plumbing --
    def _passthrough(self, method, path, body, row):
        rid = f"obs-{int(time.time()*1000):x}-{os.urandom(2).hex()}"
        t0 = time.time()
        client = self.client_address[0]
        status, err = None, None
        conn = None
        try:
            conn = self._upstream_conn()
            conn.request(method, path, body=body, headers=self._fwd_headers())
            resp = conn.getresponse()
            status = resp.status
            data = resp.read()
            self.send_response(status)
            for k, v in resp.getheaders():
                if k.lower() not in HOP_BY_HOP:
                    self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if data:
                self.wfile.write(data)
            conn.close()
        except Exception as e:
            err = f"upstream error: {type(e).__name__}: {e}"   # dunder: no mangling in-class
            if not self.headers_sent:
                self._json({"error": {"message": err}}, 502)
        finally:
            try:
                if conn:
                    conn.close()
            except Exception:
                pass
        # minimal audit record for non-inference traffic
        meta = {
            "rid": rid, "ts": _ts_iso(), "vllm_id": None,
            "key_id": (row or {}).get("key_id"), "owner": (row or {}).get("owner"),
            "client_ip": client, "path": path, "model": None,
            "engine": ENGINE_LABEL,
            "state": "error" if err else ("completed" if status and 200 <= status < 400 else "error"),
            "stream": None, "fmt": "passthrough", "tools": None,
            "auth": "ok" if row else "open", "http_status": status,
            "wallclock_s": round(time.time() - t0, 3), "first_token_s": None,
            "usage": None, "timings": None, "finish_reason": None,
            "error": ({"message": err} if err else None), "sess": None,
            "captured": False,
        }
        # LAB R1 + R1ext (2026-12-07): suppress the audit record for EVERY
        # open passthrough (row is None => unauthenticated => auth=="open"),
        # whether the engine answered 2xx or refused the connection. Open
        # endpoints carry no inference, so an open record there is never
        # missed-client evidence; a ConnectionRefused during an engine outage
        # is engine-health signal (Prometheus `up`, Kuma), not event audit.
        # The request stays visible in the journal (one line here; the 502
        # line below on failure). Authenticated passthroughs and every auth
        # reject keep their records unchanged.
        # LP_AUDIT_OPEN_PASSTHROUGH=1 restores writing (kill-switch).
        if row is None and not AUDIT_OPEN_PASSTHROUGH:
            _journal(f"open passthrough {method} {path} from {client} -> "
                     f"{status if status is not None else 'err'} "
                     f"(audit record suppressed; LP_AUDIT_OPEN_PASSTHROUGH=1 restores)")
        else:
            log_meta(meta)
        if err:
            _journal(f"502 passthrough {method} {path} from {client}: {err}")

    # -- the capture proxy (reference _proxy_capture, logging rewired) --
    def _proxy_capture(self, path, row):
        try:
            raw = self._read_body()
        except BodyTooLarge:
            self._log_body_reject(path, row, 413, "request body too large")
            return self._json({"error": {"message": "request body too large"}}, 413)
        except Exception as e:
            return self._json({"error": {"message": f"body read error: {e}"}}, 400)
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            payload = {}
        stream = bool(payload.get("stream"))
        fmt = "stream" if stream else "json"
        if path == "/v1/embeddings":
            fmt = "embeddings"
        if payload.get("tools"):
            fmt = ("stream-tools" if stream else "tool-call")
        # transparently request per-request usage on streams (reference L800-801)
        if stream and "stream_options" not in payload:
            payload["stream_options"] = {"include_usage": True}
        fwd_body = json.dumps(payload, ensure_ascii=False).encode()

        rid = f"obs-{int(time.time()*1000):x}-{os.urandom(2).hex()}"
        client = self.client_address[0]
        rec = new_record(rid, path, payload.get("model"), stream, payload,
                         row, client, "ok", fmt)
        rec["_key_row"] = row
        if METRICS_SAMPLE:
            _if_add(rec)
        conn = None
        try:
            conn = self._upstream_conn()
            conn.request("POST", path, body=fwd_body, headers=self._fwd_headers())
            resp = conn.getresponse()
            status = resp.status
            if stream:
                self.send_response(status)
                self.send_header("Content-Type",
                                 resp.getheader("Content-Type", "text/event-stream"))
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                buf = ""
                client_gone = False
                while True:
                    chunk = resp.read1(65536) if hasattr(resp, "read1") else resp.read(1)
                    if not chunk:
                        break
                    if not client_gone:
                        try:
                            self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                            self.wfile.flush()
                        except Exception:
                            client_gone = True   # keep teeing; don't abort upstream read
                            # audit: the client stopped (opencode esc/abort, browser
                            # close...). The engine runs to completion, so usage stays
                            # real — but the record must say the response was cut short.
                            rec["client_gone"] = True
                            rec["client_gone_s"] = round(time.time() - rec["started_at"], 3)
                    if rec is not None:
                        try:
                            buf += chunk.decode("utf-8", "replace")
                            buf = _sse_apply(buf, rec)
                        except Exception:
                            pass
                try:
                    _sse_apply(buf + "\n\n", rec)   # flush trailing event
                except Exception:
                    pass
                if not client_gone:
                    try:
                        self.wfile.write(b"0\r\n\r\n")
                    except Exception:
                        pass
                finalize(rec, status, rec["_out"], rec["_rea"], rec.get("usage"),
                         rec.get("vllm_id"), rec.get("finish_reason"), None,
                         None if 200 <= status < 400 else f"HTTP {status}")
            else:
                data = resp.read()
                self.send_response(status)
                self.send_header("Content-Type",
                                 resp.getheader("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                try:
                    self.wfile.write(data)
                except Exception:
                    # best-effort detection for the non-streaming shape (a single
                    # write can land in the socket buffer before the RST arrives);
                    # inference clients stream, so the streaming path is the real one
                    rec["client_gone"] = True
                    rec["client_gone_s"] = round(time.time() - rec["started_at"], 3)
                err = None if 200 <= status < 400 else f"HTTP {status}"
                out_parts, rea_parts, usage, vid, finish = [], [], None, None, None
                resp_raw = None
                try:
                    j = json.loads(data.decode("utf-8", "replace"))
                    resp_raw = j
                    vid = j.get("id")
                    usage = _usage_from_json(j)
                    ch = (j.get("choices") or [{}])
                    if ch:
                        msg = ch[0].get("message") or {}
                        if msg.get("content"):
                            out_parts.append(msg["content"])
                        rz = msg.get("reasoning_content") or msg.get("reasoning")
                        if rz:
                            rea_parts.append(rz)
                        finish = ch[0].get("finish_reason")
                    # non-streaming: no token-by-token window -> no decode speed
                    rec["first_token_s"] = round(time.time() - rec["started_at"], 3)
                except Exception:
                    pass
                finalize(rec, status, out_parts, rea_parts, usage, vid, finish,
                         None, err, response_raw=resp_raw)
        except Exception as e:
            # NB: __name__ (dunder) — a single trailing underscore would be
            # name-mangled inside this class and crash the error path itself
            # (latent bug found 2026-12-06 by the T19 repro).
            msg = f"upstream error: {type(e).__name__}: {e}"
            if not self.headers_sent:
                self._json({"error": {"message": msg}}, 502)
            finalize(rec, None, rec["_out"], rec["_rea"], rec.get("usage"),
                     rec.get("vllm_id"), rec.get("finish_reason"), None, msg)
            _journal(f"502 capture {path} from {client}: {msg}")
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

# ------------------------------------------------------------------ main ----
class Server(ThreadingHTTPServer):
    """Suppress cosmetic journal noise: client-side connection resets / pool
    churn (opencode & friends reset idle keep-alive connections) raise
    ConnectionResetError inside handle_one_request BEFORE any proxy code runs —
    stdlib socketserver logs it as an unhandled exception. Not a fault: no
    request started, nothing was lost. Real errors still propagate."""
    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _reload_keys(*_a):
    try:
        n = KEYS.load()
        _journal(f"keys reloaded (SIGHUP): {n} entries")
    except Exception as e:
        _journal(f"ERROR keys reload failed: {type(e).__name}: {e} (keeping old table)")

def main():
    global ENGINE_KEY, KEYS
    ENGINE_KEY = _load_engine_key()
    if not ENGINE_KEY:
        _journal("FATAL: no engine key (VM_PROVIDER_KEY_FILE) — refusing to start. "
                 "The engine must run with VLLM_API_KEY; see README-Proxy.md.")
        sys.exit(2)
    try:
        KEYS = KeyTable(KEYS_FILE)
    except Exception as e:
        _journal(f"FATAL: key table unreadable ({KEYS_FILE}): {e} — refusing to start")
        sys.exit(2)
    os.makedirs(LOG_DIR, exist_ok=True)
    signal.signal(signal.SIGHUP, _reload_keys)
    Housekeeper().start()
    if METRICS_SAMPLE:
        threading.Thread(target=_cache_baseline, daemon=True,
                         name="cache-baseline").start()
    srv = Server((BIND, PORT), Handler)
    srv.daemon_threads = True
    _journal(f"listening {BIND}:{PORT} -> {UP_HOST}:{UP_PORT}  keys={KEYS.count}  "
             f"capture={'on' if CAPTURE else 'off'}  max_body={MAX_BODY // (1024*1024)}MB  "
             f"log={LOG_DIR}  cache_sample={'on' if METRICS_SAMPLE else 'off'}  "
             f"openpass_audited={'on' if AUDIT_OPEN_PASSTHROUGH else 'off'}  "
             f"(bodies>{BODY_DAYS}d, meta>{META_DAYS}d)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == "__main__":
    main()
