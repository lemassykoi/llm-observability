#!/usr/bin/env python3
"""stop_drill.py — abort a streaming request mid-generation; prove client_gone.

Usage: stop-drill.py <url> <keyfile> <model> <max_tokens>

The key is read in-process (never argv, never printed). Prints only
non-secret facts: status, bytes read, elapsed, abort time. The proxy keeps
draining the engine by design, so the audit record lands when the generation
completes (seconds later) with client_gone=true + full usage.
"""
import http.client
import json
import socket
import struct
import sys
import time
import urllib.parse

url, keyfile, model, max_tokens = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
u = urllib.parse.urlsplit(url)
with open(keyfile) as f:
    key = f.read().strip()          # never printed, never in argv
body = json.dumps({
    "model": model, "stream": True, "max_tokens": max_tokens,
    "messages": [{"role": "user",
                  "content": ("Count slowly from 1 to 300, one number per line. "
                              "Between numbers write a short remark.")}],
}).encode()
conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=120)
conn.request("POST", u.path, body=body,
             headers={"Content-Type": "application/json",
                      "Authorization": "Bearer " + key,
                      "Accept": "text/event-stream"})
resp = conn.getresponse()
t0 = time.time()
print(f"[drill] status {resp.status} @ {time.time()-t0:.2f}s")
if resp.status != 200:
    print(f"[drill] ABORT: non-200 — {resp.read(200)!r}")
    sys.exit(1)
got = resp.read(200)                # first 200 B of the SSE body
print(f"[drill] read {len(got)}B @ {time.time()-t0:.2f}s — stopping the client now")
conn.sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
conn.close()
print(f"[drill] RST sent @ {time.time()-t0:.2f}s; record lands when the engine "
      f"finishes (drain-by-design) — verify with the tail reader")
