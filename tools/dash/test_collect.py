#!/usr/bin/env python3
"""test_collect.py — local acceptance test for the unified collector-dash (P4).

Runs entirely on the dev box (the control node), NO ssh and NO real lanes: builds two
synthetic "box" log dirs (today + yesterday requests JSONL, today plain /
yesterday gzipped bodies), a synthetic auth file (known test password — never
a real one), starts collect.py in LOCAL mode (COLLECT_LANE_n_MODE=local) on
127.0.0.1:21481, and exercises:

  C1  /healthz open, no auth, JSON ok, both lanes present
  C2  / without auth -> 401 + WWW-Authenticate
  C3  / with auth -> 200, BOTH engine labels, Engine column, htmx live region
  C4  engine filter: exact match, other lane's rows gone
  C5  owner filter works
  C6  XSS: script tag in owner is escaped
  C7  fragment: first GET 200 + ETag; same 'since' -> 204 (htmx no-swap)
  C8  fragment: If-None-Match -> 304
  C9  live tail: appending a record to a box file shows up in the next poll
  C10 detail page renders (rid from lane 2, yesterday gzipped body found)
  C11 meta.json / body.json downloads are attachments with full JSON
  C12 unknown rid -> 404 page
  C13 /people renders (owner cards, key x IP cross-tab)
  C14 /health renders (both lane names, RAM record tiles)
  C15 brute-force throttle: 15 bad auths (XFF-spoofed IP) -> 429
  C16 merge.py ssh backend: marker parse + offset accounting (fake runner)
  C17 merge.py: rid dedup + partial-line carry (fake runner)
  C18 merge.py: rotation (size < offset) resets and re-reads (fake runner)
  C19 MergedStore window logic: days=1 today-only; back=1 yesterday
  C20 MergedStore: engine/model/status/auth filter combination
  C21 /htmx.min.js served open + cacheable
  C22 display TZ: a UTC-offset record renders in Paris time (not recorded UTC)
  C23 client_gone record: stopped chip on the merged page
  C24 health "last record" tile rendered as a display-TZ clock
  C25 finish chips: "⛔ length (cap)" + "✓ done" on the merged page
  C26 cache genuine zero renders 0.0% (not —) on the merged page
  C31 windowed cache-rate math (vllm + sglang flavors, scrape parsing, empty)
  C32 health cache-hit tile + healthz cache_hit_window (graceful without
      samples)

Usage: python3 tools/dash/test_collect.py   (exit 0 = all pass)
"""
from __future__ import annotations
import base64
import datetime
import gzip
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

