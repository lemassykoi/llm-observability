# LLM observability proxy — ops recipe

**What:** stdlib-only auth + audit reverse-proxy for the the production vLLM/SGLang lanes.
Per-identity Bearer keys (sha256 table), engine-key swap upstream, dual JSONL
audit log (metadata always + gzipped bodies), `/healthz` + `/metrics` passthrough.
**Full design + decisions:** `docs/handoff/the upstream proxy handoff` (repo).
**Provenance:** adapted from laneA vllm-monitor (`proxy.py.pgpx1-orig`, md5
`5e7d4253…`) — streaming tee mechanics kept verbatim; see handoff §5 for the
keep/invert/replace/strip/add map.

## Files (repo: `tools/`)

| File | Role |
|---|---|
| `proxy.py` | the proxy (lean core) |
| `keys.py` | key-table CLI (add/revoke/enable/purge/burn/verify/list/reload) |
| `coreme-llm-proxy.service` | systemd unit (User=llmproxy, Restart=always, hardening; NO IPAddressDeny — wedge trap) |
| `proxy.env.example` | config surface template |
| `stub-engine.py` | fake engine for tests (key enforcement, strict model, split-boundary SSE, `--stream-delay` for abort tests) |
| `test_proxy.py` | 20-test acceptance matrix (runs locally, no customer systems) |
| `stop-drill.py` | ops drill: abort a streaming request mid-generation (proves `client_gone`; key read in-process — never argv/output) |
| `tail-gone.py` | ops reader: newest `client_gone` records from today's log (read-only; run on the box) |
| `purge-flood-20261206.py` | one-shot (ARCHIVED): the .234 llm-visuals flood purge — predicate + quiescent byte-verbatim rewrite recipe (handoff §15) |
| `gen-engine-key.sh` | engine-key generator (never prints; 0640 root:llmproxy; refuses overwrite without `--force`) |

## Deployment layout on the box (.231 = laneA; laneB .234 reuses the pattern — handoff step ⑧)

```
/opt/coreme-llm-proxy/proxy.py        0644 root:root   (code; ProtectHome=true keeps it out of /home)
/etc/coreme-llm-proxy/proxy.env       0600 root:root   (systemd EnvironmentFile)
/etc/coreme-llm-proxy/engine.env      0640 root:llmproxy  (VLLM_API_KEY=… — read by serve script AND proxy)
/etc/coreme-llm-proxy/keys.json       0640 root:llmproxy  (the key table)
/etc/coreme-llm-proxy/issued/         0700 root          (one-shot plaintext, burned after distribution)
/var/log/llm-proxy/            0755 llmproxy:llmproxy
user llmproxy (system, nologin)
```

## Install (T1 — exact commands, operator confirms)

```bash
# on the box, as root (sudo):
useradd -r -s /usr/sbin/nologin llmproxy 2>/dev/null || true
install -d -m 0755 -o root    -g root    /opt/coreme-llm-proxy
install -d -m 0750 -o root    -g llmproxy /etc/coreme-llm-proxy
install -d -m 0700 -o root    -g root    /etc/coreme-llm-proxy/issued
install -d -m 0755 -o llmproxy -g llmproxy /var/log/llm-proxy
install -m 0644 -o root -g root /path/repo/tools/proxy.py /opt/coreme-llm-proxy/proxy.py
install -m 0600 -o root -g root /path/repo/tools/proxy.env.example /etc/coreme-llm-proxy/proxy.env
install -m 0644 -o root -g root /path/repo/tools/coreme-llm-proxy.service /etc/systemd/system/
# engine key — generated ONCE, never printed, never in git:
python3 -c 'import secrets; open("/etc/coreme-llm-proxy/engine.env","w").write("VLLM_API_KEY=sk-engine-"+secrets.token_urlsafe(32)+"\n")'
chmod 0640 /etc/coreme-llm-proxy/engine.env && chown root:llmproxy /etc/coreme-llm-proxy/engine.env
# keys table starts empty; first keys via keys.py (below)
systemctl daemon-reload
```

## Ops

```bash
systemctl start|stop|restart|status coreme-llm-proxy
systemctl reload coreme-llm-proxy        # = SIGHUP: reread keys.json, no dropped connections
journalctl -u coreme-llm-proxy -f        # banner, auth rejects, 502s, housekeeping, log errors
curl -s http://127.0.0.1:11474/healthz   # {"ok":true,"upstream_ok":true,...} — 503 when engine down
```

