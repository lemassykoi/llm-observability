#!/usr/bin/env python3
"""tail_gone.py — print the newest client_gone record from today's audit log
(read-only; run on a lane box as any user who can read the log dir)."""
import json
import os
import time

p = f"/var/log/llm-proxy/requests-{time.strftime('%Y%m%d')}.jsonl"
if not os.path.exists(p):
    print("NO FILE", p)
    raise SystemExit(1)
with open(p, "rb") as f:
    f.seek(max(0, os.path.getsize(p) - 65536))
    lines = f.read().splitlines()
found = 0
for ln in reversed(lines):
    if not ln.strip():
        continue
    try:
        r = json.loads(ln)
    except Exception:
        continue
    if r.get("client_gone"):
        found += 1
        print(json.dumps({k: r.get(k) for k in
                          ("rid", "ts", "owner", "client_ip", "engine", "state",
                           "http_status", "stream", "client_gone", "client_gone_s",
                           "finish_reason", "captured", "wallclock_s")}, indent=1))
        print("usage:", json.dumps(r.get("usage")))
        if found >= 2:
            break
if not found:
    print(f"NO client_gone record in the last {len(lines)} lines of {p}")
