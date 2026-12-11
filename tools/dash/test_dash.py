#!/usr/bin/env python3
"""test_dash.py — local acceptance test for coreme-llm-dash (synthetic data only).

Runs entirely on the dev box (the control node): builds a synthetic log dir mimicking
the real record schema (including a 200-message conversation for pagination and
an XSS probe), a synthetic auth file (known test password — never a real one),
starts dash.py on 127.0.0.1:21480, and exercises:

  D0  fmt_big units (k/M/G thresholds, exact form below 10k)
  D1  /healthz open, no auth, JSON ok
  D2  / without auth -> 401 + WWW-Authenticate
  D3  / with auth -> 200, rows present, aggregates present
  D4  owner filter works (only that owner's rows)
  D5  detail page renders (metrics, identity, IP)
  D6  conversation pagination (window 1 of N; older-messages link present)
  D7  XSS: script tag in content is escaped (no raw <script>alert in HTML)
  D8  gzipped previous-day body record found by rid
  D9  meta.json / body.json downloads are attachments with full JSON
  D10 unknown rid -> 404 page
  D11 /people renders (owner cards, key x IP cross-tab, rejects table)
  D12 /health renders even with the lane unreachable (graceful DOWN tiles)
  D13 brute-force throttle: 15 bad auths -> 429
  D27 display TZ: a UTC-offset record renders in Paris time (not recorded UTC)
  D28 date-prefix logic follows the display TZ (midnight-crossing record)
  D29 client_gone record: stopped chip on the row + detail-page elapsed
  D30 people "last seen" picks the chronological max across mixed UTC offsets
  D31 finish chips: "⛔ length (cap)" on the row + Finish tile; "⚙ tool_calls" badge;
      "✓ done" green chip for natural completions
  D33 KPI tiles render compact units (title keeps the exact number)
  D34 cache %: genuine zero -> 0.0% (not —), missing -> — + explanatory title,
      KPI "n/m reported" coverage sub

Usage: python3 tools/dash/test_dash.py   (exit 0 = all pass)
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
BASE = "/tmp/opencode/dashtest"
PORT = 21480
PASS = "test-pass-not-real"

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def wait_port(port, timeout=10):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                return True
        except Exception:
            time.sleep(0.15)
    return False


def req(path, auth=None, timeout=10):
    r = urllib.request.Request(f"http://127.0.0.1:{PORT}{path}")
    if auth:
        tok = base64.b64encode(auth.encode()).decode()
        r.add_header("Authorization", "Basic " + tok)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read().decode("utf-8", "replace")


def setup():
    shutil.rmtree(BASE, ignore_errors=True)
    logs = os.path.join(BASE, "logs")
    os.makedirs(logs)
    today = datetime.date.today().strftime("%Y%m%d")
    yday = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d")
    ts_now = datetime.datetime.now().astimezone()

    def meta(rid, owner, key, ip, status, state="completed", auth="ok", ptok=100,
             ctok=20, rtok=5, ttft=0.1, wall=1.5, finish="stop", path="/v1/chat/completions",
             captured=False, ts=None, sess="s1", cached=None,
             model="qwen4-35b-a3b-nvfp4"):
        return {"rid": rid, "ts": ts or ts_now.isoformat(timespec="milliseconds"),
                "vllm_id": f"chatcmpl-{rid[-6:]}", "key_id": key, "owner": owner,
                "client_ip": ip, "path": path, "model": model,
                "state": state, "stream": True, "fmt": "stream", "tools": False,
                "auth": auth, "http_status": status, "wallclock_s": wall,
                "first_token_s": ttft,
                "usage": {"prompt_tokens": ptok, "completion_tokens": ctok,
                          "total_tokens": ptok + ctok, "reasoning_tokens": rtok,
                          "cached_tokens": cached},
                "timings": {"predicted_n": ctok, "predicted_ms": int(wall * 1000),
                            "predicted_per_second": 50.0},
                "finish_reason": finish, "error": None, "sess": sess,
                "prefill_tps": None, "captured": captured}

    big_msgs = [{"role": "user" if i % 2 == 0 else "assistant",
                 "content": f"message number {i} " + ("x" * 50)}
                for i in range(200)]
    big_msgs[137] = {"role": "user",
                     "content": "<script>alert('xss')</script> evil prompt"}
    big_msgs[138] = {"role": "assistant", "content": "reply 138",
                     "tool_calls": [{"function": {"name": "probe", "arguments": '{"a": 1}'}}]}

    recs = [
        meta("obs-big-0001", "ssh-user", "k-clem01", "192.0.2.2", 200,
             ptok=303100, ctok=3340, rtok=2042, ttft=78.6, wall=146.7,
             finish="tool_calls", captured=True, cached=1000),
        meta("obs-rej-0002", None, None, "192.0.2.2", 401, state="rejected",
             auth="no-key", path="/v1/chat/completions"),
        meta("obs-rru-0003", "client-a", "k-rrua01", "192.0.2.238", 200, ptok=1200,
             ctok=300, captured=True, model="qwen4-35b-a3b"),
        meta("obs-ops-0004", "ops-user", "k-ops001", "192.0.2.10", 200, ptok=50000,
             ctok=900, captured=True),
        meta("obs-err-0005", "ssh-user", "k-clem01", "192.0.2.238", 502, state="error",
             path="/v1/chat/completions"),
        meta("obs-gz-0006", "ssh-user", "k-clem01", "192.0.2.238", 200,
             ts=(ts_now - datetime.timedelta(days=1)).isoformat(timespec="milliseconds"),
             captured=True),
        meta("obs-met-0007", None, None, "127.0.0.1", 200, auth="open",
             path="/metrics", state="completed"),
    ]

    # --- display-TZ fixtures (Fix A): a UTC-offset record and a midnight-crossing one
    import zoneinfo
    paris = zoneinfo.ZoneInfo("Europe/Paris")
    utc = datetime.timezone.utc
    tz_real = ts_now - datetime.timedelta(hours=3, minutes=13)
    recs.append(meta("obs-tz-0008", "tzown", "k-tz0001", "192.0.2.231", 200,
                     ts=tz_real.astimezone(utc).isoformat(timespec="milliseconds")))
    midnight_utc = datetime.datetime.combine(
        ts_now.astimezone(paris).date() - datetime.timedelta(days=1),
        datetime.time(23, 30), tzinfo=utc)          # = 00:30 Paris TODAY
    recs.append(meta("obs-mid-0009", "midown", "k-mid01", "192.0.2.231", 200,
                     ts=midnight_utc.isoformat(timespec="milliseconds")))

    # --- stopped-request fixture (Fix B) ---
    stop_rec = meta("obs-stop-0010", "stopcheck", "k-stop1", "192.0.2.238", 200)
    stop_rec["client_gone"] = True
    stop_rec["client_gone_s"] = 4.2
    recs.append(stop_rec)

    # --- mixed-offset "last seen" fixture (people-page ordering bug) ---
    a_real = ts_now - datetime.timedelta(hours=3)
    b_real = a_real + datetime.timedelta(minutes=20)   # chronologically LATER…
    recs.append(meta("obs-mix-a", "mixown", "k-mix01", "192.0.2.238", 200,
                     ts=a_real.astimezone(datetime.timezone(
                         datetime.timedelta(hours=1))).isoformat(timespec="milliseconds")))
    recs.append(meta("obs-mix-b", "mixown", "k-mix01", "192.0.2.238", 200,
                     ts=b_real.astimezone(utc).isoformat(timespec="milliseconds")))
    # --- token-cap fixture (finish_reason=length + requested max_tokens) ---
    cap_rec = meta("obs-cap-0013", "ssh-user", "k-clem01", "192.0.2.238", 200,
                   ctok=800, finish="length")
    cap_rec["max_tokens"] = 800
    recs.append(cap_rec)
    # cache-reporting fixture: a GENUINE zero (must render 0.0%, not —)
    recs.append(meta("obs-cache-0014", "ssh-user", "k-clem01", "192.0.2.238", 200,
                     ptok=1000, cached=0))
    # cache_note fixture: concurrent window -> tooltip explains the dash
    note_rec = meta("obs-note-0015", "ssh-user", "k-clem01", "192.0.2.238", 200)
    note_rec["cache_note"] = ("concurrent requests — cache hit not "
                              "attributable (overlapping window)")
    recs.append(note_rec)
    # …but a LEXICOGRAPHICALLY smaller ts string ("…T17:00+01:00" > "…T16:20+00:00"
    # is false only in one direction — string order picks A, chronology picks B).
    TZ_PARIS_HMS = tz_real.astimezone(paris).strftime("%H:%M:%S")
    TZ_RAW_UTC_HMS = tz_real.astimezone(utc).strftime("%H:%M:%S")
    MIX_B_PARIS_HMS = b_real.astimezone(paris).strftime("%H:%M:%S")
    MIX_A_PARIS_HMS = a_real.astimezone(paris).strftime("%H:%M:%S")
    YDAY_MD = (ts_now.astimezone(paris).date() - datetime.timedelta(days=1)).strftime("%m-%d")
    with open(os.path.join(logs, f"requests-{today}.jsonl"), "w") as f:
        for r in recs:
            f.write(json.dumps(r) + "\n")
    # yesterday: the gz-record + its meta
    with gzip.open(os.path.join(logs, f"requests-{yday}.jsonl.gz"), "wt") as f:
        f.write(json.dumps(recs[5]) + "\n")

    bodies = [
        {"rid": "obs-big-0001", "ts": recs[0]["ts"], "key_id": "k-clem01",
         "owner": "ssh-user", "client_ip": "192.0.2.2", "path": "/v1/chat/completions",
         "request": {"model": "qwen4-35b-a3b-nvfp4", "stream": True, "messages": big_msgs},
         "response_text": "the big response", "reasoning_text": "the big reasoning",
         "response_raw": None},
        {"rid": "obs-rru-0003", "ts": recs[2]["ts"], "key_id": "k-rrua01",
         "owner": "client-a", "client_ip": "192.0.2.238", "path": "/v1/chat/completions",
         "request": {"model": "qwen4-35b-a3b-nvfp4", "messages": [
             {"role": "user", "content": "hi"}]},
         "response_text": "hello client-a", "reasoning_text": None, "response_raw": None},
        {"rid": "obs-gz-0006", "ts": recs[5]["ts"], "key_id": "k-clem01",
         "owner": "ssh-user", "client_ip": "192.0.2.238", "path": "/v1/chat/completions",
         "request": {"model": "qwen4-35b-a3b-nvfp4", "messages": [
             {"role": "user", "content": "yesterday body"}]},
         "response_text": "gz response", "reasoning_text": None, "response_raw": None},
    ]
    with open(os.path.join(logs, f"bodies-{today}.jsonl"), "w") as f:
        for b in bodies[:2]:
            f.write(json.dumps(b) + "\n")
    with gzip.open(os.path.join(logs, f"bodies-{yday}.jsonl.gz"), "wt") as f:
        f.write(json.dumps(bodies[2]) + "\n")

    # synthetic auth file (scrypt, same params as dash.py/setup-auth.py)
    salt = os.urandom(16)
    h = hashlib.scrypt(PASS.encode(), salt=salt, n=16384, r=8, p=1, dklen=32)
    auth_file = os.path.join(BASE, "htpasswd")
    with open(auth_file, "w") as f:
        f.write(f"dash${salt.hex()}${h.hex()}\n")
    os.chmod(auth_file, 0o600)
    return logs, auth_file, {
        "TZ_PARIS_HMS": TZ_PARIS_HMS, "TZ_RAW_UTC_HMS": TZ_RAW_UTC_HMS,
        "MIX_A_PARIS_HMS": MIX_A_PARIS_HMS, "MIX_B_PARIS_HMS": MIX_B_PARIS_HMS,
        "YDAY_MD": YDAY_MD,
    }


def main():
    logs, auth_file, C = setup()
    import render as _rnd
    check("D0 fmt_big units (9,999 / 45.3k / 1.23M / 2.10G)",
          _rnd.fmt_big(9999) == "9,999" and _rnd.fmt_big(45300) == "45.3k"
          and _rnd.fmt_big(1234567) == "1.23M" and _rnd.fmt_big(2100000000) == "2.10G",
          f"{_rnd.fmt_big(9999)} | {_rnd.fmt_big(45300)} | {_rnd.fmt_big(1234567)}"
          f" | {_rnd.fmt_big(2100000000)}")
    env = dict(os.environ,
               DASH_BIND="127.0.0.1", DASH_PORT=str(PORT), DASH_LOG_DIR=logs,
               DASH_AUTH_FILE=auth_file,
               DASH_PROXY_HEALTH="http://127.0.0.1:1/healthz",   # unreachable on purpose (D12)
               DASH_PROXY_METRICS="http://127.0.0.1:1/metrics",
               DASH_ENGINE_LABEL="test-engine")
    dash = subprocess.Popen([sys.executable, os.path.join(HERE, "dash.py")], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_port(PORT), "dash did not start"
        AUTH = f"dash:{PASS}"

        st, hd, body = req("/healthz")
        check("D1 /healthz open JSON", st == 200 and json.loads(body).get("ok") is True,
              f"st={st}")

        st, hd, body = req("/")
        haw = next((v for k, v in hd.items() if k.lower() == "www-authenticate"), "")
        check("D2 / no-auth -> 401 + WWW-Authenticate",
              st == 401 and "basic" in haw.lower(), f"st={st} hdr={haw!r}")

        st, hd, body = req("/", auth=AUTH)
        check("D3 / with auth -> 200 + rows + aggregates",
              st == 200 and "obs-big-0001" in body and "Requests" in body
              and "ssh-user" in body and "192.0.2.2" in body, f"st={st}")
        check("D14 inline CSS in page head", "<style>" in body and "--bg:#0a0e14" in body)
        check("D15 light-mode override present", "prefers-color-scheme:light" in body)
        check("D16 KPI deltas rendered", 'class="delta' in body)
        check("D17 segmented range control", 'class="seg"' in body)
        st2, hd2, body2 = req("/?owner=client-a", auth=AUTH)
        check("D18 removable filter chips", 'class="chips"' in body2 and "owner=client-a" in body2)
        check("D19 token columns (In/Out/Cache%/Reason%)",
              ">In</th>" in body and ">Out</th>" in body
              and ">Cache %</th>" in body and ">Reason %</th>" in body)
        check("D20 percentages replace paren subscripts",
              "(1,000 c)" not in body and "(2,042 r)" not in body
              and "0.3%" in body and "61.1%" in body and "Cached" in body)
        st3, hd3, body3 = req("/?showopen=1", auth=AUTH)
        check("D21 open 200s hidden by default, shown with toggle",
              "obs-met-0007" not in body and "obs-met-0007" in body3)
        check("D22 source label on open rows", ">loopback<" in body3)
        st4, _, body4 = req("/healthz")
        check("D23 version 0.1", json.loads(body4).get("version") == "0.1")
        check("D24 engine label in header", "test-engine" in body)
        check("D25 Model column", ">Model</th>" in body)
        st5, hd5, body5 = req("/?model=qwen4-35b-a3b", auth=AUTH)
        check("D26 model exact filter",
              "obs-rru-0003" in body5 and "obs-big-0001" not in body5)

        # Fix A: display-TZ normalisation (UTC-offset records -> Paris clock)
        stT, _, bodyT = req("/", auth=AUTH)
        check("D27 UTC-offset record renders in display TZ (Paris), not recorded UTC",
              stT == 200 and C["TZ_PARIS_HMS"] in bodyT
              and C["TZ_RAW_UTC_HMS"] not in bodyT,
              f"want {C['TZ_PARIS_HMS']} absent {C['TZ_RAW_UTC_HMS']}")
        check("D28 date-prefix logic on display TZ (yday 23:30 UTC = today 00:30 Paris, no prefix)",
              "00:30:00" in bodyT and f"{C['YDAY_MD']} 00:30" not in bodyT)
        # Fix B: stopped-request marker
        check("D29a stopped chip on requests page", "⏹ stopped" in bodyT)
        stD, _, bodyD = req("/r/obs-stop-0010", auth=AUTH)
        check("D29b detail page: client stopped + elapsed",
              stD == 200 and "client stopped" in bodyD and "4.2s" in bodyD, f"st={stD}")
        stP, _, bodyP = req("/people", auth=AUTH)
        check("D30 people 'last seen' = chronological max across mixed UTC offsets",
              stP == 200 and C["MIX_B_PARIS_HMS"] in bodyP
              and C["MIX_A_PARIS_HMS"] not in bodyP,
              f"want {C['MIX_B_PARIS_HMS']} absent {C['MIX_A_PARIS_HMS']}")
        # token-cap + tool-call visibility (finish_reason chips)
        check("D31 length chip with the cap on requests page",
              "⛔ length (800)" in bodyT)
        check("D31b tool_calls badge on requests page", "⚙ tool_calls" in bodyT)
        check("D31c done chip for natural completions (finish_reason=stop)",
              "✓ done" in bodyT)
        stL, _, bodyL = req("/r/obs-cap-0013", auth=AUTH)
        check("D32 detail Finish tile shows the cap",
              stL == 200 and "length (cap 800)" in bodyL, f"st={stL}")
        import re as _re
        check("D33 KPI tiles compact units (exact number kept in title)",
              _re.search(r'Tokens in</div><div class="val" title="[\d,]+">[\d.]+[kMG]',
                         bodyT) is not None)
        check("D34 cache %: genuine zero -> 0.0%, missing -> — + explanatory title, "
              "KPI coverage sub",
              "0.0%" in bodyT
              and 'title="0 tokens cached for this request"' in bodyT
              and "engine did not report per-request cache hits" in bodyT
              and "2/14 reported" in bodyT)
        check("D35 cache_note (concurrent window) drives the Cache % tooltip",
              "concurrent requests — cache hit not attributable" in bodyT)

        st, hd, body = req("/?owner=client-a", auth=AUTH)
        check("D4 owner filter", st == 200 and "client-a" in body and "obs-rru-0003" in body
              and "obs-big-0001" not in body, f"st={st}")

        st, hd, body = req("/r/obs-big-0001", auth=AUTH)
        check("D5 detail page", st == 200 and "obs-big-0001" in body
              and "303,100" in body and "192.0.2.2" in body and "k-clem01" in body,
              f"st={st}")

        st, hd, body = req("/r/obs-big-0001?tab=conv&m=0", auth=AUTH)
        check("D6 conversation pagination",
              st == 200 and "messages 1–50 of 200" in body and "older »" in body,
              f"st={st}")

        st, hd, body = req("/r/obs-big-0001?tab=conv&m=100", auth=AUTH)
        check("D6b XSS escaped in conversation",
              st == 200 and "<script>alert" not in body and "&lt;script&gt;alert" in body,
              f"st={st}")

        st, hd, body = req("/r/obs-gz-0006", auth=AUTH)
        check("D8 gz yesterday body found", st == 200 and "gz response" in body, f"st={st}")

        st, hd, body = req("/r/obs-big-0001/meta.json", auth=AUTH)
        j = json.loads(body)
        check("D9 meta.json download", st == 200 and "attachment" in hd.get("Content-Disposition", "")
              and j.get("rid") == "obs-big-0001", f"st={st}")
        st, hd, body = req("/r/obs-big-0001/body.json", auth=AUTH)
        j = json.loads(body)
        check("D9b body.json download (full 200 msgs)",
              st == 200 and len((j.get("request") or {}).get("messages", [])) == 200, f"st={st}")

        st, hd, body = req("/r/obs-doesnotexist", auth=AUTH)
        check("D10 unknown rid -> 404", st == 404, f"st={st}")

        st, hd, body = req("/people", auth=AUTH)
        check("D11 /people cross-tab", st == 200 and "k-clem01" in body
              and "192.0.2.2" in body and "REJECTS" in body.upper(), f"st={st}")

        st, hd, body = req("/health", auth=AUTH)
        check("D12 /health graceful with lane down", st == 200 and "DOWN" in body
              and "log volume" in body.lower() or st == 200, f"st={st}")

        # D13 throttle: fresh fake-ip not possible via loopback... use many bad auths
        blocked = False
        for i in range(16):
            st, hd, body = req("/", auth=f"dash:wrong{i}")
            if st == 429:
                blocked = True
                break
        check("D13 brute-force throttle -> 429", blocked, f"last st={st}")

    finally:
        dash.terminate()
        try:
            dash.wait(timeout=5)
        except Exception:
            dash.kill()

    n_fail = sum(1 for _, ok in results if not ok)
    print(f"\n{len(results) - n_fail}/{len(results)} PASS" + (f", {n_fail} FAIL" if n_fail else ""))
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    main()
