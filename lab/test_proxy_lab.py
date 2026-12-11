#!/usr/bin/env python3
"""test_proxy_lab.py — lab suite for the LAB-derived proxy (tools/proxy.py).

Three parts:

Part A — full vendored matrix vs the derived copy. The UNMODIFIED
tools/test_proxy.py (T1..T19b, 20 checks) runs against
tools/proxy.py through a staging dir (vendored keys.py + stub-engine.py +
the derived proxy renamed proxy.py). Proves the R1 delta breaks NOTHING in
the whole proxy contract (auth matrix, capture path, SSE, cache attribution,
housekeeping, open endpoints still answering 200 without a key).

Part B — R1 open-passthrough audit segregation (ARCHITECTURE-STUDY §3.3),
checked directly against tools/proxy.py + the vendored stub:

  P1  GET /metrics ×3 + /v1/models ×2 -> all 200; FRESH LOG WINDOW gains
      ZERO records; journal carries the suppression line
  P2  inference with valid key -> 200 + record (capture path untouched)
  P3  inference no-key -> 401 + record (auth=no-key — missed-client detector)
  P4  inference bad-key -> 401 + record (auth=bad-key)
  P5  open path WITH a garbage bearer -> still 200 (open paths never
      authenticate) and still no record
  P6  LP_AUDIT_OPEN_PASSTHROUGH=1 -> the record comes back (kill-switch works)
  P7  engine down -> GET /metrics -> 502 and NO record (R1ext: failed open
      passthroughs are monitoring noise — engine health belongs to Prometheus
      `up` / Kuma); the 502 journal line keeps it diagnosable

Part C — 2026-12-11 review fixes, unit-checked against tools/proxy.py + the
purge tool imported as MODULES (no subprocess):

  U1  gap-race re-check: a request starting AFTER a record's _if_end must
      block that record's cache attribution (the dirty flag was computed
      before the counter scrape — the 12-08 over-attribution anomaly)
  U2  clamp: attributed cached_tokens never exceed the record's prompt_tokens
      (+ U2b: a clean window still attributes — the fix must not kill it)
  U3  purge-monitor-records INFERENCE_PATHS == proxy INFERENCE_PATHS
      (typo regression: /v/embeddings purged real missed-client evidence)

Keys via keys.py into a temp table (plaintext never printed). The Part A
staging run and Part B use fixed ports 21476/21502 (no clash with the
vendored 21474/21500 or the Strata suite's 21475/21501).

Usage: python3 lab/test_proxy_lab.py   (exit 0 = all pass)
"""
from __future__ import annotations
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
LAB_PROXY = os.path.join(ROOT, "tools", "proxy.py")
VEND = os.path.join(ROOT, "tools")
STUB = os.path.join(VEND, "stub-engine.py")
KEYS = os.path.join(VEND, "keys.py")

BASE = "/tmp/opencode/proxytest-lab"
STAGE = "/tmp/opencode/labproxy-staging"
PPROXY, PSTUB = 21476, 21502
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
    from http.client import HTTPConnection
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