BASE = "/tmp/opencode/collecttest"
PORT = 21481
PASS = "test-pass-not-real-2"
AUTH_FILE = os.path.join(BASE, "htpasswd")

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def wait_port(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except Exception:
            time.sleep(0.15)
    return False


def req(path, auth=None, headers=None, timeout=15):
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if auth:
        tok = base64.b64encode(auth.encode()).decode()
        r.add_header("Authorization", "Basic " + tok)
    for k, v in (headers or {}).items():
        r.add_header(k, v)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode("utf-8", "replace")


AUTH = f"dash:{PASS}"


def rec(rid, ts, engine, owner="ops-user", key_id="k-test01", ip="192.0.2.238",
        path="/v1/chat/completions", model="qwen4-35b-a3b-nvfp4", status=200,
        auth="ok", state="completed", pin=1000, pout=100, captured=True,
        cached=None):
    return {"rid": rid, "ts": ts, "vllm_id": "chatcmpl-x", "key_id": key_id,
            "owner": owner, "client_ip": ip, "path": path, "model": model,
            "engine": engine, "state": state, "stream": True, "fmt": "stream-tools",
            "tools": True, "auth": auth, "http_status": status, "wallclock_s": 1.5,
            "first_token_s": 0.1,
            "usage": {"prompt_tokens": pin, "completion_tokens": pout,
                      "total_tokens": pin + pout, "reasoning_tokens": 10,
                      "cached_tokens": cached},
            "timings": {"predicted_n": pout, "predicted_ms": 1500},
            "finish_reason": "stop", "sess": "ab12cd34ef56", "captured": captured,
            "error": None}


def setup():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(BASE)
    today = datetime.date.today()
    yest = today - datetime.timedelta(days=1)
    d0, d1 = today.strftime("%Y%m%d"), yest.strftime("%Y%m%d")
    now = datetime.datetime.now().astimezone()
    ts0 = now.isoformat()
    ts1 = (now - datetime.timedelta(hours=5)).isoformat()

    for box, engine in ((f"{BASE}/box1", "laneA vLLM"), (f"{BASE}/box2", "laneB SGLang")):
        os.makedirs(box)
        # today: 3 records (one rejected probe)
        lines = [
            rec(f"obs-today-{box[-1]}a", ts0, engine),
            rec(f"obs-today-{box[-1]}b", ts0, engine, owner="client-a", key_id="k-test02",
                ip="192.0.2.238", model="qwen4-35b-a3b"),
            rec(f"obs-today-{box[-1]}c", ts0, engine, owner=None, key_id=None,
                path="/health", status=401, auth="no-key", state="rejected",
                pin=0, pout=0, captured=False),
        ]
        with open(os.path.join(box, f"requests-{d0}.jsonl"), "w") as f:
            for r in lines:
                f.write(json.dumps(r) + "\n")   # proxy writer format: json.dumps defaults
        # yesterday: 2 records (for window/prev checks)
        ylines = [rec(f"obs-yest-{box[-1]}a", ts1, engine),
                  rec(f"obs-yest-{box[-1]}b", ts1, engine, owner="ssh-user", key_id="k-test03")]
        with open(os.path.join(box, f"requests-{d1}.jsonl"), "w") as f:
            for r in ylines:
                f.write(json.dumps(r) + "\n")
        # bodies: box1 today plain, box2 yesterday gz
    b1 = rec_body("obs-today-1a", "hello box1")
    with open(os.path.join(BASE, "box1", f"bodies-{d0}.jsonl"), "w") as f:
        f.write(json.dumps(b1) + "\n")
    b2 = rec_body("obs-yest-2b", "hello box2 gz")
    with open(os.path.join(BASE, "box2", f"bodies-{d1}.jsonl.gz"), "wb") as f:
        with gzip.GzipFile(fileobj=f, mode="wb") as gf:
            gf.write((json.dumps(b2) + "\n").encode())
    # XSS probe record (today, box2)
    with open(os.path.join(BASE, "box2", f"requests-{d0}.jsonl"), "a") as f:
        f.write(json.dumps(rec("obs-today-2x", ts0, "laneB SGLang",
                               owner="<script>alert(1)</script>")) + "\n")

    # Fix A/B fixtures (box2 = the UTC-offset box, like the real laneB lane):
    # a record whose ts carries +00:00, and a stopped (client_gone) record.
    import zoneinfo
    utc = datetime.timezone.utc
    tz_real = now - datetime.timedelta(hours=2)
    tz_rec = rec("obs-tz-2u", tz_real.astimezone(utc).isoformat(timespec="milliseconds"),
                 "laneB SGLang", owner="tzcheck")
    stop_rec = rec("obs-stop-2s", ts0, "laneB SGLang", owner="stopcheck")
    stop_rec["client_gone"] = True
    stop_rec["client_gone_s"] = 3.5
    with open(os.path.join(BASE, "box2", f"requests-{d0}.jsonl"), "a") as f:
        for r in (tz_rec, stop_rec):
            f.write(json.dumps(r) + "\n")
    # token-cap fixture (box1): finish_reason=length + requested max_tokens
    cap_rec = rec("obs-cap-1c", ts0, "laneA vLLM", owner="capcheck")
    cap_rec["finish_reason"] = "length"
    cap_rec["max_tokens"] = 500
    with open(os.path.join(BASE, "box1", f"requests-{d0}.jsonl"), "a") as f:
        f.write(json.dumps(cap_rec) + "\n")
    # cache-reporting fixture: genuine zero -> 0.0% (not —)
    with open(os.path.join(BASE, "box1", f"requests-{d0}.jsonl"), "a") as f:
        f.write(json.dumps(rec("obs-cache-1z", ts0, "laneA vLLM",
                               owner="capcheck", pin=1000, cached=0)) + "\n")
    consts = {
        "TZ_PARIS_HMS": tz_real.astimezone(zoneinfo.ZoneInfo("Europe/Paris")).strftime("%H:%M:%S"),
        "TZ_RAW_UTC_HMS": tz_real.astimezone(utc).strftime("%H:%M:%S"),
    }

    # synthetic auth file (same format as setup-auth.py)
    salt = os.urandom(16)
    h = hashlib.scrypt(PASS.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    with open(AUTH_FILE, "w") as f:
        f.write(f"dash${salt.hex()}${h.hex()}\n")
    os.chmod(AUTH_FILE, 0o600)
    return consts


def rec_body(rid, text):
    return {"rid": rid, "ts": datetime.datetime.now().astimezone().isoformat(),
            "key_id": "k-test01", "owner": "ops-user", "client_ip": "192.0.2.238",
            "request": {"model": "m", "messages": [{"role": "user", "content": text}]},
            "response_text": text + " response", "reasoning_text": None,
            "response_raw": None}


def start_server():
    env = dict(os.environ)
    env.update({
        "COLLECT_BIND": "127.0.0.1", "COLLECT_PORT": str(PORT),
        "COLLECT_AUTH_FILE": AUTH_FILE, "COLLECT_POLL_S": "1",
        "COLLECT_PAGE_SIZE": "100", "COLLECT_CONV_PAGE": "50",
        "COLLECT_RING_MAX": "5000",
        "COLLECT_LANE_1_NAME": "laneA vLLM", "COLLECT_LANE_1_SHORT": "lane A",
        "COLLECT_LANE_1_MODE": "local", "COLLECT_LANE_1_LOG_DIR": f"{BASE}/box1",
        "COLLECT_LANE_2_NAME": "laneB SGLang", "COLLECT_LANE_2_SHORT": "laneB",
        "COLLECT_LANE_2_MODE": "local", "COLLECT_LANE_2_LOG_DIR": f"{BASE}/box2",
        "DASH_ENGINE_LABEL": "unified lane A+laneB",
    })
    return subprocess.Popen([sys.executable, os.path.join(HERE, "collect.py")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, preexec_fn=os.setsid)


# ------------------------------------------------------- unit: merge.py -----
def unit_merge_checks():
    import merge

    today = datetime.date.today().strftime("%Y%m%d")
    path = f"/var/log/llm-proxy/requests-{today}.jsonl"
    r1 = rec("obs-u1", datetime.datetime.now().astimezone().isoformat(), "E1")
    line1 = json.dumps(r1) + "\n"

    calls = []

    def fake_ok(remote, timeout=12):
        calls.append(remote)
        data = line1.encode()
        return 0, f"CDASH {len(data)} {path}\n".encode() + data, b""

    lt = merge.LaneTail("T1", host="h", log_dir="/var/log/llm-proxy",
                        runner=fake_ok)
    ok = lt.refresh()
    check("C16 ssh backend: marker parse + ring + offset",
          ok and len(lt.ring) == 1 and lt.off == len(line1.encode())
          and lt.last_path == path and "tail -c +1" in calls[-1],
          f"ring={len(lt.ring)} off={lt.off}")

    # C16c remote-command quoting: $(date …) must stay OUTSIDE single quotes
    # (production bug 2026-12-06: quoted -> literal filename -> stat 0)
    q_ok = ("requests-'$(date +%Y%m%d)'.jsonl'" in lt._cmd_full(0)
            and "requests-'$(date -d '-1 day' +%Y%m%d)'.jsonl'" in lt._cmd_full(1)
            and "requests-'$(date" in lt._cmd_search("requests", "obs-x")
            and "tail -c +" in lt._cmd_refresh(0))
    check("C16c remote cmd quoting: date substitution unquoted", q_ok,
          lt._cmd_full(0)[:120])

    # C17 dedup + partial carry
    def fake_partial(remote, timeout=12):
        # same record again (dedup) + a partial line (no newline)
        part = json.dumps(rec("obs-u2", r1["ts"], "E1"))
        return 0, f"CDASH {lt.off + len(part) + 10} {path}\n".encode() + (part + "\nxx").encode(), b""

    lt.runner = fake_partial
    lt.refresh()
    check("C17 rid dedup + partial-line carry",
          len(lt.ring) == 2 and lt.carry == b"xx",
          f"ring={len(lt.ring)} carry={lt.carry!r}")

    # C18 rotation: marker size < offset -> re-read at offset 0
    rot_calls = []

    def fake_rot(remote, timeout=12):
        rot_calls.append(remote)
        new = json.dumps(rec("obs-u3", r1["ts"], "E2")) + "\n"
        size = len(new.encode())
        n = 2 if size < lt.off else 1   # first call reports the OLD big size
        return 0, f"CDASH {size if n == 2 else lt.off + 100} {path}\n".encode() + new.encode(), b""

    lt2 = merge.LaneTail("T2", host="h", log_dir="/var/log/llm-proxy",
                         runner=fake_rot)
    lt2.off = 100000          # pretend we consumed a big old file
    lt2.last_path = path
    lt2.refresh()
    check("C18 rotation resets + re-reads",
          len(rot_calls) == 2 and "tail -c +1 " in rot_calls[1]
          and any(r.get("rid") == "obs-u3" for r in lt2.ring),
          f"calls={len(rot_calls)} ring={len(lt2.ring)}")

    # C19/C20 MergedStore windows + filters
    st = merge.MergedStore([lt])
    # lt ring: obs-u1 + obs-u2 (today, E1); obs-u3 lives in lt2's ring
    y = rec("obs-y1", (datetime.datetime.now().astimezone() - datetime.timedelta(hours=30)).isoformat(), "E1")
    lt.ring.append(y)
    t_only = st.scan_meta(1)
    check("C19 window days=1 excludes yesterday",
          all(r["rid"] != "obs-y1" for r in t_only) and len(t_only) == 2,
          f"n={len(t_only)}")
    prev = st.scan_meta(1, back=1)
    check("C19 window back=1 is yesterday",
          len(prev) == 1 and prev[0]["rid"] == "obs-y1", f"n={len(prev)}")

    multi = merge.MergedStore([lt, lt2])
    f_engine = multi.scan_meta(1, engine="E1")
    check("C20 engine filter exact", all(r.get("engine") == "E1" for r in f_engine)
          and len(f_engine) == 2, f"n={len(f_engine)}")
    f_combo = multi.scan_meta(1, status="4xx", auth="no-key")
    check("C20 status+auth filter combo (empty on synthetic ok-records)",
          f_combo == [], f"n={len(f_combo)}")
    check("C20 engines() union", multi.engines() == ["E1", "E2"],
          str(multi.engines()))

    # C31 windowed cache rate (synthetic metric samples, unit)
    lt3 = merge.LaneTail("W1", log_dir="/tmp")
    lt3.cache_flavor = "vllm"
    lt3.metrics.append((time.time() - 60, 1000.0, 1100.0))
    lt3.metrics.append((time.time() - 30, 1500.0, 1650.0))
    lt3.metrics.append((time.time() - 5, 2000.0, 2200.0))
    w = lt3.cache_window(300)
    check("C31a windowed rate — vllm flavor (d hits / d queries)",
          w is not None and abs(w["rate"] - 1000.0 / 1100.0) < 1e-9
          and w["samples"] == 3, f"w={w}")
    lt3.cache_flavor = "sglang"
    lt3.metrics.clear()
    lt3.metrics.append((time.time() - 60, 10000.0, 500.0))
    lt3.metrics.append((time.time() - 5, 12000.0, 700.0))
    w2 = lt3.cache_window(300)
    check("C31b windowed rate — sglang flavor (1 - d uncached / d prompt)",
          w2 is not None and abs(w2["rate"] - 1800.0 / 2000.0) < 1e-9,
          f"w2={w2}")
    lt3.metrics.clear()
    check("C31c empty series -> None (graceful)",
          lt3.cache_window(300) is None)
    lt4 = merge.LaneTail("W2", log_dir="/tmp", metrics_url="http://x/metrics")
    ok_v = lt4.sample_metrics(
        fetch=lambda u: "vllm:prefix_cache_hits_total 10\n"
                        "vllm:prefix_cache_queries_total 12\n")
    ok_s = lt4.sample_metrics(
        fetch=lambda u: "sglang:prompt_tokens_histogram_sum 7\n"
                        "sglang:uncached_prompt_tokens_histogram_sum 1\n")
    ok_b = lt4.sample_metrics(fetch=lambda u: "nothing here\n")
    check("C31d scrape parses vllm + sglang flavors, rejects unknown",
          ok_v and ok_s and not ok_b and lt4.cache_flavor == "vllm"
          and len(lt4.metrics) == 2 and lt4.metrics_errors == 1,
          f"flavor={lt4.cache_flavor} n={len(lt4.metrics)} "
          f"err={lt4.metrics_errors}")


# --------------------------------------------------------- HTTP checks ------
def http_checks(C):
    # startup race guard: wait until BOTH lanes finished their staggered seed
    for _ in range(50):
        code, _, body = req("/healthz")
        try:
            j = json.loads(body)
            if all(l["records"] > 0 for l in j.get("lanes", [])):
                break
        except Exception:
            pass
        time.sleep(0.2)

    # C1 healthz open
    code, _, body = req("/healthz")
    j = {}
    try:
        j = json.loads(body)
    except Exception:
        pass
    check("C1 /healthz open JSON, both lanes",
          code == 200 and j.get("ok") is True and len(j.get("lanes", [])) == 2
          and all(l["records"] > 0 for l in j.get("lanes", [])),
          f"code={code} body={body[:200]}")

    # C2 no auth
    code, hdrs, _ = req("/")
    check("C2 / without auth -> 401 + realm",
          code == 401 and "basic" in hdrs.get("WWW-Authenticate", "").lower(),
          f"code={code}")

    # C3 merged page
    code, _, body = req("/", auth=AUTH)
    has_both = ("laneA vLLM" in body) and ("laneB SGLang" in body)
    check("C3 / merged: both engines + Engine col + htmx live region",
          code == 200 and has_both and "<th>Engine</th>" in body
          and 'id="live"' in body and "hx-trigger" in body
          and '/htmx.min.js' in body,
          f"code={code} both={has_both}")

    # C4 engine filter
    code, _, body = req("/?engine=laneA+vLLM", auth=AUTH)
    check("C4 engine filter: only lane-1 rows",
          code == 200 and '<span class="pill">laneB SGLang</span>' not in body
          and '<span class="pill">laneA vLLM</span>' in body,
          f"code={code}")

    # C5 owner filter
    code, _, body = req("/?owner=client-a", auth=AUTH)
    check("C5 owner filter", code == 200 and "client-a" in body
          and "ops-user" not in body.split("<tbody>")[1].split("</tbody>")[0],
          f"code={code}")

    # C6 XSS
    code, _, body = req("/", auth=AUTH)
    check("C6 XSS escaped",
          "<script>alert(1)</script>" not in body and "&lt;script&gt;alert(1)&lt;/script&gt;" in body,
          f"code={code}")

    # C7 fragment 200+ETag then 204 on same since
    code, hdrs, body = req("/frag/requests", auth=AUTH)
    etag = hdrs.get("ETag", "")
    since = etag.strip('"')
    code2, hdrs2, body2 = req(f"/frag/requests?since={since}", auth=AUTH)
    check("C7 fragment: 200+ETag, then 204 no-swap on same since",
          code == 200 and etag and code2 == 204 and body2 == "",
          f"code={code} etag={etag!r} code2={code2}")

    # C8 If-None-Match -> 304
    code3, _, _ = req("/frag/requests", auth=AUTH, headers={"If-None-Match": etag})
    check("C8 fragment: If-None-Match -> 304", code3 == 304, f"code={code3}")

    # C9 live tail: append to box1 today file
    today = datetime.date.today().strftime("%Y%m%d")
    newr = rec("obs-live-9", datetime.datetime.now().astimezone().isoformat(),
               "laneA vLLM", owner="livecheck")
    with open(f"{BASE}/box1/requests-{today}.jsonl", "a") as f:
        f.write(json.dumps(newr) + "\n")
    time.sleep(2.2)   # > one poll cycle (1 s) + margin
    code, _, body = req("/frag/requests", auth=AUTH)
    check("C9 live tail picks up appended record",
          code == 200 and "obs-live-9" in body and "livecheck" in body,
          f"code={code}")

    # C10 detail: rid on lane 2, yesterday gzipped body
    code, _, body = req("/r/obs-yest-2b", auth=AUTH)
    check("C10 detail page (gz body found)",
          code == 200 and "ssh-user" in body and "hello box2 gz" in body,
          f"code={code}")

    # C11 downloads
    code, hdrs, body = req("/r/obs-today-1a/body.json", auth=AUTH)
    ok11 = code == 200 and "attachment" in hdrs.get("Content-Disposition", "")
    try:
        j = json.loads(body)
        ok11 = ok11 and j.get("rid") == "obs-today-1a"
    except Exception:
        ok11 = False
    check("C11 body.json attachment", ok11, f"code={code}")

    # C12 unknown rid
    code, _, _ = req("/r/obs-does-not-exist", auth=AUTH)
    check("C12 unknown rid -> 404", code == 404, f"code={code}")

    # C13 people
    code, _, body = req("/people", auth=AUTH)
    check("C13 /people renders",
          code == 200 and "Key × IP cross-tab" in body and "client-a" in body,
          f"code={code}")

    # C14 health
    code, _, body = req("/health", auth=AUTH)
    check("C14 /health both lanes + RAM tiles",
          code == 200 and "laneA vLLM" in body and "laneB SGLang" in body
          and "records (RAM)" in body,
          f"code={code}")

    # Fix A/B on the merged page (C22/C23) + health-tile clock (C24)
    code, _, body = req("/", auth=AUTH)
    check("C22 UTC-offset record renders in display TZ (Paris), not recorded UTC",
          code == 200 and C["TZ_PARIS_HMS"] in body
          and C["TZ_RAW_UTC_HMS"] not in body,
          f"want {C['TZ_PARIS_HMS']} absent {C['TZ_RAW_UTC_HMS']}")
    check("C23 stopped chip on merged requests page", "⏹ stopped" in body, f"code={code}")
    check("C25 length chip with cap on merged page", "⛔ length (500)" in body,
          f"code={code}")
    check("C25b done chip for natural completions", "✓ done" in body, f"code={code}")
    check("C26 cache genuine zero renders 0.0% on merged page",
          "0.0%" in body, f"code={code}")
    code, _, body = req("/health", auth=AUTH)
    check("C32 health shows the cache-hit tile (graceful — without samples)",
          code == 200 and "cache hit" in body, f"code={code}")
    code, _, body = req("/healthz")
    j = json.loads(body)
    check("C32b healthz carries cache_hit_window per lane",
          code == 200 and all("cache_hit_window" in l
                              for l in j.get("lanes", [])),
          f"code={code}")
    code, _, body = req("/health", auth=AUTH)
    import re
    check("C24 health 'last record' tile = display-TZ clock (HH:MM:SS)",
          code == 200 and re.search(
              r'last record</div><div class="val">\d{2}:\d{2}:\d{2}', body),
          f"code={code}")

    # C15 throttle (XFF-spoofed, so the real test IP is untouched)
    last = None
    for i in range(16):
        last = req("/", auth="dash:wrong", headers={"X-Forwarded-For": "203.0.113.99"})
        if last[0] == 429:
            break
    check("C15 brute-force throttle -> 429", last is not None and last[0] == 429,
          f"last={last[0] if last else None}")

    # htmx.min.js served open
    code, hdrs, body = req("/htmx.min.js")
    check("C21 /htmx.min.js served open + cached",
          code == 200 and len(body) > 40000 and "max-age=86400" in hdrs.get("Cache-Control", ""),
          f"code={code} len={len(body)}")


def main():
    C = setup()
    unit_merge_checks()
    proc = start_server()
    try:
        if not wait_port(PORT):
            out = proc.stdout.read() if proc.stdout else ""
            check("server start", False, out[-800:])
            return 1
        try:
            http_checks(C)
        finally:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            try:
                proc.wait(timeout=5)
            except Exception:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    finally:
        shutil.rmtree(BASE, ignore_errors=True)
    npass = sum(1 for _, ok in results if ok)
    print(f"\n{npass}/{len(results)} checks passed")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
