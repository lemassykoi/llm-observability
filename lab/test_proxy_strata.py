#!/usr/bin/env python3
"""test_proxy_strata.py — Strata-shape acceptance matrix for the lab lanes.

Lab-local addition (PROVENANCE.md sync contract): runs the VENDORED proxy.py +
keys.py against lab/stub-engine-strata.py (the Strata shape derived from the
2026-12-06 live probe, probe/strata-raw.txt). The vendored test_proxy.py stays
untouched and covers the vLLM-shape matrix (20/20); this suite covers what
Strata does DIFFERENTLY:

  S1 non-stream      -> 200; usage with NATIVE prompt_tokens_details.cached_tokens
                        (23) + completion_tokens_details.reasoning_tokens (7);
                        engine field; body round-trip; timings tolerated
  S2 stream          -> keep-alive comments skipped; role chunk with empty
                        content does NOT set TTFT; split-boundary reassembly;
                        usage tail (choices:[]) parsed; body records complete
  S3 model lenient   -> bogus id -> 200 (Strata is name-lenient, vLLM is not);
                        rec.model = the REQUESTED id (passthrough); the engine's
                        canonical-id echo is captured verbatim in the body record
  S4 engine-key swap -> stub saw the ENGINE bearer only, never the client key; XFF
  S5 error mid-stream-> #5633 shape (error object + [DONE], no fabricated
                        finish): recorded gracefully, proxy keeps serving
  S6 cached zero     -> Strata reports cached_tokens: 0 honestly — parsed as 0,
                        never collapsed to null (the dash's 0-vs-missing rule)
  S7 attached usage  -> client passes stream_options.include_usage=false: usage
                        rides the finish chunk; the proxy still records it
  S8 client abort    -> RST mid-stream: client_gone + elapsed; tee keeps draining
                        (usage + body complete) — proxy-side drain semantics are
                        engine-agnostic (Strata's engine-side stop-on-direct-
                        disconnect only applies to direct loopback debug clients)

Runs entirely locally (the dev box lab box). Keys via keys.py into a temp table;
plaintext never printed. Usage: python3 lab/test_proxy_strata.py  (exit 0 = pass)
"""
from __future__ import annotations
import hashlib
from http.client import HTTPConnection
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
# LAB (R1, 2026-12-06): the lanes now run the LAB-derived proxy (open-
# passthrough audit segregation, env LP_AUDIT_OPEN_PASSTHROUGH). Test the
# DEPLOYED artifact: PROXY = tools/proxy.py, not the vendored tools/ copy
# (which stays pristine and is exercised by lab/test_proxy_lab.py part A).
PROXY = os.path.join(ROOT, "tools", "proxy.py")
KEYS = os.path.join(ROOT, "tools", "keys.py")
STUB = os.path.join(HERE, "stub-engine-strata.py")

BASE = "/tmp/opencode/proxytest-strata"
PPROXY, PSTUB = 21475, 21501
MODEL = "qwen4-35b-a3b-ud-q4_k_xl"
ENGINE_LABEL = "laneB Strata"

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


