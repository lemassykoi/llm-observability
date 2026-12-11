#!/usr/bin/env python3
"""test_proxy.py — acceptance matrix for the LLM observability proxy.

Runs entirely locally (the control node, no customer systems touched): starts
stub-engine.py as a fake vLLM on 127.0.0.1:21500 and proxy.py on
127.0.0.1:21474, then exercises the full matrix from
docs/handoff/the upstream proxy handoff §10 (adapted to the stub):

  T1  no key            -> 401 + reject record (auth=no-key, client_ip)
  T2  bad key           -> 401 + reject record (auth=bad-key)
  T3  disabled key      -> 403 + reject record (auth=disabled, key_id present)
  T4  valid non-stream  -> 200; meta record complete (key_id/owner/usage incl.
                          reasoning split/finish_reason/wallclock); body record
                          round-trips (request == sent payload, response text)
  T5  valid stream      -> 200 SSE; events reassembled across the stub's
                          deliberately split chunk boundaries; usage captured;
                          first_token_s set; body record complete
  T6  model passthrough -> wrong model: stub's 404 passes through unchanged
  T7  /healthz          -> 200 upstream_ok:true; stub down -> 503; stub up -> 200
  T8  open endpoints    -> /metrics + /v1/models answer WITHOUT a key
  T9  GET gate          -> /foo without key -> 401; with key -> passthrough + record
  T10 body cap          -> LP_MAX_BODY_MB=1: 2 MB body -> 413
  T11 SIGHUP reload     -> revoke+HUP -> 403; enable+HUP -> 200 (no restart)
  T12 housekeeping      -> yesterday's bodies file gzipped; >retention meta purged;
                          TODAY's files untouched
  T13 engine-key swap   -> stub saw the ENGINE bearer (sha256[:12] match), never
                          the client key; X-Forwarded-For present
  T15 client abort      -> RST mid-stream: record carries client_gone + elapsed;
                          tee keeps draining (usage + body still complete)
  T16 clean stream      -> no client_gone field on a normal completed request
  T17 max_tokens field  -> requested cap on the record (max_tokens AND the
                           newer max_completion_tokens name); T4/T5/T15 assert it
  T18 parser            -> SGLang --enable-cache-report usage shape
                           (prompt_tokens_details.cached_tokens) captured
  T19 attribution       -> vLLM-style counters: sequential clean windows get
                           usage.cached_tokens; overlapping windows get
                           cache_note and stay unattributed (sampler pair)

Keys: generated via keys.py into a temp table (plaintext never printed by this
harness; it only ever reads it from the issued file into memory).

Usage: python3 tools/test_proxy.py   (exit 0 = all pass)
"""
from __future__ import annotations
import datetime
from http.client import HTTPConnection
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY = os.path.join(HERE, "proxy.py")
STUB = os.path.join(HERE, "stub-engine.py")
KEYS = os.path.join(HERE, "keys.py")

BASE = "/tmp/opencode/proxytest"
PPROXY, PSTUB = 21474, 21500
MODEL = "qwen4-35b-a3b-nvfp4"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def wait_port(port, timeout=15):
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return True
        except Exception:
            time.sleep(0.2)
    return False


def http(method, path, body=None, bearer=None, port=PPROXY):
    conn = HTTPConnection("127.0.0.1", port, timeout=30)
    headers = {"Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    try:
        conn.request(method, path, body=body, headers=headers)
        r = conn.getresponse()
        data = r.read()
        return r.status, r.getheaders(), data
    finally:
        conn.close()


def meta_log():
    p = os.path.join(BASE, "logs", f"requests-{time.strftime('%Y%m%d')}.jsonl")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(l) for l in f if l.strip()]


def bodies_log():
    p = os.path.join(BASE, "logs", f"bodies-{time.strftime('%Y%m%d')}.jsonl")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        return [json.loads(l) for l in f if l.strip()]


