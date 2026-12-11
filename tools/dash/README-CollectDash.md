# README-CollectDash — unified collector-dash (P4, the control node)

**Merged live view of BOTH LLM lanes' audit logs** — laneA (.231, vLLM) +
laneB (.234, SGLang) — served by `coreme-llm-collect-dash.service` on
the control node (192.0.2.10), **127.0.0.1:3121**, fronted by the nginx vhost
**collector.example** (`:80` → 301 https, `:443` TLS → proxy_pass).

Handoff: `docs/handoff/the upstream proxy handoff` §15 (P4). Runbook:
`the ops runbook` §4x. Per-box dashboards (one per lane box,
`dash.py` on :80) are UNCHANGED by this package — same `logs.py`/`render.py`
data+render layer, extended backward-compatibly (engine column/filter,
`lanes_html` header strip; per-box calls never pass the new kwargs).

## Architecture

```
the control node (this node)                                lane boxes (UNTOUCHED)
┌─────────────────────────────────────────┐         ┌──────────────────────┐
│ nginx :443 collector.example            │         │ .231 proxy  :11474   │
│   → proxy_pass 127.0.0.1:3121           │  ssh    │   /var/log/   │
│ collect.py (User=user, :3121)        │ ──read──│   llm-proxy/         │
│   merge.py: 2× LaneTail (RAM rings,     │ only    │   .234 proxy  :11490 │
│   2 s poll, ControlMaster sockets in    │         │   (same log layout)  │
│   /run/coreme-llm-collect-dash)         │         └──────────────────────┘
│   + render.py / logs.py (shared layer)  │
└─────────────────────────────────────────┘
```

- **Read-only, twice over**: the lane boxes are never written to (every remote
  command is `stat`/`tail`/`cat`/`grep`/`zcat`; BatchMode, pinned host keys,
  key `~/.ssh/id_ed25519_aiops` — never copied anywhere); this node keeps NO
  durable copy (records live in bounded RAM rings — `COLLECT_RING_MAX`,
  default 20 000/lane — and die with the process; disk was 93 % when P4 was
  scoped). Deep history review stays on the boxes: per-box dash + jq recipes
  (runbook §4w).
- **Tail protocol**: one ssh call per lane per poll cycle; the remote command
  computes the box-local date, stats today's `requests-YYYYMMDD.jsonl` and
  tails from the last consumed byte offset (`CDASH <size> <path>` marker line
  + raw bytes). Rotation (size < offset, or date-stamped path change) resets
  and re-reads; trailing partial lines are carried; records dedup by `rid`.
  Startup seeds yesterday + today (gives the KPI prev-window deltas data).
- **Detail lookups** (`/r/<rid>`): ring first, then a bounded `grep -F` over
  ssh across the last 3 days (plain + `.gz`), newest first — same needle
  discipline as `logs.py::_stream_rid` (proxy writer = `json.dumps` defaults).
- **Live transport**: HTMX fragment polling. `/` renders the chrome shell with
  a `#live` region (`hx-get="/frag/requests?…" hx-trigger="every 2s"
  hx-swap="outerHTML"`). The server embeds a content hash (`since`) in the
  wrapper's URL; unchanged content → **204 No Content** (htmx 1.9.x skips the
  swap on 204 — it would swap EMPTY content on 304, so 204 is the no-swap
  signal here; a real `If-None-Match` → 304 is honoured for non-HTMX clients).
  Vendored **htmx 1.9.12** (`htmx.min.js`, 48 101 bytes, sha256
  `449317ade7881e949510db614991e195c3a099c4c791c24dacec55f9f4a2a452`, from
  unpkg `htmx.org@1.9.12/dist/htmx.min.js`), served open at `/htmx.min.js`.
- **Timestamps** are normalised to the DISPLAY timezone at render time
  (`DASH_DISPLAY_TZ`, default **Europe/Paris**) — the laneB box writes UTC-offset
  `ts`, lane A writes `+01:00`, and the merged view shows one clock. Records
  with `client_gone: true` (client stopped mid-stream) get a **⏹ stopped**
  chip; the People page picks "last seen" by parsed datetime, not string
  order (mixed offsets would otherwise rank wrong). Finish chips (**✓ done**
  green / **⛔ length (cap N)** / **⚙ tool_calls**) and compact KPI units
  (**45.3k / 1.23M**, exact number in the title hover) come from the shared
  render layer too. Health tiles label the lane component **"LLM proxy"** —
  never a bare "proxy" (Squid disambiguation, operator rule 2026-12-06).
- **Cache %** column: the engine's per-request cache hit. A genuine zero renders
  **0.0 %**; an em-dash means the engine did not report a per-request figure for that
  request (the vLLM lane cannot — see runbook §4w "Cache reporting"), hover the cell
  for the raw token counts or the explanation. The **Cached** KPI tile carries an
  *n/m reported* coverage sub while capture is partial across lanes.
- **Cache-hit rate (windowed)**: each poll cycle also scrapes the lane engine's
  `/metrics` passthrough (read-only, RAM-bounded series) → the health tiles carry
  **"cache hit (5m)"** per lane and healthz carries `cache_hit_window`; the Cached
  KPI sub shows the merged rate. Window = `COLLECT_CACHE_WINDOW_S` (default 300 s).
  Idle windows (no counter delta) show "—" — never a fabricated number. Flavors:
  vLLM `prefix_cache_{hits,queries}_total` deltas; SGLang `prompt_tokens` vs
  `uncached_prompt_tokens` histogram sums.