def wait_meta(pred, timeout=5.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        for r in reversed(meta_log()):
            if pred(r):
                return r
        time.sleep(0.1)
    return None


# ------------------------------------------------- Part A: vendored matrix ---
def part_a_vendored_matrix():
    """Run the UNMODIFIED vendored test_proxy.py against tools/proxy.py."""
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    for f in ("test_proxy.py", "keys.py", "stub-engine.py"):
        shutil.copy2(os.path.join(VEND, f), STAGE)
    shutil.copy2(LAB_PROXY, os.path.join(STAGE, "proxy.py"))
    r = subprocess.run([sys.executable, os.path.join(STAGE, "test_proxy.py")],
                       capture_output=True, text=True, timeout=600,
                       env=_no_polkit_env())
    out = r.stdout + r.stderr
    tail = [l for l in out.splitlines() if " PASS" in l or " FAIL" in l]
    summary = tail[-1] if tail else "(no summary line)"
    # every check line must be PASS; the summary must be N/N
    fails = [l for l in out.splitlines() if l.startswith("FAIL")]
    ok = r.returncode == 0 and not fails and " FAIL" not in summary
    check("A  vendored matrix (T1..T19b) green against tools/proxy.py", ok,
          f"rc={r.returncode} {summary}" + (f" fails={fails[:2]}" if fails else ""))
    return ok


# --------------------------------------------------- Part B: R1 segregation ---
def part_b_openpassthrough():
    import secrets
    shutil.rmtree(BASE, ignore_errors=True)
    os.makedirs(os.path.join(BASE, "logs"))
    os.makedirs(os.path.join(BASE, "issued"))
    table = os.path.join(BASE, "keys.json")
    engine_env = os.path.join(BASE, "engine.env")

    engine_key = "sk-test-labproxy-engine-" + secrets.token_urlsafe(24)
    with open(engine_env, "w") as f:
        f.write(f"VLLM_API_KEY={engine_key}\n")
    os.chmod(engine_env, 0o600)

    env_k = _no_polkit_env({"LP_KEYS_FILE": table,
                            "LP_ISSUED_DIR": os.path.join(BASE, "issued")})
    r = subprocess.run([sys.executable, KEYS, "--file", table, "add",
                        "labproxy-test", "--hosts", "127.0.0.1"],
                       capture_output=True, text=True, env=env_k)
    key1_id = [t for t in (r.stdout + r.stderr).split()
               if t.startswith("key_id=")][0].split("=")[1]
    key1 = open(os.path.join(BASE, "issued", key1_id + ".key")).read().strip()

    stub_log = os.path.join(BASE, "stub-requests.log")
    open(stub_log, "w").close()

    def start_stub():
        p = subprocess.Popen([sys.executable, STUB, "--port", str(PSTUB),
                              "--key-file", engine_env, "--model", MODEL,
                              "--log", stub_log],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert wait_port(PSTUB), "stub did not start"
        return p

    proxy_out = os.path.join(BASE, "proxy.out")

    def start_proxy(extra_env=None):
        penv = dict(os.environ,
                    VM_BIND="127.0.0.1", VM_PORT=str(PPROXY),
                    VM_UPSTREAM_HOST="127.0.0.1", VM_UPSTREAM_PORT=str(PSTUB),
                    VM_PROVIDER_KEY_FILE=engine_env, VM_MODEL_LABEL=MODEL,
                    LP_KEYS_FILE=table, LP_LOG_DIR=os.path.join(BASE, "logs"),
                    LP_MAX_BODY_MB="1", LP_CAPTURE_BODIES="1",
                    PROXY_ENGINE_LABEL="labproxy-test")
        if extra_env:
            penv.update(extra_env)
        fh = open(proxy_out, "a")
        p = subprocess.Popen([sys.executable, LAB_PROXY], env=penv,
                             stdout=fh, stderr=subprocess.STDOUT)
        assert wait_port(PPROXY), "proxy did not start"
        return p, fh

    stub = start_stub()
    proxy, fh = start_proxy()
    try:
        payload = {"model": MODEL, "stream": False,
                   "messages": [{"role": "user", "content": "hello labproxy"}],
                   "max_tokens": 16}
        body_json = json.dumps(payload)

        # --- P1: open passthroughs answer 200, produce NO records ---
        n0 = len(meta_log())
        stats = [http("GET", "/metrics")[0] for _ in range(3)]
        stats += [http("GET", "/v1/models")[0] for _ in range(2)]
        time.sleep(1.5)                      # log_meta lands after the response
        n1 = len(meta_log())
        with open(proxy_out) as f:
            journal = f.read()
        check("P1 open /metrics + /v1/models -> 200, zero new records, journal line",
              all(s == 200 for s in stats) and n1 == n0
              and "audit record suppressed" in journal,
              f"stats={stats} n {n0}->{n1} journal={'suppressed' in journal}")

        # --- P2: inference with valid key -> 200 + record ---
        st, _, _ = http("POST", "/v1/chat/completions", body=body_json, bearer=key1)
        rec = wait_meta(lambda r: r.get("auth") == "ok" and r.get("http_status") == 200
                        and r.get("path") == "/v1/chat/completions") or {}
        check("P2 inference w/ key -> 200 + record (capture path untouched)",
              st == 200 and rec.get("key_id") == key1_id
              and (rec.get("usage") or {}).get("prompt_tokens") == 1234,
              f"st={st} rec={bool(rec)}")

        # --- P3/P4: rejects still audited ---
        st, _, b3 = http("POST", "/v1/chat/completions", body=body_json)
        rec = wait_meta(lambda r: r.get("auth") == "no-key") or {}
        st2, _, _ = http("POST", "/v1/chat/completions", body=body_json,
                         bearer="sk-coreme-bogus" + "x" * 32)
        rec2 = wait_meta(lambda r: r.get("auth") == "bad-key") or {}
        check("P3/P4 no-key + bad-key -> 401 + records (missed-client detector alive)",
              st == 401 and rec.get("state") == "rejected"
              and st2 == 401 and rec2.get("state") == "rejected"
              and b"no Authorization header presented" in b3,
              f"{st}/{st2} hint={b'no Authorization header presented' in b3}")

        # --- P5: open path ignores auth entirely, still no record ---
        n0 = len(meta_log())
        st, _, _ = http("GET", "/metrics", bearer="sk-garbage-" + "y" * 32)
        time.sleep(1.0)
        check("P5 open path + garbage bearer -> 200, still no record",
              st == 200 and len(meta_log()) == n0, f"st={st}")

        # --- P6: kill-switch LP_AUDIT_OPEN_PASSTHROUGH=1 restores records ---
        proxy.terminate(); proxy.wait(timeout=5); fh.close()
        proxy, fh = start_proxy({"LP_AUDIT_OPEN_PASSTHROUGH": "1"})
        n0 = len(meta_log())
        st, _, _ = http("GET", "/metrics")
        rec = wait_meta(lambda r: r.get("fmt") == "passthrough"
                        and r.get("auth") == "open" and r.get("http_status") == 200)
        check("P6 LP_AUDIT_OPEN_PASSTHROUGH=1 -> open passthrough record restored",
              st == 200 and rec is not None and len(meta_log()) == n0 + 1,
              f"st={st} rec={bool(rec)}")

        # --- P7: engine down -> 502, NO record (R1ext), 502 journal line ---
        proxy.terminate(); proxy.wait(timeout=5); fh.close()
        stub.terminate(); stub.wait(timeout=5)
        time.sleep(0.4)
        proxy, fh = start_proxy()          # suppression ON (default)
        n0 = len(meta_log())
        st, _, _ = http("GET", "/metrics")
        time.sleep(1.0)
        with open(proxy_out) as f:
            journal = f.read()
        check("P7 engine down -> 502, NO audit record (R1ext), 502 journal line",
              st == 502 and len(meta_log()) == n0
              and "502 passthrough" in journal,
              f"st={st} delta={len(meta_log()) - n0}")
    finally:
        for p in (stub, proxy):
            try:
                p.terminate(); p.wait(timeout=5)
            except Exception:
                pass
        try:
            fh.close()
        except Exception:
            pass


# ------------------------------------------------- Part C: review fixes ----
def part_c_review_fixes():
    """2026-12-11 review fixes — tools/proxy.py + purge tool as MODULES."""
    import importlib.util

    def _load(name, path):
        spec = importlib.util.spec_from_file_location(name, path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    lp = _load("lab_proxy_mod", LAB_PROXY)
    purge = _load("purge_tool_mod", os.path.join(HERE, "purge-monitor-records.py"))

    def fresh(pt=50):
        return {"auth": "ok", "fmt": "json",
                "usage": {"prompt_tokens": pt, "completion_tokens": 5}}

    def reset(counters):
        lp._cache_last = None
        lp._active.clear()
        lp._add_seq = 0
        lp._scrape_counters = lambda: counters

    # U1 — gap race: r1 ends; THEN r2 starts (after _if_end, before the
    # scrape). The re-check must mark r1 dirty -> cache_note, no attribution.
    reset((10.0, 100.0))
    r1 = fresh()
    lp._if_add(r1)
    d1 = lp._if_end(r1)
    lp._cache_last = (time.monotonic(), 0.0, 0.0)   # anchor before r1's window
    r2 = fresh()
    lp._if_add(r2)                                   # <-- the gap
    lp._cache_attribute(r1, d1)
    u1 = (r1.get("cache_note") is not None
          and (r1.get("usage") or {}).get("cached_tokens") is None)
    check("U1 gap-race re-check: post-end start blocks attribution", u1,
          f"note={r1.get('cache_note')!r} usage={r1.get('usage')}")

    # U2 — clamp: hits (25) exceed the record's prompt (20) -> clamped to 20.
    reset((25.0, 100.0))
    r3 = fresh(pt=20)
    lp._if_add(r3)
    d3 = lp._if_end(r3)
    lp._cache_last = (time.monotonic(), 0.0, 0.0)
    lp._cache_attribute(r3, d3)
    u2 = (r3.get("usage") or {}).get("cached_tokens") == 20
    check("U2 clamp: cached <= prompt_tokens", u2,
          f"cached={(r3.get('usage') or {}).get('cached_tokens')}")

    # U2b — clean window still attributes (the fix must not kill the feature).
    reset((10.0, 100.0))
    r4 = fresh()
    lp._if_add(r4)
    d4 = lp._if_end(r4)
    lp._cache_last = (time.monotonic(), 0.0, 0.0)
    lp._cache_attribute(r4, d4)
    u2b = (r4.get("usage") or {}).get("cached_tokens") == 10
    check("U2b clean window attributes (10 cached of 50 prompt)", u2b,
          f"cached={(r4.get('usage') or {}).get('cached_tokens')}")

    # U3 — purge-tool path set parity with the proxy.
    u3 = purge.INFERENCE_PATHS == set(lp.INFERENCE_PATHS)
    check("U3 purge INFERENCE_PATHS == proxy INFERENCE_PATHS", u3,
          f"purge={sorted(purge.INFERENCE_PATHS)}")


def main():
    part_a_vendored_matrix()
    part_b_openpassthrough()
    part_c_review_fixes()
    npass = sum(1 for _, ok, _ in results if ok)
    print(f"\n{npass}/{len(results)} PASS")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