## Key management

```bash
keys.py list                              # key_id/owner/hosts/enabled/… (never secrets)
keys.py add <owner> --hosts a,b           # generates; plaintext -> issued/<key_id>.key (0600)
keys.py burn <key_id>                     # delete the issued plaintext AFTER distribution
keys.py revoke|enable|purge <key_id>      # lifecycle (purge refuses while issued file exists)
keys.py verify                            # bearer on STDIN -> key_id or NO-MATCH (never echoes)
```
Distribution = blind-pipe to the client's key file (0600), e.g. for an opencode client:
```bash
ssh <box> 'sudo install -d -m 0700 -o <user> -g <group> /home/<user>/.config/opencode/keys'
ssh <box> "sudo tee /home/<user>/.config/opencode/keys/<lane> >/dev/null" < /etc/coreme-llm-proxy/issued/<key_id>.key
ssh <box> "sudo chown <user>:<group> /home/<user>/.config/opencode/keys/<lane> && sudo chmod 600 /home/<user>/.config/opencode/keys/<lane>"
```
**Never print a key; never put one in chat/git/shell history.** Rotation = add → distribute →
revoke old → (client updated) → purge. One key per identity is valid on EVERY lane once the
sha256 row is installed on each box (handoff step ⑧).

## Cutover + rollback (handoff §9 step ⑤ / §11 — summarized)

```bash
sudo systemctl stop lane-a-engine
sudo systemctl start lane-a-engine          # ~4 min boot; poll: docker logs lane-a-engine 2>&1 | grep -c "fired up and ready to roll"
sudo systemctl start coreme-llm-proxy
# rollback (no client change ever needed — keyless engine ignores bearers):
sudo systemctl stop coreme-llm-proxy && sudo systemctl stop lane-a-engine
```

## Audit review (on the box)

```bash
L=/var/log/llm-proxy; D=$(date +%Y%m%d)
jq -r '.key_id' $L/requests-$D.jsonl | sort | uniq -c | sort -rn        # top talkers
jq 'select(.auth != "ok")' $L/requests-$D.jsonl                        # rejects (missed clients)
jq 'select(.client_gone)' $L/requests-$D.jsonl                        # STOPPED requests (below)
jq -s 'map(.usage.prompt_tokens // 0) | add' $L/requests-$D.jsonl      # prompt tokens/day
zgrep -h '"rid":"obs-XXXX"' $L/bodies-*.jsonl.gz | jq .                # full replay of one request
```
Bodies are plain `.jsonl` during the day, gzipped by the housekeeping thread the next day
(`zgrep` handles both). Retention: bodies 30 d, metadata 365 d; disk guard journals below 20 % free.

**Stopped requests** — `client_gone: true` + `client_gone_s: <seconds into the request>` land on
the metadata record when the CLIENT disconnects mid-stream (opencode esc/abort, browser close).
Semantics: the proxy keeps draining the engine by design (client-gone safe), so `state` stays
`completed` and usage/tokens are REAL — the flag means "the response was cut short for the
client", not "the engine failed". The record is written when the generation completes (seconds
after the stop). Non-streaming aborts are best-effort (a single write can land in the socket
buffer before the RST arrives); inference clients stream, so the streaming path is the real one.

**Capped responses** — `max_tokens` on the metadata record = the completion cap the client
requested (OpenAI's newer `max_completion_tokens` name is captured under the same field;
absent/None = no cap requested). Combined with `finish_reason: "length"` it tells you the
generation hit the cap (truncated answer); `"stop"` = natural end, `"tool_calls"` = model
asked for a tool. Dash chips: `⛔ length (800)` + `⚙ tool_calls` in the Status column.
Review recipe: `jq 'select(.finish_reason=="length") | [.owner, .max_tokens,
.usage.completion_tokens]' $L/requests-$D.jsonl` — who runs into caps and at what value.