- **Auth**: same scrypt basic-auth pattern as the per-box dash (fail-closed;
  `/healthz` + `/htmx.min.js` open). Per-IP throttle 15 fails → 60 s, keyed on
  `X-Forwarded-For` (nginx front) falling back to the socket peer.
  Loopback bind only — nginx is the only way in.
- **Health tiles**: each lane's proxy `/healthz` is fetched DIRECTLY from the
  node (LAN, open endpoint) — no ssh for health. Header strip = one dot per
  lane.

## Files (repo `tools/dash/`)

| File | Role |
|---|---|
| `collect.py` | the service (routes, auth, HTMX fragment logic, lane threads) |
| `merge.py` | `LaneTail` (ssh/local tail) + `MergedStore` (query surface) |
| `logs.py`, `render.py` | SHARED with the per-box dash (extended: engine filter/column, `lanes_html`, `requests_content`, `aggregate_records`) |
| `htmx.min.js` | vendored library (provenance above) |
| `coreme-llm-collect-dash.service` | systemd unit (tracked copy) |
| `collect-dash.env.example` | env template (= deployed value set 2026-12-06) |
| `setup-auth.py` | credential generator (`--group user` on the node) |
| `test_collect.py` | 24-check local acceptance matrix (no ssh, no real lanes) |

## Deploy (node the control node)

```bash
# code
sudo mkdir -p /opt/coreme-llm-collect-dash
sudo cp /srv/llm-stack/tools/dash/{collect.py,merge.py,logs.py,render.py,htmx.min.js} \
      /opt/coreme-llm-collect-dash/
# config (no secrets in the env file — paths/hosts only)
sudo mkdir -p /etc/coreme-llm-collect-dash
sudo cp /srv/llm-stack/tools/dash/collect-dash.env.example \
      /etc/coreme-llm-collect-dash/collect-dash.env
sudo chown -R user:user /etc/coreme-llm-collect-dash
sudo chmod 600 /etc/coreme-llm-collect-dash/collect-dash.env
# credential (plaintext one-shot INITIAL-PASS 0600 root — read ON the machine,
# log in once, then shred; NEVER chat/repo/output)
sudo python3 /srv/llm-stack/tools/dash/setup-auth.py \
     --user dash --group user \
     --file /etc/coreme-llm-collect-dash/htpasswd \
     --plain-out /etc/coreme-llm-collect-dash/INITIAL-PASS
# unit
sudo cp /srv/llm-stack/tools/dash/coreme-llm-collect-dash.service \
      /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now coreme-llm-collect-dash.service
```

TLS + vhost + DNS + Kuma: runbook `the ops runbook` §4x (cert cycle per
`uptime-kuma.md` §2; vhost repo copy `the collector vhost conf`).

## Ops

- **Status**: `systemctl status coreme-llm-collect-dash` · journal:
  `journalctl -u coreme-llm-collect-dash -f` (lane seed/refresh errors only).
- **Liveness**: `curl -s http://127.0.0.1:3121/healthz` → per-lane
  `{records, last_record_ts, ssh_ok, proxy_ok, refreshes, errors}`.
- **Auth rotation**: `setup-auth.py --force` (same args) → `systemctl restart`
  (or SIGHUP reloads the hash without dropping connections).
- **Add a lane** (e.g. .233 when it returns): add `COLLECT_LANE_3_*` to the
  env file → restart. The code is lane-count agnostic (1..6).
- **Tune**: `COLLECT_POLL_S` (ssh cadence), `COLLECT_RING_MAX` (RAM depth),
  `COLLECT_PAGE_SIZE`. Memory guard: `MemoryMax=384M`.
- **Rollback**: `sudo systemctl disable --now coreme-llm-collect-dash` +
  remove the vhost symlink + `nginx -t && systemctl reload nginx`. ZERO lane
  impact (the service is a pure consumer; nothing else depends on it).

## Known limits (by design)

- RAM depth only — the merged view covers roughly the seeded window
  (yesterday + today, capped per lane); 7d/30d/365d range buttons show what
  the rings hold. Full history = per-box dash / jq on the boxes.
- No bodies in the rings — detail bodies are fetched on demand over ssh
  (bounded grep); a body older than 3 days or purged (30-day retention)
  shows "no content available".
- One ssh ControlMaster socket per lane box; a box reboot shows up as
  `ssh_ok: false` + error text until sshd returns (host-key prompts are
  impossible: BatchMode + StrictHostKeyChecking=yes).

## Test matrix (37/37, 2026-12-06)

`python3 tools/dash/test_collect.py` — synthetic two-box fixture,
LOCAL mode (no ssh), starts collect.py on :21481:
C1 healthz open/both lanes · C2 401+realm · C3 merged page (both engine
labels, Engine column, htmx live region) · C4 engine filter · C5 owner filter
· C6 XSS escaped · C7 fragment 200+ETag → 204 same-`since` · C8 If-None-Match
→ 304 · C9 live tail picks up an appended record · C10 detail (gz body via
rid) · C11 json downloads · C12 unknown rid 404 · C13 people · C14 health
tiles · C15 throttle 429 · C16-C18 tail unit (marker/offset, dedup+carry,
rotation) · C19-C20 window+filter units · C21 htmx served open ·
**C22 display-TZ (UTC-offset record renders Paris) · C23 stopped chip ·
C24 health-tile clock · C25 finish chips (⛔ length (cap) + ✓ done) · C26 cache
genuine zero renders 0.0% · C31 windowed cache-rate math (both flavors, scrape
parsing, empty) · C32 health tile + healthz cache_hit_window (graceful without
samples)**.
Per-box regression: `test_dash.py` 40/40.
