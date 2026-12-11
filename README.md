# llm-observability

Generic auth / audit / monitor stack for local LLM inference engines
(**vLLM, Strata, SGLang** — anything speaking an OpenAI-compatible API).

One reverse proxy per engine box, one collector view, zero secrets in the
repo: per-identity Bearer keys validated against a sha256 table, EVERY
request audited (who · IP · time · model · tokens incl. reasoning/cached
split · TTFT · duration · finish_reason · client_gone · max_tokens), bodies
gzipped with retention, engine loopback-only, fail-open logging / fail-closed
auth. Monitoring noise is segregated at the source; a RAM-only collector
merges lanes read-only over ssh into one dark-theme view (requests · People
& IPs · Health) with basic auth.

```
clients (per-identity Bearer)
   │
   ▼  0.0.0.0:<public port>
┌────────────────────────────┐      ┌──────────────────────────┐
│ proxy (auth + audit)       │─────▶│ engine (127.0.0.1 only)  │
│  sha256 key table          │engine│  vLLM / Strata / SGLang  │
│  JSONL audit + body capture│ key  └──────────────────────────┘
│  open /metrics /v1/models  │      ┌──────────────────────────┐
└────────────────────────────┘      │ collector (audit CT)     │
   │  /healthz (open)               │  RAM rings, ssh tails,   │
   └───────────────────────────────▶│  zero durable storage    │
                                    └──────────────────────────┘
```

## Layout

| Path | What |
|---|---|
| `tools/` | the stack: `proxy.py` (auth + audit reverse proxy), `keys.py` (key table CLI), `dash/` (per-box + collector dashboards), vendored test matrix |
| `lab/collect.py` | collector-dash: merged live view over N lanes (ssh tails → RAM rings), basic auth, HTMX polling |
| `lab/render.py` | view layer: requests table, People & IPs, health matrix (stdlib-only HTML) |
| `lab/merge.py` | lane tails + merged store (SWMR ring discipline, inode-aware tail) |
| `lab/gpu/` | nvidia-smi → Prometheus textfile exporter (GPU telemetry) |
| `lab/test_*.py` | suites: vendored matrix vs the derived proxy, collector, render, Strata shape |
| `lab/stub-engine-strata.py` | stub engine for tests (SSE + usage shapes) |

## Deploy one lane

1. Engine box: `python3 keys.py --file keys.json add <identity> --hosts <n>`;
   generate the engine key into `/etc/coreme-llm-proxy/engine.env` (0640);
   install `coreme-llm-proxy.service` + `proxy.env` (ports, labels, log dir);
   engine stays loopback-only (`ss -tln` proves it).
2. Verify: `/healthz` ok+upstream_ok · no-key POST → 401+record · valid key →
   200+record · wrong model → engine's own 404 unchanged.
3. Collector box: `COLLECT_LANE_n_*` env blocks (one per lane), ssh trust to
   each lane box (read-only tails), `setup-auth.py` for the dash credential
   (one-shot plaintext, read on the machine, shred).

Open endpoints (`/metrics`, `/v1/models`) write no audit records at the
source — monitoring health is a time-series concern (Prometheus `up`, Kuma),
not event audit; `LP_AUDIT_OPEN_PASSTHROUGH=1` restores the legacy
one-record-per-open-passthrough behaviour.

## Tests

```
python3 tools/test_proxy.py          # vendored matrix 20/20
python3 tools/dash/test_dash.py      # 40/40
python3 tools/dash/test_collect.py   # 37/37
python3 lab/test_proxy_lab.py        # lab proxy suite
python3 lab/test_render.py           # view layer
python3 lab/test_collect.py          # collector tails
```

## License

MIT — see `LICENSE`. This repository is a sanitized public mirror of a
private ops repository; live topology, key material and client-specific
operational docs never leave the private side.