def _no_polkit_env(extra=None):
    """keys.py best-effort `systemctl reload coreme-llm-proxy.service` after
    EVERY mutation: on a dev box without that unit, systemd routes the
    request to polkit and the DESKTOP gets an auth popup during test runs
    (observed 2026-12-07). The suites manage the proxy lifecycle themselves
    (Popen + SIGHUP), so the production reload is meaningless here: shim
    systemctl for the suite's subprocesses."""
    d = tempfile.mkdtemp(prefix="systemctl-shim-")
    p = os.path.join(d, "systemctl")
    with open(p, "w") as f:
        f.write("#!/bin/sh\nexit 0\n")
    os.chmod(p, 0o755)
    env = dict(os.environ, PATH=d + os.pathsep + os.environ.get("PATH", ""))
    if extra:
        env.update(extra)
    return env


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
    engine_key = "sk-test-strata-engine-" + secrets.token_urlsafe(24)
    with open(engine_env, "w") as f:
        f.write(f"VLLM_API_KEY={engine_key}\n")
    os.chmod(engine_env, 0o600)

    # --- client keys via keys.py ---
    env_k = _no_polkit_env({"LP_KEYS_FILE": table,
                            "LP_ISSUED_DIR": os.path.join(BASE, "issued")})

    def keys_cmd(*a):
        r = subprocess.run([sys.executable, KEYS, "--file", table, *a],
                           capture_output=True, text=True, env=env_k)
        return r.stdout + r.stderr

    out1 = keys_cmd("add", "owner-a-test", "--hosts", "127.0.0.1")
    key1_id = [t for t in out1.split() if t.startswith("key_id=")][0].split("=")[1]
    key1 = open(os.path.join(BASE, "issued", key1_id + ".key")).read().strip()

    stub_log = os.path.join(BASE, "stub-requests.log")
    open(stub_log, "w").close()

    stub_env = dict(os.environ, STUB_STRATA="1")
    stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                             "--key-file", engine_env, "--model", MODEL,
                             "--log", stub_log],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            env=stub_env)
    assert wait_port(PSTUB), "stub did not start"
    penv = dict(os.environ,
                VM_BIND="127.0.0.1", VM_PORT=str(PPROXY),
                VM_UPSTREAM_HOST="127.0.0.1", VM_UPSTREAM_PORT=str(PSTUB),
                VM_PROVIDER_KEY_FILE=engine_env, VM_MODEL_LABEL=MODEL,
                LP_KEYS_FILE=table, LP_LOG_DIR=os.path.join(BASE, "logs"),
                LP_MAX_BODY_MB="1", LP_CAPTURE_BODIES="1",
                LP_BODY_RETENTION_DAYS="30", LP_META_RETENTION_DAYS="365",
                PROXY_ENGINE_LABEL=ENGINE_LABEL)
    proxy = subprocess.Popen([sys.executable, PROXY], env=penv,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert wait_port(PPROXY), "proxy did not start"

        payload = {"model": MODEL, "stream": False,
                   "messages": [{"role": "user", "content": "hello strata"}],
                   "max_tokens": 64}

        # --- S1 non-stream: native cached_tokens + reasoning split ---
        st, _, data = http("POST", "/v1/chat/completions",
                           body=json.dumps(payload), bearer=key1)
        rec = wait_meta(lambda r: r.get("stream") is False and r.get("model") == MODEL
                        and r.get("http_status") == 200) or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid")) or {}
        u = rec.get("usage") or {}
        ok = (st == 200
              and u.get("prompt_tokens") == 1234 and u.get("completion_tokens") == 56
              and u.get("total_tokens") == 1290
              and u.get("cached_tokens") == 23          # NATIVE — Strata reports it
              and u.get("reasoning_tokens") == 7         # reasoning split
              and rec.get("finish_reason") == "stop"
              and rec.get("max_tokens") == 64
              and rec.get("engine") == ENGINE_LABEL      # P1 engine field
              and rec.get("captured") is True
              and br.get("response_text") == "Stub response OK."
              and br.get("reasoning_text") == "Stub reasoning."
              and (br.get("request") or {}).get("model") == MODEL)
        check("S1 non-stream -> 200 + native cached_tokens(23) + reasoning split + engine field", ok,
              f"st={st} u={u} eng={rec.get('engine')}")

        # --- S2 stream: keep-alive skipped, empty role chunk, usage tail ---
        spayload = dict(payload, stream=True)
        st, _, data = http("POST", "/v1/chat/completions",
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
        rec = wait_meta(lambda r: r.get("stream") is True and r.get("max_tokens") == 64
                        and r.get("finish_reason") == "stop") or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid")) or {}
        ok = ("keep-alive" in text                          # comments rode the wire…
              and "".join(contents) == "Stub stream tokens OK"   # …and never touched content
              and "".join(reasoning) == "Thinking..."
              and done and usage_seen is not None
              and usage_seen.get("prompt_tokens_details", {}).get("cached_tokens") == 23
              and rec.get("first_token_s") is not None      # empty role chunk didn't set it
              and (rec.get("usage") or {}).get("cached_tokens") == 23
              and (rec.get("usage") or {}).get("reasoning_tokens") == 7
              and rec.get("finish_reason") == "stop" and rec.get("captured") is True
              and br.get("response_text") == "Stub stream tokens OK"
              and br.get("reasoning_text") == "Thinking...")
        check("S2 stream -> keep-alive skipped + empty role chunk + usage tail + complete records", ok,
              f"st={st} contents={contents} fts={rec.get('first_token_s')}")

        # --- S3 NAME-LENIENT: bogus id -> 200, rec keeps the requested id,
        #     body record carries the engine's canonical echo ---
        bad = dict(payload, model="bogus-model-id-xyz")
        st, _, _ = http("POST", "/v1/chat/completions", body=json.dumps(bad), bearer=key1)
        rec = wait_meta(lambda r: r.get("model") == "bogus-model-id-xyz") or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid")) or {}
        echo_model = ((br.get("response_raw") or {}).get("model"))
        ok = (st == 200 and rec.get("http_status") == 200
              and rec.get("model") == "bogus-model-id-xyz"   # passthrough, never rewritten
              and echo_model == MODEL)                        # engine echo captured verbatim
        check("S3 name-lenient -> bogus id 200; rec=requested id; body=response_raw canonical echo", ok,
              f"st={st} rec_model={rec.get('model')} echo={echo_model}")

        # --- S4 engine-key swap + XFF (whole stub log so far) ---
        eng_sha = hashlib.sha256(engine_key.encode()).hexdigest()[:12]
        cli_sha = hashlib.sha256(key1.encode()).hexdigest()[:12]
        posts = []
        with open(stub_log) as f:
            posts = [json.loads(l) for l in f if l.strip()
                     and json.loads(l).get("method") == "POST"]
        ok = (posts
              and all(p.get("bearer_sha12") == eng_sha for p in posts)
              and all(p.get("bearer_sha12") != cli_sha for p in posts)
              and all(p.get("xff") for p in posts))
        check("S4 engine-key swap -> stub saw ENGINE bearer only + XFF on every POST", ok,
              f"n={len(posts)}")

        # --- S5 error mid-stream (#5633 shape) ---
        err_payload = dict(payload, model="__strata_error__", stream=True)
        st, _, data = http("POST", "/v1/chat/completions",
                           body=json.dumps(err_payload), bearer=key1)
        text = data.decode("utf-8", "replace")
        rec = wait_meta(lambda r: r.get("model") == "__strata_error__") or {}
        ok = (st == 200 and '"error"' in text and "[DONE]" in text
              and rec.get("http_status") == 200
              and rec.get("finish_reason") is None       # no fabricated finish
              and rec.get("usage") is None)              # no usage chunk arrived
        check("S5 error mid-stream -> error object + [DONE], recorded gracefully (no finish/usage)", ok,
              f"st={st} fin={rec.get('finish_reason')} u={rec.get('usage')}")

        # --- S6 honest zero: cached_tokens 0 parsed as 0, never null ---
        nc_payload = dict(payload, model="__strata_nocache__")
        st, _, _ = http("POST", "/v1/chat/completions",
                        body=json.dumps(nc_payload), bearer=key1)
        rec = wait_meta(lambda r: r.get("model") == "__strata_nocache__") or {}
        u = rec.get("usage") or {}
        ok = st == 200 and u.get("cached_tokens") == 0 and "cached_tokens" in u
        check("S6 cached zero -> parsed as 0 (not null) — dash 0-vs-missing rule holds", ok,
              f"u={u}")

        # --- S7 attached usage: explicit include_usage=false ---
        att_payload = {"model": MODEL, "stream": True, "max_tokens": 32,
                       "messages": [{"role": "user", "content": "attached usage"}],
                       "stream_options": {"include_usage": False}}
        st, _, data = http("POST", "/v1/chat/completions",
                           body=json.dumps(att_payload), bearer=key1)
        rec = wait_meta(lambda r: r.get("stream") is True and r.get("max_tokens") == 32) or {}
        u = rec.get("usage") or {}
        ok = (st == 200 and u.get("prompt_tokens") == 1234
              and u.get("cached_tokens") == 23 and u.get("reasoning_tokens") == 7
              and rec.get("finish_reason") == "stop")
        check("S7 include_usage=false -> usage from the FINISH chunk still recorded", ok,
              f"st={st} u={u}")

        # --- S8 client abort -> client_gone + drained usage/body ---
        stub.terminate(); stub.wait(); time.sleep(0.3)
        stub = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                                 "--key-file", engine_env, "--model", MODEL,
                                 "--log", stub_log, "--stream-delay", "0.05"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env=stub_env)
        assert wait_port(PSTUB)
        conn = HTTPConnection("127.0.0.1", PPROXY, timeout=30)
        conn.request("POST", "/v1/chat/completions", body=json.dumps(spayload),
                     headers={"Content-Type": "application/json",
                              "Authorization": f"Bearer {key1}"})
        resp = conn.getresponse()
        resp.read(64)                                          # take some stream…
        conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                             struct.pack("ii", 1, 0))          # …then vanish with RST
        conn.close()
        rec = wait_meta(lambda r: r.get("client_gone") is True, timeout=20) or {}
        br = wait_body(lambda b: rec and b.get("rid") == rec.get("rid"), timeout=20) or {}
        ok = (rec.get("client_gone") is True
              and isinstance(rec.get("client_gone_s"), (int, float))
              and rec.get("client_gone_s", 0) > 0
              and rec.get("state") == "completed"               # engine ran to completion
              and (rec.get("usage") or {}).get("prompt_tokens") == 1234   # drained: usage real
              and rec.get("captured") is True
              and br.get("response_text") == "Stub stream tokens OK")
        check("S8 client abort -> client_gone + drained usage/body", ok,
              f"gone={rec.get('client_gone')} s={rec.get('client_gone_s')} state={rec.get('state')}")
    finally:
        for p in (stub, proxy):
            try:
                p.terminate(); p.wait(timeout=5)
            except Exception:
                pass

    npass = sum(1 for _, ok, _ in results if ok)
    print(f"\n{npass}/{len(results)} PASS")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(run())
