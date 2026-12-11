# coreme-llm-dash — ops recipe (read-only audit dashboard)

**What:** stdlib-only HTTP dashboard for the laneA lane audit logs. Runs on the
lane box (.231) NEXT TO the proxy, reads `/var/log/llm-proxy/` directly
(local files — zero ssh, zero sync, zero writes). Design + decisions:
`docs/handoff/the upstream proxy handoff` (dashboard addendum).

**Views:** `/` requests table (filters/sorts/pagination/aggregates) · `/r/<rid>`
detail (metrics + Conversation/Raw JSON tabs, 1M-token-safe pagination) ·
`/people` owner cards + **key×IP cross-tab** (credential-sharing detector) +
rejects · `/health` tiles · `/healthz` open JSON (Kuma) · `/proxy-metrics`
raw engine metrics (auth required).

**Timestamps** are normalised to the DISPLAY timezone at render time
(`DASH_DISPLAY_TZ`, IANA name, default **Europe/Paris**) — audit records carry
the writing box's offset, so a lane box running UTC would otherwise show an
hour off. Records with `client_gone: true` (client stopped mid-stream; the
engine ran to completion) get a **⏹ stopped** chip + elapsed time on the
detail page. The Status column also badges the engine's finish:
**✓ done** (green) when the generation ran to its natural end
(`finish_reason=stop`), **⛔ length (N)** when it hit the requested
`max_tokens` cap, **⚙ tool_calls** when the model ended asking for a tool.
KPI tiles show compact units (**45.3k / 1.23M / 2.10G**; exact number in the
tile's `title` hover); below 10 000 the comma form stays. Health-page rings
say **"LLM proxy process"** — never a bare "proxy" (the fleet runs Squid
proxies; operator naming rule 2026-12-06). The **Cache %** column shows the
engine's per-request cache hit: a genuine zero renders **0.0 %**, an em-dash
means the engine reported no per-request figure (hover the cell for raw
tokens or the explanation); the **Cached** KPI carries an *n/m reported*
coverage sub while capture is partial across lanes (runbook §4w "Cache
reporting" for which lane reports what and why).

**Security posture:**
- Basic auth on every route except `/healthz` + `/style.css`. Credential =
  `user$salt$scrypt-hash` file (0640 root:lldash); plaintext exists only in
  `/etc/coreme-llm-dash/INITIAL-PASS` (0600 root) for the OPERATOR to read on
  the machine and shred — never in chat/repo/tool output.
- Refuses to start without a usable auth file (fail-closed). Per-IP throttle:
  15 failed auths → 60 s block.
- User `lldash` (system/nologin) — deliberately NOT `llmproxy`: physically
  cannot read the proxy's keys.json (0640 root:llmproxy).
- Port 80 via systemd `AmbientCapabilities=CAP_NET_BIND_SERVICE` — never root.
- Hardening: NoNewPrivileges, ProtectSystem=strict, ProtectHome, PrivateTmp,
  MemoryMax=256M / CPUWeight=10 (never competes with the GPU workload),
  NO IPAddressDeny (wedge trap).
- **Plain HTTP on the LAN** — fleet-accepted posture for internal tools (Kuma
  :3001, analyse-risque :3120). TLS upgrade path: issue a cert for a .231
  hostname (pfsense-sub-CA precedent) + put nginx/socat in front when it
  matters; the app itself needs no change.
- Read-only by construction: the process opens log files for reading only;
  no mkdir/write anywhere (journal + private tmp only).

## Files (repo `tools/dash/`)

| File | Role |
|---|---|
| `dash.py` | server: routing, auth, throttle, upstream fetches |
| `logs.py` | read-only data layer (daily JSONL + .gz, cached scans) |
| `render.py` | HTML/CSS (dark, zero-JS, html.escape everywhere) |
| `setup-auth.py` | credential generator (plaintext stays on the box) |
| `coreme-llm-dash.service` | systemd unit |
| `dash.env.example` | config (defaults are the .231 values) |
| `test_dash.py` | 40-test local acceptance matrix (synthetic data) |

## Install on .231 (T1 — exact commands in the handoff addendum)

```bash
sudo useradd -r -s /usr/sbin/nologin lldash
sudo install -d -m 0755 -o root -g root /opt/coreme-llm-dash
sudo install -d -m 0750 -o root -g lldash /etc/coreme-llm-dash
sudo install -m 0644 -o root -g root dash.py logs.py render.py setup-auth.py /opt/coreme-llm-dash/
sudo install -m 0644 -o root -g root coreme-llm-dash.service /etc/systemd/system/
sudo install -m 0600 -o root -g root dash.env.example /etc/coreme-llm-dash/dash.env
sudo systemctl daemon-reload
sudo /opt/coreme-llm-dash/setup-auth.py     # prints NO secret; plaintext -> INITIAL-PASS
sudo systemctl start coreme-llm-dash && sudo systemctl enable coreme-llm-dash
```
Operator: `ssh 192.0.2.231`, `sudo cat /etc/coreme-llm-dash/INITIAL-PASS`,
log in at `http://192.0.2.231/`, then `sudo shred -u /etc/coreme-llm-dash/INITIAL-PASS`.

## Ops

```bash
systemctl status|restart|reload coreme-llm-dash   # reload = SIGHUP: reread auth file
journalctl -u coreme-llm-dash -f                  # banner + errors only (quiet by design)
curl -s http://192.0.2.231/healthz                # open JSON liveness (Kuma target)
```
Port fallback if 80 is ever taken: set `DASH_PORT=11477` in dash.env + restart.
Rotation: `sudo /opt/coreme-llm-dash/setup-auth.py --force` + restart (or SIGHUP
via `systemctl reload` — dash.py rereads the auth file).

## Test

```bash
python3 tools/dash/test_dash.py   # 40/40 expected; synthetic data, local only
```
Matrix: open /healthz · 401+WWW-Authenticate · authed table · owner filter ·
detail metrics · conversation pagination (200-msg synthetic) · XSS escaping ·
gz previous-day body · attachment downloads · unknown-rid 404 · people
cross-tab · graceful health with lane down · brute-force throttle · theme
checks (inline CSS, light mode, KPI deltas, range control, chips, token
columns) · **display-TZ: UTC-offset record renders in Paris time + date-prefix
logic · stopped chip + detail elapsed · people "last seen" chronological max
across mixed UTC offsets · finish chips (✓ done / ⛔ length (cap) row + detail / ⚙
tool_calls) · fmt_big units + KPI title attribute · cache 0-vs-missing + coverage
sub · cache_note tooltip (concurrent windows)**.

## laneB instance (step ⑧)

Same code on .234 with its own `dash.env` (DASH_PORT, DASH_LOG_DIR=/var/log/
coreme-llm-proxy, DASH_PROXY_* → .234's proxy/engine ports) + its own
`lldash` user + credential. One dashboard per lane box; no central aggregation
(until/unless it's wanted).
