#!/usr/bin/env python3
"""stub-engine.py — fake vLLM/SGLang engine for proxy tests (local, the control node).

Implements the contract the proxy feeds from (README-pgpx1.md "Verify vLLM
exposure"), with the strictness that matters for the acceptance matrix:

  GET  /health             -> 200 {"status":"ok"}
  GET  /metrics            -> minimal prom text (a few vllm:* families)
  GET  /v1/models          -> {"data":[{"id":MODEL,"max_model_len":1048576}]}
  POST /v1/chat/completions | /v1/completions | /v1/embeddings
      * ENGINE-KEY ENFORCEMENT: Authorization must be exactly
        "Bearer <key from --key-file>" else 401 — proves the proxy swapped keys.
      * STRICT model check (unknown model -> 404, vLLM-style) — proves the
        proxy passes the model id through untouched.
      * stream=true  -> chunked SSE with DELIBERATELY SPLIT byte boundaries
        (every event is fragment-written in uneven pieces — exercises the tee's
        cross-chunk event reassembly), ending with a usage chunk (choices:[])
        carrying reasoning_tokens + cached_tokens split, then data: [DONE].
      * stream=false -> JSON with usage + message.content + message.reasoning_content
        + finish_reason "stop".
      * Everything else -> 404.
  Records each request to --log (default /tmp/opencode/stub-requests.log):
  method path model stream + sha256[:12] of the received bearer (NEVER the
  bearer) + body length — for the key-swap assertion.

Usage: stub-engine.py --port 11500 --key-file /tmp/opencode/test-engine.env
       [--model qwen4-35b-a3b-nvfp4] [--log /tmp/opencode/stub-requests.log]
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# STUB_SGLANG=1 -> SGLang-shaped usage: no prompt_tokens_details (the laneB
# engine's shape); the proxy must tolerate missing detail blocks.
SGLANG = os.environ.get("STUB_SGLANG", "").lower() in ("1", "true", "on")
# SGLang --enable-cache-report shape: SGLang-shaped usage PLUS
# prompt_tokens_details.cached_tokens (what the flag turns on; 2026-12-06).
CACHE_REPORT = os.environ.get("STUB_CACHE_REPORT", "").lower() in ("1", "true", "on")

# Deterministic prefix-cache counters for the proxy attribution tests (T19):
# every accepted POST adds +1000 hits / +1100 queries, so the proxy's sampler
# deltas are predictable per request.
_ccount = {"hits": 0.0, "queries": 0.0, "lock": threading.Lock()}


def _usage():
    u = {"prompt_tokens": 1234, "completion_tokens": 56, "total_tokens": 1290,
         "completion_tokens_details": {"reasoning_tokens": 7}}
    if not SGLANG or CACHE_REPORT:
        u["prompt_tokens_details"] = {"cached_tokens": 1000}
    return u

MODEL_DEFAULT = "qwen4-35b-a3b-nvfp4"

state = {"model": MODEL_DEFAULT, "key": "", "log": "/tmp/opencode/stub-requests.log",
         "delay": 0.0, "lock": threading.Lock()}


def _bearer_hash(hdr):
    if not hdr:
        return "none"
    tok = hdr[7:] if hdr.lower().startswith("bearer ") else hdr
    return hashlib.sha256(tok.encode("utf-8", "replace")).hexdigest()[:12]


def _rec(method, path, hdrs, bodylen):
    line = json.dumps({
        "ts": time.time(), "method": method, "path": path,
        "bearer_sha12": _bearer_hash(hdrs.get("Authorization")),
        "xff": hdrs.get("X-Forwarded-For"), "bodylen": bodylen,
    })
    try:
        with open(state["log"], "a") as f:
            f.write(line + "\n")
    except Exception:
        pass


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        return self.rfile.read(n) if n else b""

    def _key_ok(self):
        return self.headers.get("Authorization", "") == f"Bearer {state['key']}"

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        _rec("GET", path, self.headers, 0)
        if path == "/health":
            return self._json({"status": "ok"})
        if path == "/metrics":
            with _ccount["lock"]:
                h, q = _ccount["hits"], _ccount["queries"]
            body = (b"# HELP vllm:num_requests_running gauge\n"
                    b"# TYPE vllm:num_requests_running gauge\n"
                    b"vllm:num_requests_running 0\n"
                    b"vllm:prompt_tokens_total 123\n"
                    b"# HELP vllm:prefix_cache_hits_total counter\n"
                    b"# TYPE vllm:prefix_cache_hits_total counter\n"
                    + f"vllm:prefix_cache_hits_total {h}\n".encode()
                    + b"# HELP vllm:prefix_cache_queries_total counter\n"
                    + b"# TYPE vllm:prefix_cache_queries_total counter\n"
                    + f"vllm:prefix_cache_queries_total {q}\n".encode())
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/v1/models":
            return self._json({"object": "list", "data": [
                {"id": state["model"], "object": "model",
                 "max_model_len": 1048576}]})
        return self._json({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        raw = self._body()
        _rec("POST", path, self.headers, len(raw))
        if path not in ("/v1/chat/completions", "/v1/completions", "/v1/embeddings"):
            return self._json({"error": {"message": "not found"}}, 404)
        if not self._key_ok():
            return self._json({"error": {"message": "Unauthorized",
                                         "type": "authentication_error"}}, 401)
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            return self._json({"error": {"message": "bad json"}}, 400)
        if payload.get("model") != state["model"]:
            return self._json({"error": {"message": f"The model `{payload.get('model')}` "
                                         f"does not exist.", "type": "invalid_request_error"}},
                              404)
        with _ccount["lock"]:
            _ccount["queries"] += 1100
            _ccount["hits"] += 1000
        if payload.get("stream"):
            return self._sse(payload)
        return self._plain(payload)

    # -- non-streaming --
    def _plain(self, payload):
        rid = "cmpl-stub-" + hashlib.sha1(json.dumps(payload, sort_keys=True)
                                         .encode()).hexdigest()[:10]
        obj = {
            "id": rid, "object": "chat.completion", "created": int(time.time()),
            "model": payload.get("model"),
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "Stub response OK.",
                "reasoning_content": "Stub reasoning."}, "finish_reason": "stop"}],
            "usage": _usage(),
        }
        return self._json(obj)

    # -- streaming, with deliberately split byte boundaries --
    def _sse(self, payload):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        rid = "cmpl-stub-stream"
        events = []
        for i, tok in enumerate(["Stub", " stream", " tokens", " OK"]):
            events.append(json.dumps({
                "id": rid, "object": "chat.completion.chunk",
                "model": payload.get("model"),
                "choices": [{"index": 0, "delta": {"content": tok},
                             "finish_reason": None}]}))
        # reasoning delta first (like the qwen4 parser emits)
        events.insert(0, json.dumps({
            "id": rid, "object": "chat.completion.chunk",
            "model": payload.get("model"),
            "choices": [{"index": 0, "delta": {"reasoning_content": "Thinking..."},
                         "finish_reason": None}]}))
        events.append(json.dumps({
            "id": rid, "object": "chat.completion.chunk",
            "model": payload.get("model"), "choices": [],
            "usage": _usage()}))
        wire = ""
        for i, e in enumerate(events):
            wire += f"data: {e}\n\n"
            if i == len(events) - 2:
                pass  # finish_reason chunk below
        wire += ("data: " + json.dumps({"id": rid, "object": "chat.completion.chunk",
                 "model": payload.get("model"),
                 "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]})
                 + "\n\n")
        wire += "data: [DONE]\n\n"
        data = wire.encode()
        # uneven fragment boundaries: 7, 13, 5, 31, ... cycling — the proxy must
        # reassemble events across chunks (its buf logic).
        i = 0
        frag_sizes = [7, 13, 5, 31]
        fi = 0
        while i < len(data):
            n = frag_sizes[fi % len(frag_sizes)]
            fi += 1
            chunk = data[i:i + n]
            i += n
            self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
            self.wfile.flush()
            if state["delay"] > 0:
                # test hook (--stream-delay): a slow stream lets a client abort
                # mid-generation deterministically (proxy client_gone tests)
                time.sleep(state["delay"])
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=11500)
    ap.add_argument("--key-file", default="/tmp/opencode/test-engine.env")
    ap.add_argument("--model", default=MODEL_DEFAULT)
    ap.add_argument("--log", default="/tmp/opencode/stub-requests.log")
    ap.add_argument("--stream-delay", type=float, default=0.0,
                    help="sleep this many seconds between SSE fragments (tests)")
    args = ap.parse_args()
    key = ""
    try:
        with open(args.key_file) as f:
            for line in f:
                if line.strip().startswith("VLLM_API_KEY="):
                    key = line.strip().split("=", 1)[1].strip().strip('"').strip("'")
    except Exception as e:
        raise SystemExit(f"cannot read key file {args.key_file}: {e}")
    if not key:
        raise SystemExit(f"no VLLM_API_KEY= in {args.key_file}")
    state["model"] = args.model
    state["key"] = key
    state["log"] = args.log
    state["delay"] = args.stream_delay
    srv = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    srv.daemon_threads = True
    print(f"[stub-engine] 127.0.0.1:{args.port} model={args.model} "
          f"key=<{len(key)} chars> log={args.log}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