**Cache attribution (vLLM lane, `LP_METRICS_SAMPLE=1`)** — the engine reports no
per-request cache hits in the usage, but `vllm:prefix_cache_{hits,queries}_total` are
cumulative counters on its `/metrics`. At finalize the proxy **synchronously** re-reads
them (after the response is delivered — never on the client path) and attributes the
delta vs the previous finalize anchor to the request — only when its window was CLEAN
(no other capture request started/finished inside it; the proxy knows the in-flight
set). Overlapping windows consume the delta unattributed and stamp
`cache_note: "concurrent requests — cache hit not attributable"`, so the dash shows an
honest dash instead of a mis-attributed number. Engine-reported `cached_tokens` always
win. A one-shot baseline thread seeds the first anchor at startup. Background sampling
was the first design and was **removed**: its last sample can predecead a fast
request's own increment (race found 2026-12-06 with instant stub responses — silent
drop). SGLang lanes don't need this (`--enable-cache-report` puts the truth in the
usage); leave the flag off there. Review: `jq 'select(.usage.cached_tokens != null) |
[.ts, .owner, .usage.cached_tokens, .usage.prompt_tokens]' $L/requests-$D.jsonl`.

## Agent recipes (find + parse the logs, unassisted)

The logs live **on the lane boxes** (never on the control node — its disk was 93 % when P4 was
scoped; the collector keeps zero durable copy by design):

```
/var/log/llm-proxy/requests-YYYYMMDD.jsonl    # metadata, one JSON per line, always
/var/log/llm-proxy/bodies-YYYYMMDD.jsonl[.gz] # captured bodies (30 d retention; gz next day)
```

World-readable on the box (proven by `lldash` and the collector's ssh tail). Schema =
handoff `the upstream proxy handoff` §7 (+ `client_gone`/`client_gone_s`/`max_tokens`,
2026-12-06). **jq exists on .231, NOT on .234** — the portable recipe is python3 stdlib:

```bash
D=$(date +%Y%m%d); F=/var/log/llm-proxy/requests-$D.jsonl
# top talkers today:
python3 -c "import json,collections; c=collections.Counter((json.loads(l).get('owner'),json.loads(l).get('key_id')) for l in open('$F') if l.strip()); [print(n,k) for k,n in c.most_common(10)]"
# rejects (missed clients / probes):
python3 -c "import json; [print(json.loads(l)['ts'],json.loads(l)['auth'],json.loads(l)['client_ip'],json.loads(l)['path']) for l in open('$F') if l.strip() and json.loads(l).get('state')=='rejected']"
# who ran into the token cap, at what value:
python3 -c "import json; [print(json.loads(l)['owner'],json.loads(l).get('max_tokens'),json.loads(l)['usage']['completion_tokens']) for l in open('$F') if l.strip() and json.loads(l).get('finish_reason')=='length']"
# stopped requests (client aborted mid-stream):
python3 -c "import json; [print(json.loads(l)['ts'],json.loads(l)['owner'],json.loads(l).get('client_gone_s')) for l in open('$F') if l.strip() and json.loads(l).get('client_gone')]"
```

(Machine-readable shortcuts, no auth: per-box `http://192.0.2.231/healthz` and
`http://192.0.2.234:11490/healthz`; collector `http://127.0.0.1:3121/healthz` from the
node. Repo tools: `tail-gone.py`, `stop-drill.py`, `purge-flood-20261206.py` — the last
one is the archived pattern for audited log surgery: backup → dry-run count gate →
quiescent byte-verbatim rewrite.)

## Tests

```bash
python3 tools/test_proxy.py     # 20/20 expected; local stub, no customer systems
```
Matrix: auth 200/401/403 + reject records · non-stream + stream records complete (usage
reasoning/cached split, TTFT, finish) · SSE reassembly across split chunk boundaries ·
model passthrough · /healthz liveness (200/503) · open /metrics + /v1/models · GET gate ·
body cap 413 + audit record · SIGHUP rotation · housekeeping gzip/purge · engine-key swap
(stub never sees the client key) + XFF · engine field · **client abort mid-stream →
client_gone + drained usage/body; clean stream → no field; requested max_tokens recorded;
  cache-report usage shape captured (T18) · **cache attribution (T19a/b: sequential
  clean windows attribute; overlapping windows stamp cache_note)**
(both OpenAI parameter names)**. Real-engine parity gate =
`sse-probe.py` at cutover (handoff §10.2) — the stub proves mechanics, the live lane
proves parity.