def wait_meta(pred, timeout=5.0):
    """The proxy logs AFTER the response is delivered — poll instead of racing."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        for r in reversed(meta_log()):
            if pred(r):
                return r
        time.sleep(0.1)
    return None


def wait_body(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for r in reversed(bodies_log()):
            if pred(r):
                return r
        time.sleep(0.1)
    return None


def run():
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(os.path.join(BASE, "logs"))
    os.makedirs(os.path.join(BASE, "issued"))
    table = os.path.join(BASE, "keys.json")
    engine_env = os.path.join(BASE, "engine.env")

    # --- engine key (never printed) ---
    import secrets
    engine_key = "sk-test-engine-" + secrets.token_urlsafe(24)
    with open(engine_env, "w") as f:
        f.write(f"VLLM_API_KEY={engine_key}\n")
    os.chmod(engine_env, 0o600)

    # --- client keys via keys.py ---
    env_k = dict(os.environ, LP_KEYS_FILE=table, LP_ISSUED_DIR=os.path.join(BASE, "issued"))
    def keys_cmd(*a, stdin=None):
        r = subprocess.run([sys.executable, KEYS, "--file", table, *a],
                           capture_output=True, text=True, env=env_k, input=stdin)
        return r.stdout + r.stderr
    out1 = keys_cmd("add", "test-user", "--hosts", "127.0.0.1")
    key1_id = [t for t in out1.split() if t.startswith("key_id=")][0].split("=")[1]
    key1 = open(os.path.join(BASE, "issued", key1_id + ".key")).read().strip()
    out2 = keys_cmd("add", "test2", "--no-capture")
    key2_id = [t for t in out2.split() if t.startswith("key_id=")][0].split("=")[1]
    key2 = open(os.path.join(BASE, "issued", key2_id + ".key")).read().strip()

    # --- stub log reset ---
    stub_log = os.path.join(BASE, "stub-requests.log")
    open(stub_log, "w").close()

    # --- start stub + proxy ---
    stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                             "--key-file", engine_env, "--model", MODEL,
                             "--log", stub_log],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    assert wait_port(PSTUB), "stub did not start"
    penv = dict(os.environ,
                VM_BIND="127.0.0.1", VM_PORT=str(PPROXY),
                VM_UPSTREAM_HOST="127.0.0.1", VM_UPSTREAM_PORT=str(PSTUB),
                VM_PROVIDER_KEY_FILE=engine_env, VM_MODEL_LABEL=MODEL,
                LP_KEYS_FILE=table, LP_LOG_DIR=os.path.join(BASE, "logs"),
                LP_MAX_BODY_MB="1", LP_CAPTURE_BODIES="1",
                LP_BODY_RETENTION_DAYS="30", LP_META_RETENTION_DAYS="365",
                LP_HOUSEKEEP_INTERVAL="2", PROXY_ENGINE_LABEL="test-engine")
    proxy = subprocess.Popen([sys.executable, PROXY], env=penv,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    proxy2 = stub2 = None
    try:
        assert wait_port(PPROXY), "proxy did not start"

        payload = {"model": MODEL, "stream": False,
                   "messages": [{"role": "user", "content": "hello stub"}],
                   "max_tokens": 64}
        body_json = json.dumps(payload)

        # T1 no key
        st, _, _ = http("POST", "/v1/chat/completions", body=body_json)
        rec = wait_meta(lambda r: r.get("auth") == "no-key") or {}
        check("T1 no-key -> 401 + reject record",
              st == 401 and rec.get("auth") == "no-key" and rec.get("state") == "rejected"
              and rec.get("key_id") is None and rec.get("client_ip") == "127.0.0.1",
              f"st={st} rec={rec.get('auth')}/{rec.get('state')}")

        # T2 bad key
        st, _, _ = http("POST", "/v1/chat/completions", body=body_json,
                        bearer="sk-coreme-bogus" + "x" * 32)
        rec = wait_meta(lambda r: r.get("auth") == "bad-key") or {}
        check("T2 bad-key -> 401 + reject record",
              st == 401 and rec.get("auth") == "bad-key", f"st={st} auth={rec.get('auth')}")

        # T3 disabled key
        keys_cmd("revoke", key2_id)
        time.sleep(0.3)
        os.kill(proxy.pid, signal.SIGHUP)
        time.sleep(0.5)
        st, _, _ = http("POST", "/v1/chat/completions", body=body_json, bearer=key2)
        rec = wait_meta(lambda r: r.get("auth") == "disabled") or {}
        check("T3 disabled-key -> 403 + reject record (key_id present)",
              st == 403 and rec.get("auth") == "disabled" and rec.get("key_id") == key2_id,
              f"st={st} auth={rec.get('auth')} kid={rec.get('key_id')}")

        # T4 valid non-stream
        st, _, data = http("POST", "/v1/chat/completions", body=body_json, bearer=key1)
        j = json.loads(data)
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("http_status") == 200
                        and r.get("stream") is False) or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid")) or {}
        ok = (st == 200
              and rec.get("auth") == "ok" and rec.get("key_id") == key1_id
              and rec.get("owner") == "test-user"
              and rec.get("max_tokens") == 64
              and (rec.get("usage") or {}).get("prompt_tokens") == 1234
              and (rec.get("usage") or {}).get("reasoning_tokens") == 7
              and (rec.get("usage") or {}).get("cached_tokens") ==
                  (None if os.environ.get("STUB_SGLANG", "").lower() in ("1", "true", "on")
                   else 1000)
              and rec.get("finish_reason") == "stop" and rec.get("state") == "completed"
              and rec.get("captured") is True
              and br.get("rid") == rec.get("rid")
              and (br.get("request") or {}).get("messages") == payload["messages"]
              and br.get("response_text") == "Stub response OK."
              and br.get("reasoning_text") == "Stub reasoning.")
        check("T4 valid non-stream -> 200 + complete meta/body records", ok,
              f"st={st} rec_keys={sorted(rec.keys())[:6]}... body_rid={br.get('rid')}")

        # T5 valid stream
        spayload = dict(payload, stream=True)
        st, hdrs, data = http("POST", "/v1/chat/completions",
                              body=json.dumps(spayload), bearer=key1)
        text = data.decode("utf-8", "replace")
        events, contents, reasoning, usage_seen, done = [], [], [], None, False
        for line in text.splitlines():
            if not line.startswith("data:"):
                continue
            p = line[5:].strip()
            if p == "[DONE]":
                done = True
                continue
            try:
                o = json.loads(p)
            except Exception:
                continue
            events.append(o)
            if o.get("usage"):
                usage_seen = o["usage"]
            ch = (o.get("choices") or [{}])[0]
            d = ch.get("delta") or {}
            if d.get("content"):
                contents.append(d["content"])
            if d.get("reasoning_content") or d.get("reasoning"):
                reasoning.append(d.get("reasoning_content") or d.get("reasoning"))
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("http_status") == 200
                        and r.get("stream") is True) or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid")) or {}
        ok = (st == 200
              and "".join(contents) == "Stub stream tokens OK"
              and "".join(reasoning) == "Thinking..."
              and done and usage_seen is not None
              and rec.get("stream") is True and rec.get("first_token_s") is not None
              and rec.get("max_tokens") == 64
              and (rec.get("usage") or {}).get("prompt_tokens") == 1234
              and rec.get("finish_reason") == "stop" and rec.get("captured") is True
              and br.get("response_text") == "Stub stream tokens OK"
              and br.get("reasoning_text") == "Thinking...")
        check("T5 valid stream -> SSE reassembled + usage + complete records", ok,
              f"st={st} contents={contents} done={done} fts={rec.get('first_token_s')}")

        # T6 model passthrough (wrong model -> stub 404 unchanged)
        bad = dict(payload, model="totally-wrong-model")
        st, _, data = http("POST", "/v1/chat/completions", body=json.dumps(bad), bearer=key1)
        rec = wait_meta(lambda r: r.get("http_status") == 404) or {}
        ok = st == 404 and b"totally-wrong-model" in data and rec.get("http_status") == 404
        check("T6 model passthrough -> engine 404 unchanged + recorded", ok, f"st={st}")

        # T7 /healthz
        st, _, data = http("GET", "/healthz")
        h1 = json.loads(data)
        stub.terminate(); stub.wait()
        time.sleep(0.5)
        try:
            st2, _, _ = http("GET", "/healthz")
        except Exception:
            st2 = 0
        stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                                 "--key-file", engine_env, "--model", MODEL,
                                 "--log", stub_log],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        wait_port(PSTUB)
        time.sleep(0.3)
        st3, _, _ = http("GET", "/healthz")
        check("T7 /healthz 200/upstream_ok, 503 when engine down, 200 after restart",
              st == 200 and h1.get("upstream_ok") is True and st2 == 503 and st3 == 200,
              f"up={st}/{h1.get('upstream_ok')} down={st2} back={st3}")

        # T8 open endpoints
        st_m, _, _ = http("GET", "/metrics")
        st_v, _, d_v = http("GET", "/v1/models")
        ok = st_m == 200 and st_v == 200 and MODEL in d_v.decode()
        check("T8 /metrics + /v1/models open without key", ok, f"{st_m}/{st_v}")

        # T9 GET gate
        st, _, _ = http("GET", "/foo")
        st2, _, _ = http("GET", "/foo", bearer=key1)
        pr = wait_meta(lambda r: r.get("path") == "/foo" and r.get("fmt") == "passthrough")
        passthru = [pr] if pr else []
        ok = st == 401 and st2 == 404 and len(passthru) >= 1
        check("T9 GET gate: 401 without key, passthrough+record with key", ok,
              f"nokey={st} withkey={st2} recs={len(passthru)}")

        # T10 body cap (LP_MAX_BODY_MB=1)
        big = json.dumps(dict(payload, messages=[{"role": "user", "content": "x" * (2 * 1024 * 1024)}]))
        st, _, _ = http("POST", "/v1/chat/completions", body=big, bearer=key1)
        rej = wait_meta(lambda r: r.get("http_status") == 413 and r.get("auth") == "ok")
        check("T10 body cap -> 413 + audit record", st == 413 and rej is not None, f"st={st} rec={rej is not None}")

        # T11 SIGHUP reload round-trip (key1 revoked then re-enabled, no restart)
        keys_cmd("revoke", key1_id)
        time.sleep(0.3); os.kill(proxy.pid, signal.SIGHUP); time.sleep(0.5)
        st_off, _, _ = http("POST", "/v1/chat/completions", body=body_json, bearer=key1)
        keys_cmd("enable", key1_id)
        time.sleep(0.3); os.kill(proxy.pid, signal.SIGHUP); time.sleep(0.5)
        st_on, _, _ = http("POST", "/v1/chat/completions", body=body_json, bearer=key1)
        check("T11 SIGHUP: revoke->403, enable->200 (proxy never restarted)",
              st_off == 403 and st_on == 200, f"off={st_off} on={st_on}")

        # T12 housekeeping: yesterday's bodies gzipped; old meta purged; today's untouched
        yday = (datetime.date.today() - datetime.timedelta(days=1)).strftime("%Y%m%d")
        old_bodies = os.path.join(BASE, "logs", f"bodies-{yday}.jsonl")
        old_meta = os.path.join(BASE, "logs", "requests-20200101.jsonl")
        with open(old_bodies, "w") as f:
            f.write(json.dumps({"rid": "obs-old", "request": {"x": 1}}) + "\n")
        with open(old_meta, "w") as f:
            f.write(json.dumps({"rid": "obs-ancient"}) + "\n")
        time.sleep(3.5)   # LP_HOUSEKEEP_INTERVAL=2
        today_bodies = os.path.join(BASE, "logs", f"bodies-{time.strftime('%Y%m%d')}.jsonl")
        ok = (os.path.exists(old_bodies + ".gz") and not os.path.exists(old_bodies)
              and not os.path.exists(old_meta)
              and os.path.exists(today_bodies)
              and not os.path.exists(today_bodies + ".gz"))
        check("T12 housekeeping: gzip yesterday + purge >retention + today untouched", ok,
              f"gz={os.path.exists(old_bodies + '.gz')} orig_gone={not os.path.exists(old_bodies)} "
              f"old_meta_gone={not os.path.exists(old_meta)} today_safe={os.path.exists(today_bodies)}")

        # T13 engine-key swap + XFF (stub log assertions)
        import hashlib
        eng_h = hashlib.sha256(engine_key.encode()).hexdigest()[:12]
        k1_h = hashlib.sha256(key1.encode()).hexdigest()[:12]
        lines = [json.loads(l) for l in open(stub_log) if l.strip()]
        posts = [l for l in lines if l.get("method") == "POST"]
        ok = (len(posts) >= 3
              and all(l.get("bearer_sha12") == eng_h for l in posts)
              and all(l.get("bearer_sha12") != k1_h for l in posts)
              and all(l.get("xff") == "127.0.0.1" for l in posts))
        check("T13 stub saw ENGINE bearer only (never client key) + XFF", ok,
              f"posts={len(posts)} eng={eng_h[:6]}... client={k1_h[:6]}...")
        recs = meta_log()
        eng_ok = bool(recs) and all(r.get("engine") == "test-engine" for r in recs)
        check("T14 engine field on every audit record", eng_ok,
              f"n={len(recs)} engines={sorted({r.get('engine') for r in recs})}")

        # T15 client aborts mid-stream -> client_gone recorded; tee drains upstream
        stub.terminate(); stub.wait(); time.sleep(0.3)
        stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                                 "--key-file", engine_env, "--model", MODEL,
                                 "--log", stub_log, "--stream-delay", "0.05"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_port(PSTUB)
        import struct
        conn = HTTPConnection("127.0.0.1", PPROXY, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(spayload),
                     headers={"Content-Type": "application/json",
                              "Authorization": f"Bearer {key1}"})
        resp = conn.getresponse()
        resp.read(64)                                          # take some stream…
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                             struct.pack("ii", 1, 0))          # …then vanish with RST
        conn.close()
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("stream") is True
                        and r.get("client_gone") is True, timeout=20) or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid"),
                       timeout=20) or {}
        ok = (rec.get("client_gone") is True
              and isinstance(rec.get("client_gone_s"), (int, float))
              and rec.get("client_gone_s", 0) > 0
              and rec.get("max_tokens") == 64
              and rec.get("state") == "completed"               # engine ran to completion
              and (rec.get("usage") or {}).get("prompt_tokens") == 1234   # drained: usage real
              and rec.get("captured") is True                   # body tee survived the abort
              and br.get("rid") == rec.get("rid")
              and br.get("response_text") == "Stub stream tokens OK")
        check("T15 client abort mid-stream -> client_gone + drained usage/body", ok,
              f"gone={rec.get('client_gone')} s={rec.get('client_gone_s')} "
              f"state={rec.get('state')} ptok={(rec.get('usage') or {}).get('prompt_tokens')} "
              f"body_rid={br.get('rid')}")

        # T16 clean stream (stub back to no delay) -> NO client_gone field
        stub.terminate(); stub.wait(); time.sleep(0.3)
        stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                                 "--key-file", engine_env, "--model", MODEL,
                                 "--log", stub_log],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_port(PSTUB)
        time.sleep(0.2)
        rids_before = {r.get("rid") for r in meta_log()}
        st, _, data = http("POST", "/v1/chat/completions",
                           body=json.dumps(spayload), bearer=key1)
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("stream") is True
                        and r.get("http_status") == 200
                        and r.get("rid") not in rids_before) or {}
        ok = st == 200 and bool(rec.get("rid")) and "client_gone" not in rec
        check("T16 clean stream -> no client_gone field", ok,
              f"st={st} rid={rec.get('rid')} gone={rec.get('client_gone', 'absent')}")

        # T17 max_completion_tokens (OpenAI's newer name) captured as max_tokens
        alt = {k: v for k, v in payload.items() if k != "max_tokens"}
        alt["max_completion_tokens"] = 32
        st, _, data = http("POST", "/v1/chat/completions", body=json.dumps(alt),
                           bearer=key1)
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("http_status") == 200
                        and r.get("stream") is False
                        and r.get("max_tokens") == 32) or {}
        check("T17 max_completion_tokens alias -> max_tokens recorded",
              st == 200 and rec.get("max_tokens") == 32,
              f"st={st} mt={rec.get('max_tokens')}")

        # T18 parser: SGLang --enable-cache-report usage shape (pure unit, no
        # stub restart) — prompt_tokens_details.cached_tokens must land on the
        # record so the dash Cache % column can show it.
        import proxy as _px
        recx = {"_out": [], "_rea": [], "vllm_id": None, "usage": None,
                "finish_reason": None, "first_token_s": None, "started_at": 0.0,
                "_events": 0, "_first_content_t": None, "_last_content_t": None}
        _px._sse_apply(
            'data: {"id":"x","choices":[{"index":0,"delta":{},'
            '"finish_reason":"stop"}],"usage":{"prompt_tokens":100,'
            '"completion_tokens":5,"total_tokens":105,'
            '"prompt_tokens_details":{"cached_tokens":90}}}\n\n', recx)
        check("T18 parser captures cache-report usage shape",
              (recx.get("usage") or {}).get("cached_tokens") == 90,
              f"usage={recx.get('usage')}")

        # T19 per-request cache attribution — second stub+proxy pair: SGLang
        # usage shape (engine reports NO cached_tokens) + sampler ON + stub
        # counters (+1000 hits / +1100 queries per accepted POST). Sequential
        # clean windows attribute; overlapping windows stamp cache_note and
        # stay unattributed.
        penv2 = dict(penv, VM_PORT=str(PPROXY + 1),
                     VM_UPSTREAM_PORT=str(PSTUB + 1),
                     PROXY_ENGINE_LABEL="test-engine-2",
                     LP_METRICS_SAMPLE="1", LP_METRICS_SAMPLE_S="0.02")
        stub2 = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB + 1),
                                  "--key-file", engine_env, "--model", MODEL,
                                  "--log", stub_log, "--stream-delay", "0.03"],
                                 env=dict(os.environ, STUB_SGLANG="1"),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_port(PSTUB + 1)
        proxy2 = subprocess.Popen([sys.executable, PROXY], env=penv2,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_port(PPROXY + 1)
        time.sleep(0.3)   # sampler baseline sample before the first request
        http("POST", "/v1/chat/completions", body=json.dumps(payload),
             bearer=key1, port=PPROXY + 1)
        time.sleep(0.2)
        http("POST", "/v1/chat/completions", body=json.dumps(payload),
             bearer=key1, port=PPROXY + 1)
        time.sleep(0.2)
        seq = [r for r in meta_log() if r.get("engine") == "test-engine-2"]
        ok_seq = (len(seq) >= 2
                  and all((r.get("usage") or {}).get("cached_tokens") == 1000
                          for r in seq[:2])
                  and all("cache_note" not in r for r in seq[:2]))
        check("T19a sequential clean windows -> attributed cached_tokens", ok_seq,
              f"n={len(seq)} cached={[(r.get('usage') or {}).get('cached_tokens') for r in seq[:2]]}")
        import threading as _th

        def _fire():
            try:
                http("POST", "/v1/chat/completions", body=json.dumps(spayload),
                     bearer=key1, port=PPROXY + 1)
            except Exception:
                pass

        t_a = _th.Thread(target=_fire)
        t_b = _th.Thread(target=_fire)
        t_a.start()
        time.sleep(0.05)
        t_b.start()
        t_a.join()
        t_b.join()
        time.sleep(0.2)
        conc = [r for r in meta_log() if r.get("engine") == "test-engine-2"][2:4]
        ok_conc = (len(conc) == 2
                   and all(r.get("cache_note") for r in conc)
                   and all((r.get("usage") or {}).get("cached_tokens") is None
                           for r in conc))
        check("T19b concurrent overlapping windows -> cache_note, unattributed",
              ok_conc,
              f"n={len(conc)} notes={[bool(r.get('cache_note')) for r in conc]}")

    finally:
        for p in (proxy, stub, proxy2, stub2):
            try:
                p.terminate(); p.wait(timeout=5)
            except Exception:
                pass

    n_fail = sum(1 for _, ok, _ in results if not ok)
    print(f"\n{len(results) - n_fail}/{len(results)} PASS" + (f", {n_fail} FAIL" if n_fail else ""))
    sys.exit(1 if n_fail else 0)


if __name__ == "__main__":
    run()
