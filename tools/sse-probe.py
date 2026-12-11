#!/usr/bin/env python3
"""SSE arrival probe: are stream chunks delivered incrementally or dumped at the end?
Usage: sse-probe.py <url> <keyfile-or-'sudo:ENV:VAR'> <model> [max_tokens]
Prints first-chunk latency, inter-chunk gaps (max/median), last-chunk time."""
import json, ssl, statistics, subprocess, sys, time, urllib.request

url = sys.argv[1]
kspec, model = sys.argv[2], sys.argv[3]
max_tokens = int(sys.argv[4]) if len(sys.argv) > 4 else 150

if kspec.startswith("sudo:"):
    _, envpath, var = kspec.split(":")
    out = subprocess.run(["sudo", "grep", f"^{var}=", envpath],
                         capture_output=True, text=True, check=True).stdout
    key = out.split("=", 1)[1].strip().strip('"').strip("'")
else:
    key = open(kspec).read().strip()

params = {"model": model, "temperature": 0, "max_tokens": max_tokens, "stream": True,
          "messages": [{"role": "user",
                        "content": "Compte de 1 a 60 en francais, une phrase courte par nombre."}]}
if len(sys.argv) > 5 and sys.argv[5] == "industry":
    params["seed"] = 42
    params["chat_template_kwargs"] = {"enable_thinking": False}
else:
    params["reasoning_effort"] = "none"
body = json.dumps(params).encode()
req = urllib.request.Request(url, data=body, headers={
    "Content-Type": "application/json", "Authorization": f"Bearer {key}",
    "Accept": "text/event-stream"})

arrivals, data_lines, errors = [], 0, []
t0 = time.monotonic()
with urllib.request.urlopen(req, timeout=120) as r:
    ctype = r.headers.get("Content-Type", "")
    te = r.headers.get("Transfer-Encoding")
    for raw in r:                      # readline = per upstream-delivered line
        line = raw.decode("utf-8", "replace").rstrip("\r\n")
        if line.startswith("data:"):
            arrivals.append(time.monotonic() - t0)
            data_lines += 1
            if '"error"' in line:
                errors.append(line[:200])
gaps = [round(b - a, 3) for a, b in zip(arrivals, arrivals[1:])]
print(json.dumps({
    "url": url, "content_type": ctype, "transfer_encoding": te,
    "data_events": data_lines,
    "first_event_s": round(arrivals[0], 3) if arrivals else None,
    "last_event_s": round(arrivals[-1], 3) if arrivals else None,
    "max_gap_s": max(gaps) if gaps else None,
    "median_gap_s": statistics.median(gaps) if gaps else None,
    "gaps_top5": sorted(gaps, reverse=True)[:5],
    "errors": errors[:2],
}))
