#!/usr/bin/env python3
"""stub-engine-strata.py — DERIVED from tools/stub-engine.py (upstream
commit 08915a7). Lab-local Strata shape; the vendored stub is NEVER edited in
place (PROVENANCE.md sync contract). The STUB_STRATA=1 semantics are baked in —
this file IS the Strata-shaped stub.

Shape mirrored from the 2026-12-06 live probe (probe/strata-raw.txt, engine
0.1.74) + serve/server.py source (Niko1221/Strata @ 117c554a8):

  * usage: prompt_tokens_details.cached_tokens is NATIVE (conversation cache —
    no flag; the proxy parser consumes it exactly like SGLang --enable-cache-report)
    + completion_tokens_details.reasoning_tokens. Values here: cached 23,
    reasoning 7 (a real probe saw cached 23/28 on a repeated prompt).
  * llama.cpp `timings` block: non-stream -> top level; stream -> rides the
    FINISH chunk (NOT the usage tail). The proxy computes its own timings and
    ignores this field — it must tolerate it.
  * stream layout: `: keep-alive` comment lines; role chunk with EMPTY content
    (must NOT set TTFT); reasoning_content deltas; content deltas; finish chunk
    (delta {}, finish_reason, + timings); usage tail {choices: [], usage} when
    stream_options.include_usage (the proxy injects it when absent) — usage
    ATTACHED to the finish chunk when include_usage is explicitly false.
  * NAME-LENIENT: any model id -> 200; every response echoes the CANONICAL id
    (state model), never the requested one. (vLLM is strict — opposite.)
  * 401 body: {"error": {"type": "authentication_error",
    "message": "missing or wrong API key"}}.
  * /metrics: JSON status blob (NOT Prometheus text) — LP_METRICS_SAMPLE stays
    OFF on the Strata lane; native cached_tokens is the truth.
  * Trigger models (test hooks, lenient stub so any id answers):
      "__strata_error__"    -> mid-stream error object then [DONE] (#5633 shape:
                               no fabricated finish_reason, no usage chunk)
      "__strata_nocache__"  -> usage with cached_tokens: 0 (honest zero, not null)
  * Engine-key enforcement + request log (bearer sha256[:12], never the bearer)
    + deliberately split byte boundaries + --stream-delay: as the vendored stub.

Usage: stub-engine-strata.py --port 21501 --key-file <env> --model qwen4-35b-a3b-ud-q4_k_xl
"""
from __future__ import annotations
import argparse
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Deterministic prefix-cache counters (kept for symmetry with the vendored stub;
# the Strata lane runs LP_METRICS_SAMPLE=off — native usage carries the truth).
_ccount = {"hits": 0.0, "queries": 0.0, "lock": threading.Lock()}

MODEL_DEFAULT = "qwen4-35b-a3b-ud-q4_k_xl"

state = {"model": MODEL_DEFAULT, "key": "", "log": "/tmp/opencode/stub-requests.log",
         "delay": 0.0, "lock": threading.Lock()}


def _usage(cached=23):
    """Strata usage shape — native cached_tokens + reasoning split."""
    return {"prompt_tokens": 1234, "completion_tokens": 56, "total_tokens": 1290,
            "prompt_tokens_details": {"cached_tokens": cached},
            "completion_tokens_details": {"reasoning_tokens": 7}}


def _timings():
    """llama.cpp timings block as Strata emits it (values from the live probe)."""
    return {"cache_n": 23, "prompt_n": 1234, "prompt_ms": 80.7,
            "prompt_per_token_ms": 2.989, "prompt_per_second": 334.6,
            "predicted_n": 56, "predicted_ms": 268.0,
            "predicted_per_token_ms": 4.785, "predicted_per_second": 209.0,
            "draft_n": 10, "draft_n_accepted": 9}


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
            return self._json({"status": "ok", "max_context": 1048576,
                               "model": state["model"], "family": "qwen4",
                               "images": True, "api_key": True, "loaded": True,
                               "service": "strata"})
        if path == "/metrics":
            # Strata's /metrics is a JSON status blob, NOT Prometheus text.
            body = json.dumps({"engine": {
                "model": state["model"], "max_context": 1048576,
                "version": "0.1.74-stub", "kv": "int8",
                "conversation_cache_slots": 4, "loaded": True}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if path == "/v1/models":
            return self._json({"object": "list", "data": [{
                "id": state["model"], "object": "model",
                "created": 1796443483, "owned_by": "strata",
                "status": {"value": "loaded"},
                "max_model_len": 1048576, "context_length": 1048576,
                "limit": {"context": 1048576, "output": 1048568}}]})
        return self._json({"error": {"message": "not found"}}, 404)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        raw = self._body()
        _rec("POST", path, self.headers, len(raw))
        if path not in ("/v1/chat/completions", "/v1/completions", "/v1/embeddings"):
            return self._json({"error": {"message": "not found"}}, 404)
        if not self._key_ok():
            # Strata's exact 401 body (probe P5).
            return self._json({"error": {"type": "authentication_error",
                                         "message": "missing or wrong API key"}}, 401)
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            return self._json({"error": {"message": "bad json"}}, 400)
        # NAME-LENIENT: no strict model check — any id answers 200 (probe P4).
        # Responses echo the canonical id, never the requested one.
        with _ccount["lock"]:
            _ccount["queries"] += 1100
            _ccount["hits"] += 1000
        if payload.get("stream"):
            return self._sse(payload)
        return self._plain(payload)

    # -- non-streaming --
    def _plain(self, payload):
        rid = "chatcmpl-stub-" + hashlib.sha1(json.dumps(payload, sort_keys=True)
                                              .encode()).hexdigest()[:10]
        nocache = payload.get("model") == "__strata_nocache__"
        obj = {
            "id": rid, "object": "chat.completion", "created": int(time.time()),
            "model": state["model"],
            "choices": [{"index": 0, "message": {
                "role": "assistant", "content": "Stub response OK.",
                "reasoning_content": "Stub reasoning."}, "finish_reason": "stop"}],
            "usage": _usage(cached=0 if nocache else 23),
            "timings": _timings(),
        }
        return self._json(obj)

    # -- streaming, Strata layout + deliberately split byte boundaries --
    def _sse(self, payload):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        rid = "chatcmpl-stub-strata"
        model_echo = state["model"]          # lenient: echo the CANONICAL id
        # the proxy injects include_usage when the client didn't ask; an explicit
        # false rides the finish chunk instead (Strata source: split_usage gate).
        inc = bool((payload.get("stream_options") or {}).get("include_usage", True))
        error_mode = payload.get("model") == "__strata_error__"
        nocache = payload.get("model") == "__strata_nocache__"
        usage = _usage(cached=0 if nocache else 23)

        def chunk(delta, finish=None, extra=None):
            o = {"id": rid, "object": "chat.completion.chunk",
                 "created": int(time.time()), "model": model_echo,
                 "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if extra:
                o.update(extra)
            return "data: " + json.dumps(o, ensure_ascii=False) + "\n\n"

        parts = []
        # Strata emits keep-alive SSE comments while the engine thinks — the
        # proxy parser must skip them (non-data lines).
        parts.append(": keep-alive\n\n")
        parts.append(": keep-alive\n\n")
        # role chunk with EMPTY content — must NOT set TTFT
        parts.append(chunk({"role": "assistant", "content": ""}, None))
        # reasoning deltas (thinking on)
        parts.append(chunk({"reasoning_content": "Thinking"}, None))
        parts.append(chunk({"reasoning_content": "..."}, None))
        # content deltas
        for tok in ["Stub", " stream", " tokens", " OK"]:
            parts.append(chunk({"content": tok}, None))

        if error_mode:
            # #5633 shape: an error object, then [DONE]. No fabricated
            # finish_reason, no usage chunk.
            parts.append("data: " + json.dumps(
                {"error": {"type": "server_error",
                           "message": "stub mid-stream error"}}) + "\n\n")
            parts.append("data: [DONE]\n\n")
        else:
            if inc:
                # finish chunk carries timings (Strata quirk); usage rides its
                # own tail chunk with choices: [].
                parts.append(chunk({}, "stop", {"timings": _timings()}))
                tail = {"id": rid, "object": "chat.completion.chunk",
                        "created": int(time.time()), "model": model_echo,
                        "choices": [], "usage": usage}
                parts.append("data: " + json.dumps(tail, ensure_ascii=False) + "\n\n")
            else:
                # explicit include_usage=false: usage ATTACHED to the finish chunk
                o = {"id": rid, "object": "chat.completion.chunk",
                     "created": int(time.time()), "model": model_echo,
                     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                     "usage": usage, "timings": _timings()}
                parts.append("data: " + json.dumps(o, ensure_ascii=False) + "\n\n")
            parts.append("data: [DONE]\n\n")

        data = "".join(parts).encode()
        # uneven fragment boundaries: 7, 13, 5, 31, ... cycling — the proxy must
        # reassemble events across chunks (same discipline as the vendored stub).
        i = 0
        frag_sizes = [7, 13, 5, 31]
        fi = 0
        while i < len(data):
            n = frag_sizes[fi % len(frag_sizes)]
            fi += 1
            c = data[i:i + n]
            i += n
            self.wfile.write(b"%x\r\n" % len(c) + c + b"\r\n")
            self.wfile.flush()
            if state["delay"] > 0:
                time.sleep(state["delay"])
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=21501)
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
    print(f"[stub-strata] 127.0.0.1:{args.port} model={args.model} "
          f"key=<{len(key)} chars> log={args.log}", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
