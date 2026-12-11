#!/usr/bin/env python3
"""render.py — HTML rendering for the coreme-llm-dash dashboard.

Dark-theme, server-rendered HTML (stdlib only, zero JS required — native
<details> for collapsibles, GET forms for filters). EVERY interpolated value
goes through html.escape(): rendered content is untrusted user prompt/response
material (XSS discipline). Owner colors are deterministic hues from the owner
string (same identity = same color across all views).
"""
from __future__ import annotations
import datetime
import hashlib
import html
import json
import os
import urllib.parse
import zoneinfo

ENGINE_LABEL = os.environ.get("DASH_ENGINE_LABEL", "")

# Display timezone for every human-facing timestamp. Audit records carry the
# WRITING box's local offset (e.g. the laneB box runs UTC -> "+00:00" records
# next to the lane A box's "+01:00"), so raw rendering shows lanes at different
# clocks. Everything is normalised here, at render time, past records included.
# Override per service with DASH_DISPLAY_TZ=<IANA name>; unresolved zone
# (no tzdata) falls back to the serving machine's local time.
try:
    DISPLAY_TZ = zoneinfo.ZoneInfo(os.environ.get("DASH_DISPLAY_TZ", "Europe/Paris"))
except Exception:
    DISPLAY_TZ = None

E = lambda s: html.escape("" if s is None else str(s), quote=True)


def _display(dt):
    """Aware datetime -> display TZ (system-local when DISPLAY_TZ unresolved)."""
    return dt.astimezone(DISPLAY_TZ) if DISPLAY_TZ else dt.astimezone()


def fmt_clock(ts):
    """'HH:MM:SS' in the display TZ from an ISO ts; '—' when unparseable."""
    dt = _ts_parts(ts)
    return _display(dt).strftime("%H:%M:%S") if dt else "—"


def fmt_big(n):
    """Compact KPI-tile numbers: 9,999 / 45.3k / 1.23M / 2.10G.

    Below 10 000 the exact comma form stays (more readable); the tile keeps
    the full number in its title attribute for hover."""
    try:
        n = int(n)
    except (TypeError, ValueError):
        return "—"
    a = abs(n)
    if a >= 1_000_000_000:
        return f"{n / 1_000_000_000:.2f}G"
    if a >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if a >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"

CSS = """
:root{
--bg:#0a0e14;--panel:#12161f;--panel2:#1a202c;--border:#242c3a;--border2:#2e3848;
--fg:#e8edf4;--mut:#94a3b8;--dim:#64748b;
--acc:#6ea8fe;--acc-bg:rgba(110,168,254,.13);
--ok:#4ade80;--ok-bg:rgba(74,222,128,.13);
--bad:#f87171;--bad-bg:rgba(248,113,113,.13);
--warn:#fbbf24;--warn-bg:rgba(251,191,36,.13);
--r:10px;--rs:6px;
--shadow:0 1px 2px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.22);
color-scheme:dark}
@media (prefers-color-scheme:light){:root{
--bg:#f6f8fa;--panel:#ffffff;--panel2:#eef2f6;--border:#d1d9e0;--border2:#c3ccd6;
--fg:#1f2328;--mut:#57606a;--dim:#8b949e;
--acc:#0969da;--acc-bg:rgba(9,105,218,.1);
--ok:#1a7f37;--ok-bg:rgba(26,127,55,.1);
--bad:#cf222e;--bad-bg:rgba(207,34,46,.1);
--warn:#9a6700;--warn-bg:rgba(154,103,0,.1);
--shadow:0 1px 2px rgba(31,35,40,.07),0 8px 24px rgba(31,35,40,.07);
color-scheme:light}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);
font:13.5px/1.5 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;-webkit-font-smoothing:antialiased}
::selection{background:var(--acc-bg)}
a{color:var(--acc);text-decoration:none}
a:hover{text-decoration:underline}
:focus-visible{outline:2px solid var(--acc);outline-offset:2px;border-radius:4px}
::-webkit-scrollbar{width:10px;height:10px}
::-webkit-scrollbar-thumb{background:var(--border);border-radius:5px;border:2px solid var(--bg)}
::-webkit-scrollbar-track{background:transparent}
header{position:sticky;top:0;z-index:10;display:flex;align-items:center;gap:16px;
padding:10px 20px;background:color-mix(in srgb,var(--panel) 86%,transparent);
backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid var(--border)}
.brand{display:flex;align-items:center;gap:9px;font-weight:650;font-size:14px;letter-spacing:.2px}
.gem{width:9px;height:9px;border-radius:2.5px;background:var(--acc);transform:rotate(45deg);
box-shadow:0 0 12px var(--acc)}
header nav{display:flex;gap:4px}
header nav a{padding:5px 12px;border-radius:var(--rs);color:var(--mut);font-weight:550;font-size:13px}
header nav a:hover{color:var(--fg);background:var(--panel2);text-decoration:none}
header nav a.active{color:var(--fg);background:var(--acc-bg)}
.hspace{flex:1}
.hstat{display:flex;align-items:center;gap:8px;font-size:12px;color:var(--mut)}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%}
.dot.ok{background:var(--ok);box-shadow:0 0 8px var(--ok)}
.dot.bad{background:var(--bad);box-shadow:0 0 8px var(--bad)}
main{padding:4px 20px 48px;max-width:1860px;margin:0 auto}
h1{font-size:17px;margin:18px 0 6px;letter-spacing:-.01em}
h2{font-size:14px;margin:22px 0 10px}
.small{font-size:11.5px;color:var(--dim)}
.sub{font-size:11px;color:var(--dim)}
.back{font-size:12.5px}
.note{background:var(--warn-bg);border:1px solid color-mix(in srgb,var(--warn) 40%,transparent);
border-radius:var(--r);padding:9px 13px;margin:10px 0;color:var(--warn);font-size:13px}
.err{background:var(--bad-bg);border:1px solid color-mix(in srgb,var(--bad) 40%,transparent);
border-radius:var(--r);padding:10px 14px;margin:10px 0;color:var(--bad)}
.fpanel{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
padding:12px 14px;margin:16px 0 12px;display:flex;flex-wrap:wrap;gap:10px;align-items:flex-end;
box-shadow:var(--shadow)}
.seg{display:flex;border:1px solid var(--border);border-radius:var(--rs);overflow:hidden;background:var(--bg)}
.seg a{padding:5px 12px;font-size:12.5px;color:var(--mut);border-right:1px solid var(--border)}
.seg a:last-child{border-right:0}
.seg a:hover{color:var(--fg);text-decoration:none}
.seg a.on{background:var(--acc-bg);color:var(--acc);font-weight:600}
/* greyed-out unsupported range option (info tip carries the reason) */
.seg .off{padding:5px 12px;font-size:12.5px;color:var(--dim);opacity:.55;
cursor:not-allowed;border-right:1px solid var(--border)}
.seg .off:last-child{border-right:0}
.fpanel label{display:flex;flex-direction:column;gap:4px;font-size:10.5px;text-transform:uppercase;
letter-spacing:.06em;color:var(--dim)}
.fpanel select,.fpanel input{background:var(--bg);color:var(--fg);border:1px solid var(--border);
border-radius:var(--rs);padding:6px 9px;font-size:13px;min-width:108px}
.fpanel select:focus,.fpanel input:focus{border-color:var(--acc);outline:none}
.fpanel button{background:var(--acc);color:var(--bg);border:0;border-radius:var(--rs);
padding:7px 16px;font-weight:650;font-size:13px;cursor:pointer}
.fpanel button:hover{filter:brightness(1.12)}
.chips{display:flex;gap:6px;flex-wrap:wrap;margin:0 0 10px}
.chips a{font-size:11.5px;padding:2px 10px;border-radius:999px;background:var(--acc-bg);
color:var(--acc);border:1px solid transparent}
.chips a:hover{border-color:var(--acc);text-decoration:none}
.chips .x{margin-left:5px;opacity:.65}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(148px,1fr));gap:10px;margin:14px 0}
.kpi{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
padding:10px 14px;box-shadow:var(--shadow)}
.kpi .lab{font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--dim)}
.kpi .val{font-size:21px;font-weight:650;font-variant-numeric:tabular-nums;letter-spacing:-.02em}
.kpi .delta{font-size:11.5px;font-variant-numeric:tabular-nums;color:var(--dim)}
.delta.up{color:var(--ok)}.delta.down{color:var(--mut)}.delta.new{color:var(--acc)}
.kpi.alert{border-color:color-mix(in srgb,var(--bad) 45%,transparent)}
.kpi.alert .val{color:var(--bad)}
.wrapx{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
overflow:auto;box-shadow:var(--shadow)}
table{border-collapse:separate;border-spacing:0;width:100%}
th{position:sticky;top:0;z-index:2;background:color-mix(in srgb,var(--panel) 92%,transparent);
backdrop-filter:blur(8px);font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;
color:var(--dim);text-align:left;padding:9px 12px;border-bottom:1px solid var(--border);font-weight:600}
td{padding:7px 12px;border-bottom:1px solid var(--border);font-size:13px;vertical-align:top}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover td{background:var(--panel2)}
tr.reject td{background:color-mix(in srgb,var(--bad) 6%,transparent)}
tr.reject td:first-child{box-shadow:inset 3px 0 0 var(--bad)}
tr.errorrow td{background:color-mix(in srgb,var(--warn) 6%,transparent)}
tr.errorrow td:first-child{box-shadow:inset 3px 0 0 var(--warn)}
.num{text-align:right;font-variant-numeric:tabular-nums}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12px}
.nw{white-space:nowrap}
.pill{display:inline-flex;align-items:center;gap:6px;padding:1px 9px;border-radius:999px;
font-size:11.5px;font-weight:600;border:1px solid var(--border2);background:var(--panel2);
color:var(--mut);white-space:nowrap}
.pill .dot{width:6px;height:6px;box-shadow:none;background:var(--dim)}
.pill.ok{color:var(--ok);background:var(--ok-bg);border-color:transparent}
.pill.ok .dot{background:var(--ok)}
.pill.bad{color:var(--bad);background:var(--bad-bg);border-color:transparent}
.pill.bad .dot{background:var(--bad)}
.pill.warn{color:var(--warn);background:var(--warn-bg);border-color:transparent}
.pill.warn .dot{background:var(--warn)}
.who{display:inline-flex;align-items:center;gap:7px;font-weight:600;font-size:12.5px;white-space:nowrap}
.who .sw{width:8px;height:8px;border-radius:2.5px;flex:none}
.ep{color:var(--mut);font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px}
.badge{font-size:10px;padding:0 6px;border-radius:999px;border:1px solid var(--border2);
color:var(--dim);margin-left:5px;vertical-align:1px}
.view{padding:2px 10px;border-radius:999px;border:1px solid var(--border);font-size:11.5px;color:var(--mut)}
tr:hover .view{color:var(--acc);border-color:var(--acc)}
.cards{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:12px;margin:14px 0}
.card{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
padding:12px 14px;box-shadow:var(--shadow)}
.card h3{margin:0 0 8px;font-size:13px;display:flex;align-items:center;gap:8px}
.card .kv{display:flex;justify-content:space-between;gap:8px;font-size:12.5px;padding:2px 0}
.card .kv span:first-child{color:var(--mut)}
.share{height:5px;border-radius:3px;background:var(--panel2);margin:9px 0 3px;overflow:hidden}
.share i{display:block;height:100%;border-radius:3px}
.bar{display:inline-block;height:5px;border-radius:3px;background:var(--acc);vertical-align:middle;min-width:2px}
.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(118px,1fr));gap:10px;margin:14px 0}
.metric{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);padding:9px 13px}
.metric .lab{font-size:10px;text-transform:uppercase;letter-spacing:.07em;color:var(--dim)}
.metric .val{font-size:17px;font-weight:650;font-variant-numeric:tabular-nums}
.metric.hl .val{color:var(--acc)}
/* lab: health comparison matrix — categories aligned as rows, lanes as columns */
.hmatrix th{text-align:center}
.hmatrix td{text-align:center;vertical-align:middle}
.hmatrix td:first-child{text-align:left;color:var(--mut);font-weight:550;white-space:nowrap}
.hmatrix .ring{display:inline-block;padding:6px 20px;margin:0 auto;box-shadow:none}
.hmatrix .ring .c{width:34px;height:34px;font-size:10px;margin:0 auto}
/* lab: Stats tab — server-rendered daily chart + collapsible user sessions */
.chart{width:100%;height:auto;display:block}
.chart .grid{stroke:var(--border)}
.chart .line{stroke:var(--acc);fill:none;stroke-width:2}
.chart circle{fill:var(--acc);stroke:var(--panel);stroke-width:1}
.chart circle:hover{fill:var(--ok)}
.chart text{fill:var(--dim);font-size:9.5px}
details summary .who{margin-right:6px}
details>div{margin-top:8px}
.tabs{display:flex;gap:6px;margin:16px 0 0}
.tabs a{padding:6px 14px;border-radius:var(--rs) var(--rs) 0 0;border:1px solid var(--border);
border-bottom:0;background:var(--panel2);color:var(--mut);font-size:12.5px}
.tabs a:hover{text-decoration:none;color:var(--fg)}
.tabs a.active{background:var(--panel);color:var(--fg);font-weight:600}
.panel{background:var(--panel);border:1px solid var(--border);border-radius:0 var(--r) var(--r) var(--r);
padding:16px}
.msg{border:1px solid var(--border);border-left-width:3px;border-radius:var(--r);
padding:10px 14px;margin:8px 0;background:var(--bg)}
.msg.user{border-left-color:var(--acc)}
.msg.assistant{border-left-color:var(--ok)}
.msg.system{border-left-color:var(--warn)}
.msg.tool{border-left-color:var(--border2)}
.role{font-size:10.5px;font-weight:700;text-transform:uppercase;letter-spacing:.08em;
margin-bottom:5px;display:flex;gap:8px;align-items:center}
.role.user{color:var(--acc)}.role.assistant{color:var(--ok)}
.role.system{color:var(--warn)}.role.tool{color:var(--dim)}
.pre{white-space:pre-wrap;word-break:break-word;
font-family:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;font-size:12.5px;margin:0}
.think{border-left:3px solid var(--border2);background:var(--panel2);
border-radius:0 var(--rs) var(--rs) 0;padding:8px 12px;margin:6px 0;font-style:italic;color:var(--mut)}
details{margin:5px 0}
summary{cursor:pointer;color:var(--mut);font-size:12px;list-style:none;
display:flex;align-items:center;gap:7px}
summary::-webkit-details-marker{display:none}
summary::before{content:"";width:5px;height:5px;flex:none;
border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;
transform:rotate(-45deg);transition:transform .15s}
details[open]>summary::before{transform:rotate(45deg)}
.pager{display:flex;gap:8px;align-items:center;margin:14px 0;color:var(--mut);font-size:12px}
.pager a{padding:4px 12px;border-radius:999px;border:1px solid var(--border)}
.pager a:hover{border-color:var(--acc);text-decoration:none}
.pager .cur{padding:4px 12px;border-radius:999px;background:var(--acc-bg);color:var(--acc);font-weight:600}
.rings{display:grid;grid-template-columns:repeat(auto-fit,minmax(140px,1fr));gap:12px;margin:14px 0}
.ring{background:var(--panel);border:1px solid var(--border);border-radius:var(--r);
padding:14px;text-align:center;box-shadow:var(--shadow)}
.ring .c{width:46px;height:46px;border-radius:50%;margin:0 auto 8px;display:flex;
align-items:center;justify-content:center;font-weight:700;font-size:12px;
border:2px solid var(--ok);color:var(--ok);
box-shadow:0 0 16px color-mix(in srgb,var(--ok) 30%,transparent)}
.ring.bad .c{border-color:var(--bad);color:var(--bad);
box-shadow:0 0 16px color-mix(in srgb,var(--bad) 30%,transparent)}
.ring .lab{font-size:11px;color:var(--mut)}
.sizebar{height:5px;border-radius:3px;background:var(--acc-bg);margin-top:3px}
.sizebar i{display:block;height:100%;background:var(--acc);border-radius:3px}
table.kv2 td{padding:3px 10px 3px 0;border:0;font-size:13px}
table.kv2 td:first-child{color:var(--mut);white-space:nowrap}
"""


def owner_color(owner):
    if not owner:
        return "#8b949e"
    h = int(hashlib.sha256(owner.encode()).hexdigest()[:8], 16) % 360
    return f"hsl({h} 55% 55%)"


def cache_color(pct):
    """Heat scale for the cache % cell — high hit rate = cool/green, low = red:
    >=80 green · 50-79 amber · 20-49 orange · <20 red. None (unreported) -> ''."""
    if pct is None:
        return ""
    if pct >= 80:
        return "var(--ok)"
    if pct >= 50:
        return "var(--warn)"
    if pct >= 20:
        return "#fb923c"
    return "var(--bad)"


def dur_color(secs):
    """Heat steps for the duration cell (operator tuning 2026-12-10):
    <60 s default · 60-119 s orange · >=120 s red."""
    if secs is None:
        return ""
    if secs >= 120:
        return "var(--bad)"
    if secs >= 60:
        return "#fb923c"
    return ""


def ttft_color(secs):
    """Heat steps for the TTFT cell (operator tuning 2026-12-10):
    <=15 s default · >15-30 s orange · >30 s red."""
    if secs is None:
        return ""
    if secs > 30:
        return "var(--bad)"
    if secs > 15:
        return "#fb923c"
    return ""


# Light per-engine tints (readability pass 2026-12-10): pastel text colours
# readable on the dark chrome, keyed off engine/name/model substrings.
ENGINE_TINTS = (("vllm", "#7dd3fc"), ("strata", "#c4b5fd"), ("flare", "#fde68a"))


def engine_tint(*texts):
    for t in texts:
        if not t:
            continue
        tl = str(t).lower()
        for key, color in ENGINE_TINTS:
            if key in tl:
                return color
    return ""


def decode_tps(r):
    """Per-request decode throughput (tokens/s) — readability pass 2026-12-10.

    completion_tokens / (wallclock_s - first_token_s): the engine's decode
    rate, comparable to lane-dash's live gen tok/s and to the bench suite.
    Returns (value_or_None, reason). Guards: non-stream records carry
    first_token_s == wallclock_s (the proxy can only observe first byte at
    completion — 317/317 verified on laneC 2026-12-10) so the denominator is
    0; same for den <= 0.05 s, client_gone (wallclock untrustworthy),
    missing/zero completion_tokens, missing TTFT (older records).
    """
    u = r.get("usage") or {}
    ct = u.get("completion_tokens")
    wl = r.get("wallclock_s")
    ft = r.get("first_token_s")
    if r.get("client_gone"):
        return None, "client disconnected mid-stream — wallclock not trustworthy"
    if not isinstance(ct, (int, float)) or ct <= 0:
        return None, "no completion tokens in this record"
    if not isinstance(wl, (int, float)):
        return None, "no wallclock in this record"
    if not isinstance(ft, (int, float)):
        return None, "no TTFT in this record"
    den = wl - ft
    if den <= 0.05:
        return None, ("decode window unobservable (first byte = completion on "
                      "non-stream responses; den = " + format(den, ".3f") + " s)")
    return ct / den, ""


def _status_chip(r):
    st = r.get("http_status")
    state = r.get("state")
    if state == "rejected":
        return f'<span class="pill bad"><span class="dot"></span>{E(st)} REJ</span>'
    if st is None:
        return '<span class="pill">—</span>'
    try:
        i = int(st)
    except (TypeError, ValueError):
        return '<span class="pill">—</span>'
    cls = "ok" if 200 <= i < 300 else ("warn" if i < 500 else "bad")
    if state == "error":
        cls = "bad" if i >= 500 else "warn"
    chip = f'<span class="pill {cls}"><span class="dot"></span>{E(st)}</span>'
    if r.get("client_gone"):
        # the client disconnected mid-stream; the engine ran to completion
        # (usage is real) — flag it so a stopped request is not read as clean
        chip += (' <span class="pill warn" title="client disconnected mid-stream; '
                 'generation ran to completion upstream">⏹ stopped</span>')
    fin = r.get("finish_reason") or ""
    if fin == "length":
        mt = r.get("max_tokens")
        cap = f" ({mt})" if isinstance(mt, int) else ""
        chip += (f' <span class="pill warn" title="finish_reason=length — generation '
                 f'hit the requested max_tokens cap{cap}">⛔ length{cap}</span>')
    elif fin.startswith("tool_call"):
        # the model ended by asking for a tool — distinct from a prose answer
        chip += (' <span class="pill" title="model ended requesting a tool call">'
                 '⚙ tool_calls</span>')
    elif fin == "stop":
        # the positive counterpart of ⛔ length: ran to its natural end
        chip += (' <span class="pill ok" title="generation completed naturally '
                 '(finish_reason=stop)">✓ done</span>')
    return chip


def _qs(d):
    return "&".join(f"{k}={urllib.parse.quote(str(v))}"
                    for k, v in d.items() if v not in (None, ""))


def _delta(cur, prv):
    if not prv:
        return '<span class="delta new">new</span>' if cur else ""
    p = (cur - prv) / prv * 100
    cls = "up" if p >= 0 else "down"
    return f'<span class="delta {cls}">{p:+.0f}% vs prev</span>'


def _endpoint(path):
    p = path or ""
    return (p.replace("/v1/chat/completions", "chat")
             .replace("/v1/completions", "completions")
             .replace("/v1/embeddings", "embeddings") or p or "—")


def _ts_parts(ts):
    """Parse an ISO audit ts and normalise it to the display TZ.

    Aware records (always, from the proxy) are converted; a naive ts is
    assumed to already be in the display TZ. Returns None when unparseable."""
    try:
        dt = datetime.datetime.fromisoformat(ts)
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=DISPLAY_TZ or datetime.datetime.now().astimezone().tzinfo)
    return _display(dt)


def chrome(title, active, content, health_ok=None, sub="", lanes_html=None, extra_head=""):
    stat = ""
    if lanes_html is not None:
        stat = lanes_html          # P4 merged view: per-lane status dots
    elif health_ok is not None:
        stat = (f'<span class="dot {"ok" if health_ok else "bad"}"></span>'
                f'<span>{"lane OK" if health_ok else "LANE DOWN"}</span>')
    navtab = lambda k, href, label: (f'<a href="{href}" '
                                     f'class="{"active" if active == k else ""}">{label}</a>')
    # 2026-12-07: per-engine monitor tabs (laneA/laneB) DROPPED — operator: the
    # project focuses on its core features (auth/audit/monitor of the lanes);
    # the monitor code stays in the repo (lab/monitor, lab/vllmmon,
    # lab/monitor_data.py) for a possible later revival.
    nav_html = (navtab("req", "/", "Requests") + navtab("people", "/people", "People &amp; IPs")
                + navtab("stats", "/stats", "Stats")
                + navtab("health", "/health", "Health"))
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{E(title)}</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'%3E%3Crect x='4.5' y='4.5' width='7' height='7' rx='1.5' transform='rotate(45 8 8)' fill='%236ea8fe'/%3E%3C/svg%3E">
<style>{CSS}</style>{extra_head}</head><body>
<header><span class="brand"><span class="gem"></span>LLM audit</span>
<nav>{nav_html}</nav>
<span class="hspace"></span><span class="hstat">{stat}</span></header>
<main>{content}</main></body></html>"""
# 2026-12-10: the header sub-label (ENGINE_LABEL · v0.1) was removed — it
# duplicated the per-lane status pills next to it. The `sub` chrome() param
# stays for caller compatibility but is no longer rendered.


def requests_content(store, recs, agg, filters, page, npages, owners, total_range, prev=None, showopen=False,
                     engines=None, engine_col=False, note365=False):
    """Inner HTML of the requests view (filters + chips + KPIs + table + pager),
    WITHOUT the chrome shell — the P4 collector-dash embeds this in its HTMX
    live region. requests_page() = this + chrome(), unchanged for per-box use."""
    f = filters
    # NOTE: the Time column shows HH:MM:SS only (fits 00:00:00, no wrapping);
    # the full date rides in the cell's title hover tip.

    def sel(name, options, cur):
        opts = "".join(f'<option value="{E(v)}"{" selected" if v == cur else ""}>{E(l)}</option>'
                       for v, l in options)
        return (f'<label>{E(name)}<select name="{E(name)}">{opts}</select></label>')

    cur_range = f.get("range", "today")
    # 365d is NOT supported yet (ring = 31-day seed window, not the year):
    # greyed out with an info tip instead of a silently-partial option.
    off_tip = ("not supported yet — the collector ring spans the 31-day seed "
               "window, not the year; full-year analytics need on-demand "
               "aggregation over the lane log files (future step)")
    seg = '<span class="seg">' + "".join(
        (f'<a href="/?{_qs({**f, "range": k, "page": ""})}" '
         f'class="{"on" if cur_range == k else ""}">{lab}</a>'
         if k != "365d" else f'<span class="off" title="{E(off_tip)}">{lab}</span>')
        for k, lab in (("today", "Today"), ("7d", "7d"), ("30d", "30d"),
                       ("365d", "365d"))) + '</span>'
    note365 = ('<div class="note">365d is not supported yet — showing the '
               'closest supported range (30d).</div>') if note365 else ""
    now_d = _display(datetime.datetime.now().astimezone())
    _rd = {"today": 1, "7d": 7, "30d": 30}.get(cur_range, 30)
    note_range = coverage_note(store,
                               now_d.date() - datetime.timedelta(days=_rd - 1),
                               now_d)

    chips = []
    for k in ("owner", "status", "auth", "model", "engine", "path", "ip", "q"):
        v = f.get(k)
        if v:
            rest = {kk: vv for kk, vv in f.items() if kk != k and vv}
            chips.append(f'<a href="/?{_qs({**rest, "page": ""})}">'
                         f'{E(k)}={E(v)}<span class="x">×</span></a>')
    chips_html = f'<div class="chips">{"".join(chips)}</div>' if chips else ""

    toggle = (f'<a class="pill" href="/?{_qs({**f, "showopen": "" if showopen else "1", "page": ""})}">'
              f'open records: {"shown" if showopen else "hidden"}</a>')

    filt = f"""<form method="get" action="/" class="fpanel">
{seg}
{toggle}
{sel("owner", [("","All owners")] + [(o, o) for o in owners], f.get("owner", ""))}
{sel("status", [("","All statuses"),("2xx","2xx OK"),("4xx","4xx auth/req"),("5xx","5xx error")], f.get("status", ""))}
{sel("auth", [("","All auth"),("ok","ok"),("no-key","no-key"),("bad-key","bad-key"),("disabled","disabled"),("expired","expired"),("open","open")], f.get("auth", ""))}
{sel("engine", [("","All engines")] + [(e, e) for e in (engines or [])], f.get("engine", "")) if engines is not None else ""}
<label>model<input name="model" value="{E(f.get("model", ""))}" size="12"></label>
<label>path contains<input name="path" value="{E(f.get("path", ""))}" size="10"></label>
<label>IP contains<input name="ip" value="{E(f.get("ip", ""))}" size="12"></label>
<label>rid / sess / vllm_id<input name="q" value="{E(f.get("q", ""))}" size="14"></label>
{sel("sort", [("ts","Newest first"),("tokens","Most tokens"),("dur","Slowest")], f.get("sort", "ts"))}
<input type="hidden" name="page" value="1">
<button type="submit">Apply</button></form>"""

    pct = round(agg["cached"] * 100 / agg["prompt"]) if agg["prompt"] else 0
    # cache-report coverage: how many requests in this window actually carry a
    # per-request cached_tokens figure (lanes/engines that don't report stay
    # honest "—" cells; the KPI says so instead of pretending a 0 total)
    rep = sum(1 for r in recs
              if (r.get("usage") or {}).get("cached_tokens") is not None)
    cached_inner = ""
    if agg["prompt"]:
        cached_inner = f"{pct}% of prompt"
        if recs and rep < len(recs):
            cached_inner += f" · {rep:,}/{len(recs):,} reported"
    cw_fn = getattr(store, "cache_window_totals", None)
    if cw_fn:
        try:
            cw = cw_fn()
        except Exception:
            cw = None
        if cw and cw.get("rate") is not None:
            bit = f"{cw['rate'] * 100:.1f}% cache hit"
            cached_inner = f"{cached_inner} · {bit}" if cached_inner else bit
    cached_sub = f'<div class="sub">{cached_inner}</div>' if cached_inner else ""
    tiles = [("Requests", agg["n"], prev and prev.get("n"), "", ""),
             ("Tokens in", agg["prompt"], prev and prev.get("prompt"), "", ""),
             ("Tokens out", agg["completion"], prev and prev.get("completion"), "", ""),
             ("Reasoning", agg["reasoning"], prev and prev.get("reasoning"), "", ""),
             ("Cached", agg["cached"], prev and prev.get("cached"), "", cached_sub),
             ("Rejected", agg["rejected"], prev and prev.get("rejected"),
              "alert" if agg["rejected"] else "", ""),
             ("Captured", agg["captured"], prev and prev.get("captured"), "", "")]
    kpis = '<div class="kpis">' + "".join(
        f'<div class="kpi{(" " + cls) if cls else ""}"><div class="lab">{lab}</div>'
        f'<div class="val" title="{val:,}">{fmt_big(val)}</div>{sub}{_delta(val, pv)}</div>'
        for lab, val, pv, cls, sub in tiles) + '</div>'

    rows = []
    for r in recs:
        dt = _ts_parts(r.get("ts"))
        # column stays 00:00:00-wide; the full date rides in the hover tip
        tstr = dt.strftime("%H:%M:%S") if dt else "—"
        ttitle = (dt.strftime("%Y-%m-%d %H:%M:%S ")
                  + (DISPLAY_TZ.key if DISPLAY_TZ else "local")) if dt else ""
        u = r.get("usage") or {}
        tin = ("—" if u.get("prompt_tokens") is None
               else f'{u.get("prompt_tokens") or 0:,}')
        tout = ("—" if u.get("completion_tokens") is None
                else f'{u.get("completion_tokens") or 0:,}')
        pc, rt = u.get("cached_tokens"), u.get("reasoning_tokens")
        pin, pout = u.get("prompt_tokens"), u.get("completion_tokens")
        cpct = None
        if pc is not None and pin:
            raw = pc * 100.0 / pin
            # clamp >100% (record anomaly — e.g. the 2026-12-08 laneA sampler
            # artifact cached=4224 of prompt=497) and keep the raw visible
            clamped = raw > 100.0
            cpct = min(raw, 100.0)
            cache_pct = f"{cpct:.1f}%" + (" ⚠" if clamped else "")
            cache_title = (f"{pc:,} of {pin:,} prompt tokens served from cache"
                           if pc else "0 tokens cached for this request")
            if clamped:
                cache_title = ("CLAMPED — record reports " + f"{pc:,}" + " cached of "
                               + f"{pin:,}" + " prompt tokens (>100%; upstream "
                               "attribution artifact). " + cache_title)
        else:
            cache_pct = "—"
            cache_title = (r.get("cache_note") or
                           "engine did not report per-request cache hits for "
                           "this request (lane reports aggregate only)")
        reason_pct = f"{rt * 100.0 / pout:.1f}%" if rt and pout else "—"
        badges = ""
        if r.get("stream"): badges += '<span class="badge">str</span>'
        if r.get("tools"): badges += '<span class="badge">tools</span>'
        rowcls = ""
        if r.get("state") == "rejected": rowcls = ' class="reject"'
        elif r.get("state") == "error": rowcls = ' class="errorrow"'
        if r.get("auth") == "open":
            ip = r.get("client_ip") or ""
            src = ("loopback" if ip == "127.0.0.1"
                   else ("node" if ip == "192.0.2.10" else "lan"))
            who = f'<span class="pill" title="{E(ip)}">{src}</span>'
        elif r.get("owner"):
            oc = owner_color(r.get("owner"))
            who = (f'<span class="who"><span class="sw" style="background:{oc}"></span>'
                   f'<span style="color:{oc}">{E(r.get("owner"))}</span></span>')
        else:
            who = '<span class="sub">—</span>'
        ft = r.get("first_token_s")
        ttft_s = "—" if ft is None else format(ft, ".3f") + "s"
        wl = r.get("wallclock_s")
        dur_s = "—" if wl is None else format(wl, ".1f") + "s"
        cache_style = f' style="color:{cache_color(cpct)}"' if cpct is not None else ""
        dur_style = f' style="color:{dur_color(wl)}"' if wl is not None else ""
        ttft_style = f' style="color:{ttft_color(ft)}"' if ft is not None else ""
        tint = engine_tint(r.get("engine"), r.get("model"))
        eng_style = f' style="color:{tint}"' if tint else ""
        tps, tps_why = decode_tps(r)
        tps_s = "—" if tps is None else format(tps, ".1f")
        tps_title = ("decode tokens/s = completion ÷ (wallclock − TTFT)"
                     if tps is not None else tps_why)
        rows.append(
            f'<tr{rowcls}><td class="mono nw" title="{E(ttitle)}">{E(tstr)}</td>'
            + (f'<td><span class="pill"{eng_style}>{E(r.get("engine") or "—")}</span></td>' if engine_col else "")
            + f'<td>{who}</td>'
            f'<td class="mono nw">{E(r.get("key_id") or "—")}</td>'
            f'<td class="nw"><span class="mono">{E(r.get("model") or "—")}</span></td>'
            f'<td><span class="ep">{E(_endpoint(r.get("path")))}</span>{badges}</td>'
            f'<td>{_status_chip(r)}</td>'
            f'<td class="num nw">{tin}</td>'
            f'<td class="num sub" title="{E(cache_title)}"{cache_style}>{cache_pct}</td>'
            f'<td class="num nw">{tout}</td>'
            f'<td class="num sub nw">{reason_pct}</td>'
            f'<td class="num nw"{ttft_style}>{ttft_s}</td>'
            f'<td class="num nw"{dur_style}>{dur_s}</td>'
            f'<td class="num nw" title="{E(tps_title)}">{tps_s}</td>'
            f'<td><span class="mono nw">{E(r.get("client_ip") or "—")}</span></td>'
            f'<td><a class="view" href="/r/{E(r.get("rid"))}">view</a></td></tr>')

    def q(**kw):
        merged = dict(f)
        merged.pop("page", None)
        merged.update(kw)
        return _qs(merged)

    pager_prev = f'<a href="/?{q(page=page - 1)}">« prev</a>' if page > 1 else ""
    pager_next = f'<a href="/?{q(page=page + 1)}">next »</a>' if page < npages else ""
    table = f"""<div class="wrapx"><table><thead><tr>
<th>Time</th>{("<th>Engine</th>" if engine_col else "")}<th>Who</th><th>Key</th><th>Model</th><th>Endpoint</th><th>Status</th>
<th class="num">In</th><th class="num" title="prompt tokens served from cache">Cache</th><th class="num">Out</th>
<th class="num" title="reasoning tokens, % of completion">Think</th><th class="num">TTFT</th><th class="num">Dur</th><th class="num" title="decode tokens/s = completion ÷ (wallclock − TTFT); — when unobservable (non-stream, client_gone, short window, old records)">TPS</th>
<th>IP</th><th></th></tr></thead><tbody>{''.join(rows)}</tbody></table></div>"""
    empty = "" if rows else '<div class="note">No records match the filters in this range.</div>'
    return (filt + chips_html + note365 + note_range + kpis + table + empty +
            f'<div class="pager">{pager_prev}<span class="cur">page {page} of {npages}</span>'
            f'{pager_next}<span class="sub">{len(rows)} rows'
            + (f' · {total_range:,} total in range (filters applied)'
               if total_range != agg["n"] else "") + '</span></div>')


def requests_page(store, recs, agg, filters, page, npages, owners, health_ok, total_range, prev=None, showopen=False,
                  engines=None, engine_col=False, lanes_html=None, note365=False):
    return chrome("requests", "req",
                  requests_content(store, recs, agg, filters, page, npages, owners,
                                   total_range, prev, showopen, engines, engine_col,
                                   note365),
                  health_ok, lanes_html=lanes_html)


def detail_page(meta, body, rid, tab, moff, clen, health_ok, lanes_html=None):
    if not meta:
        return chrome("not found", "req",
                      f'<div class="err">Unknown rid: {E(rid)}</div><p class="back"><a href="/">« back to requests</a></p>',
                      health_ok)
    dt = _ts_parts(meta.get("ts"))
    ts_full = dt.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3] if dt else meta.get("ts") or "—"
    oc = owner_color(meta.get("owner"))
    who = (f'<span class="chip" style="color:{oc};border-color:{oc}">{E(meta.get("owner"))}</span>'
           if meta.get("owner") else '<span class="chip mut">no identity</span>')
    u = meta.get("usage") or {}
    t = meta.get("timings") or {}
    auth = meta.get("auth")
    auth_chip = (f'<span class="pill {"bad" if auth not in ("ok", "open") else ""}">'
                 f'<span class="dot"></span>{E(auth)}'
                 + (f' — {E((meta.get("error") or {}).get("message", ""))}'
                    if meta.get("state") == "rejected" else "")
                 + '</span>')
    stopped = ""
    if meta.get("client_gone"):
        cgs = meta.get("client_gone_s")
        stopped = (' · <b style="color:var(--warn)">client stopped</b>'
                   + (f" after {format(cgs, '.1f')}s" if isinstance(cgs, (int, float)) else ""))
    fin_v = meta.get("finish_reason") or "—"
    if fin_v == "length" and isinstance(meta.get("max_tokens"), int):
        fin_v = f"length (cap {meta['max_tokens']})"
    tz_lab = E(DISPLAY_TZ.key.split("/")[-1]) if DISPLAY_TZ else "local"
    metrics = f"""<div class="metrics">
<div class="metric"><div class="lab">Status</div><div class="val">{_status_chip(meta)}</div></div>
<div class="metric"><div class="lab">Auth</div><div class="val" style="font-size:13px">{auth_chip}</div></div>
<div class="metric hl"><div class="lab">TTFT</div><div class="val">{("—" if meta.get("first_token_s") is None else format(meta.get("first_token_s"),".3f")+"s")}</div></div>
<div class="metric"><div class="lab">Wall</div><div class="val">{("—" if meta.get("wallclock_s") is None else format(meta.get("wallclock_s"),".1f")+"s")}</div></div>
<div class="metric hl"><div class="lab">Decode</div><div class="val">{(str(t.get("predicted_per_second"))+" t/s" if t.get("predicted_per_second") else "—")}</div></div>
<div class="metric"><div class="lab">Prompt</div><div class="val">{("—" if u.get("prompt_tokens") is None else f'{u.get("prompt_tokens"):,}')}</div></div>
<div class="metric"><div class="lab">Completion</div><div class="val">{("—" if u.get("completion_tokens") is None else f'{u.get("completion_tokens"):,}')}</div></div>
<div class="metric"><div class="lab">Reasoning</div><div class="val">{("—" if u.get("reasoning_tokens") is None else f'{u.get("reasoning_tokens"):,}')}</div></div>
<div class="metric"><div class="lab">Cached</div><div class="val">{("—" if u.get("cached_tokens") is None else f'{u.get("cached_tokens"):,}')}</div></div>
<div class="metric"><div class="lab">Finish</div><div class="val" style="font-size:13px">{E(fin_v)}</div></div>
</div>"""
    ident = f"""<table class="kv2"><tr>
<td>rid</td><td class="mono">{E(rid)}</td>
<td>vllm_id</td><td class="mono">{E(meta.get("vllm_id") or "—")}</td></tr>
<tr><td>time</td><td class="mono">{E(ts_full)} <span class="sub">{tz_lab}</span></td>
<td>sess</td><td class="mono">{E(meta.get("sess") or "—")}</td></tr>
<tr><td>who</td><td>{who} <span class="mono small">{E(meta.get("key_id") or "")}</span></td>
<td>model</td><td class="mono">{E(meta.get("model") or "—")}</td></tr>
<tr><td>IP</td><td class="mono">{E(meta.get("client_ip") or "—")}</td>
<td>endpoint</td><td class="mono">{E(meta.get("path"))}{" · stream" if meta.get("stream") else ""}{" · tools" if meta.get("tools") else ""}</td></tr>
<tr><td>state</td><td>{E(meta.get("state"))}{stopped}{(" · " + E((meta.get("error") or {}).get("message","")) ) if meta.get("error") else ""}</td>
<td>captured</td><td>{"yes" if meta.get("captured") else "no"}</td></tr></table>"""

    tabs = ""
    body_html = ""
    if body:
        tabs = (f'<div class="tabs"><a href="/r/{E(rid)}?tab=conv&m={moff}" class="{"active" if tab=="conv" else ""}">Conversation</a>'
                f'<a href="/r/{E(rid)}?tab=json" class="{"active" if tab=="json" else ""}">Raw JSON</a></div>')
        if tab == "json":
            prev_m = json.dumps(meta, indent=1, ensure_ascii=False)
            prev_b = json.dumps(body, indent=1, ensure_ascii=False)
            CUT = 32768
            body_html = f"""<div class="panel">
<p class="small">Full records (not truncated): <a href="/r/{E(rid)}/meta.json">meta.json</a> ·
<a href="/r/{E(rid)}/body.json">body.json</a> — previews below truncated at {CUT//1024} KB.</p>
<h2>metadata record</h2><pre class="pre">{E(prev_m[:CUT])}{"…" if len(prev_m)>CUT else ""}</pre>
<h2>body record</h2><pre class="pre">{E(prev_b[:CUT])}{"…" if len(prev_b)>CUT else ""}</pre></div>"""
        else:
            body_html = _conv_html(body, moff, clen)
    else:
        reason = ("request was rejected — no body captured" if meta.get("state") == "rejected"
                  else "body capture off for this key/range" if not meta.get("captured")
                  else "body record not found (30-day retention? file gzipped later?)")
        body_html = f'<div class="note">No content available: {E(reason)}.</div>'

    return chrome(f"request {rid}", "req",
                  f'<p class="back"><a href="/">« back to requests</a></p><h1>{E(meta.get("path"))} '
                  f'{"<span class=\"badge\">stream</span>" if meta.get("stream") else ""}</h1>'
                  + ident + metrics + tabs + body_html, health_ok, lanes_html=lanes_html)


def _conv_html(body, moff, clen):
    req = body.get("request") or {}
    msgs = req.get("messages") if isinstance(req, dict) else None
    if not isinstance(msgs, list):
        msgs = []
    total = len(msgs)
    window = msgs[moff:moff + clen]
    parts_html = []
    for i, m in enumerate(window, start=moff):
        role = str(m.get("role") or "?")
        rolecls = role if role in ("user", "assistant", "tool", "system") else "tool"
        chunks = [f'<div class="msg {rolecls}"><div class="role {rolecls}">{E(role)} '
                  f'<span class="sub">#{i + 1}</span></div>']
        c = m.get("content")
        if isinstance(c, str):
            chunks.append(f'<pre class="pre">{E(c[:20000])}{"… [truncated]" if len(c) > 20000 else ""}</pre>')
        elif isinstance(c, list):
            texts, notes = [], []
            for p in c:
                if isinstance(p, dict):
                    if p.get("type") == "text" or "text" in p:
                        texts.append(str(p.get("text") or ""))
                    else:
                        notes.append(f'[{E(p.get("type") or "part")}]')
                else:
                    notes.append("[part]")
            if texts:
                t = "\n".join(texts)
                chunks.append(f'<pre class="pre">{E(t[:20000])}{"… [truncated]" if len(t) > 20000 else ""}</pre>')
            if notes:
                chunks.append(f'<div class="sub">parts: {" ".join(E(n) for n in notes)}</div>')
        for tc in (m.get("tool_calls") or []):
            fn = (tc.get("function") or {})
            args = str(fn.get("arguments") or "")
            chunks.append(f'<details><summary>tool_call: {E(fn.get("name") or "?")} '
                          f'({len(args):,} chars)</summary><pre class="pre">{E(args[:1500])}'
                          f'{"… [truncated]" if len(args) > 1500 else ""}</pre></details>')
        if m.get("tool_call_id"):
            chunks.append(f'<div class="sub">tool_call_id: {E(m.get("tool_call_id"))}</div>')
        chunks.append("</div>")
        parts_html.append("".join(chunks))
    resp = body.get("response_text")
    rea = body.get("reasoning_text")
    raw = body.get("response_raw")
    tail = []
    if resp:
        tail.append(f'<h2>assistant response</h2><pre class="pre">{E(resp[:50000])}'
                    f'{"… [truncated]" if len(resp) > 50000 else ""}</pre>')
    if rea:
        tail.append(f'<details><summary>reasoning ({len(rea):,} chars)</summary>'
                    f'<div class="think"><pre class="pre">{E(rea[:50000])}</pre></div></details>')
    if raw is not None:
        tail.append(f'<details><summary>response_raw (non-stream JSON)</summary>'
                    f'<pre class="pre">{E(_dumps_trunc(raw))}</pre></details>')
    banner = (f'<div class="sub" style="margin:6px 0">messages {moff + 1}–{min(moff + clen, total)} '
              f'of {total:,} · payload fields: '
              f'{E(", ".join(sorted(req.keys())[:12]) if isinstance(req, dict) else "—")}</div>')
    pager = []
    if moff > 0:
        pager.append(f'<a href="/r/{E(body.get("rid"))}?tab=conv&m={max(0, moff - clen)}">« newer</a>')
    if moff + clen < total:
        pager.append(f'<a href="/r/{E(body.get("rid"))}?tab=conv&m={moff + clen}">older »</a>')
    return (banner + f'<div class="pager">{"".join(pager)}</div>'
            + f'<div class="panel">{"".join(parts_html)}{"".join(tail)}</div>')


def _dumps_trunc(obj):
    return json.dumps(obj, indent=1, ensure_ascii=False)[:32768]


def people_page(store, days, filters, health_ok, lanes_html=None):
    recs = store.scan_meta(days, **{k: v for k, v in filters.items()
                                    if k in ("owner", "status", "auth", "model", "engine",
                                             "path_sub", "ip_sub", "q")})
    # R1ext view filter: open passthroughs carry no identity and are
    # monitoring traffic — excluded here too (the requests table hides them
    # by default via collect._keep). Auth rejects stay: missed-client signal.
    recs = [r for r in recs if r.get("auth") != "open"]

    def fmt_full(dt):
        return dt.strftime("%Y-%m-%d %H:%M:%S") if dt else "—"

    owners = {}
    keyips = {}
    ips = {}
    rejects = []
    for r in recs:
        o = r.get("owner") or "(no identity)"
        kid = r.get("key_id") or "—"
        ip = r.get("client_ip") or "?"
        # Parsed aware datetimes, NOT raw ts strings: records carry mixed UTC
        # offsets across lanes ("…T11:00+01:00" vs "…T10:30+00:00") and string
        # comparison would pick the chronologically wrong "last".
        dt = _ts_parts(r.get("ts"))

        def bump_last(d):
            return d is not None and (d["last"] is None or dt > d["last"])

        st = owners.setdefault(o, {"n": 0, "p": 0, "c": 0, "ttft": [], "dur": [],
                                   "last": None, "rej": 0, "keys": set(), "auths": {}})
        st["n"] += 1
        u = r.get("usage") or {}
        st["p"] += u.get("prompt_tokens") or 0
        st["c"] += u.get("completion_tokens") or 0
        if r.get("first_token_s") is not None: st["ttft"].append(r["first_token_s"])
        if r.get("wallclock_s") is not None: st["dur"].append(r["wallclock_s"])
        if bump_last(st): st["last"] = dt
        if r.get("state") == "rejected": st["rej"] += 1
        a = r.get("auth")
        if a and a != "ok":
            st["auths"][a] = st["auths"].get(a, 0) + 1
        if r.get("key_id"): st["keys"].add(r["key_id"])
        if r.get("key_id"):
            ki = keyips.setdefault(r["key_id"], {"owner": o, "ips": {}, "n": 0, "last": None})
            e = ki["ips"].setdefault(ip, {"n": 0, "last": None})
            e["n"] += 1
            if bump_last(e): e["last"] = dt
            ki["n"] += 1
            if bump_last(ki): ki["last"] = dt
        ie = ips.setdefault(ip, {"owners": set(), "n": 0, "rej": 0, "last": None})
        ie["n"] += 1
        ie["owners"].add(o)
        if r.get("state") == "rejected": ie["rej"] += 1
        if bump_last(ie): ie["last"] = dt
        if r.get("state") == "rejected" and len(rejects) < 20:
            rejects.append(r)

    cards = []
    total_n = sum(st["n"] for st in owners.values()) or 1
    for o, st in sorted(owners.items(), key=lambda kv: -kv[1]["n"]):
        oc = owner_color(None if o == "(no identity)" else o)
        avg_t = sum(st["ttft"])/len(st["ttft"]) if st["ttft"] else None
        avg_d = sum(st["dur"])/len(st["dur"]) if st["dur"] else None
        share = round(st["n"] * 100 / total_n)
        auth_mix = " · ".join(f"{a} {n}" for a, n in
                              sorted(st["auths"].items(), key=lambda kv: -kv[1]))
        mix_row = (f'<div class="kv"><span>auth mix</span><b>{E(auth_mix)}</b></div>'
                   if auth_mix else "")
        cards.append(f"""<div class="card"><h3><span class="who"><span class="sw" style="background:{oc}"></span><span style="color:{oc}">{E(o)}</span></span></h3>
<div class="share"><i style="width:{share}%;background:{oc}"></i></div>
<div class="kv"><span>requests</span><b>{st['n']:,}</b></div>
<div class="kv"><span>tokens in/out</span><b title="{st['p']:,} / {st['c']:,}">{fmt_big(st['p'])} / {fmt_big(st['c'])}</b></div>
<div class="kv"><span>avg TTFT</span><b>{("—" if avg_t is None else format(avg_t,".3f")+"s")}</b></div>
<div class="kv"><span>avg duration</span><b>{("—" if avg_d is None else format(avg_d,".1f")+"s")}</b></div>
<div class="kv"><span>rejected</span><b>{st['rej']}</b></div>
{mix_row}
<div class="kv"><span>keys</span><span class="mono small">{E(", ".join(sorted(st['keys'])) or "—")}</span></div>
<div class="kv"><span>last seen</span><span class="small">{E(st['last'].strftime("%H:%M:%S") if st['last'] else "—")}</span></div>
</div>""")

    krows = []
    for kid, ki in sorted(keyips.items(), key=lambda kv: -kv[1]["n"]):
        multi = len(ki["ips"]) > 1
        ipchips = " ".join(
            f'<span class="pill {"warn" if multi else ""}" title="last {E(fmt_full(v["last"]))}">'
            f'{E(ip)} ×{v["n"]} <span class="bar" '
            f'style="width:{max(6, int(v["n"] * 60 / max(1, ki["n"])))}px"></span></span>'
            for ip, v in sorted(ki["ips"].items(), key=lambda x: -x[1]["n"]))
        krows.append(f'<tr><td class="mono">{E(kid)}</td><td>{E(ki["owner"])}</td>'
                     f'<td>{ipchips}</td><td class="num">{ki["n"]:,}</td>'
                     f'<td class="small">{E(fmt_full(ki["last"]))}</td></tr>')
    irows = []
    for ip, ie in sorted(ips.items(), key=lambda kv: -kv[1]["n"]):
        shared = len(ie["owners"] - {"(no identity)"}) > 1
        irows.append(f'<tr><td class="mono">{E(ip)}</td>'
                     f'<td>{" ".join(f"<span class=\"pill\">{E(o)}</span>" for o in sorted(ie["owners"]))}'
                     f'{" <span class=\"pill warn\">shared machine</span>" if shared else ""}</td>'
                     f'<td class="num">{ie["n"]:,}</td><td class="num">{ie["rej"]}</td>'
                     f'<td class="small">{E(fmt_full(ie["last"]))}</td></tr>')
    rrows = "".join(
        f'<tr class="reject"><td class="mono small">{E(fmt_clock(r.get("ts")))}</td>'
        f'<td class="mono small">{E(r.get("client_ip"))}</td><td>{E(r.get("auth"))}</td>'
        f'<td class="small">{E(r.get("path"))}</td></tr>' for r in rejects)

    content = f"""<h1>People &amp; IPs <span class="small">— last {E(str(days))} day(s), {len(recs):,} records</span></h1>
{coverage_note(store, (_display(datetime.datetime.now().astimezone()).date() - datetime.timedelta(days=days - 1)), _display(datetime.datetime.now().astimezone()))}
<div class="cards">{''.join(cards) or '<div class="note">No identified activity in range.</div>'}</div>
<h2>Key × IP cross-tab <span class="small">(one key from an unexpected machine = credential sharing — investigate)</span></h2>
<div class="wrapx"><table><thead><tr><th>key_id</th><th>owner</th><th>IPs seen (count)</th><th class="num">req</th><th>last</th></tr></thead>
<tbody>{''.join(krows) or '<tr><td colspan=5 class="small">no keyed requests in range</td></tr>'}</tbody></table></div>
<h2>IPs</h2>
<div class="wrapx"><table><thead><tr><th>IP</th><th>owners seen</th><th class="num">req</th><th class="num">rejects</th><th>last</th></tr></thead>
<tbody>{''.join(irows) or '<tr><td colspan=5 class="small">none</td></tr>'}</tbody></table></div>
<h2>Latest rejects</h2>
<div class="wrapx"><table><thead><tr><th>time</th><th>IP</th><th>auth</th><th>path</th></tr></thead>
<tbody>{rrows or '<tr><td colspan=4 class="small">no rejects in range</td></tr>'}</tbody></table></div>"""
    return chrome("people", "people", content, health_ok, lanes_html=lanes_html)


# ---- lab: Stats tab (activity over the held ring; 2026-12-07) ----

STATS_RANGES = (("today", "Today"), ("7d", "7d"), ("30d", "30d"), ("month", "Month"))
STATS_METRICS = (("requests", "Requests"), ("tokens", "Tokens"))
YEAR_TIP = ("not available yet — the year does not fit the ring cap (20k/lane) "
            "or the CT RAM budget; on-demand aggregation over the lane log "
            "files is the only path (future step)")


def stats_range_start(key, today):
    """Calendar start date of a Stats range (display TZ `today`)."""
    if key == "month":
        return today.replace(day=1)
    return today - datetime.timedelta(days={"today": 0, "7d": 6, "30d": 29}[key])


def coverage_note(store, start_date, now_d):
    """Honesty guard: if the ring's oldest record is NEWER than the range
    start, the range is silently partial — say so instead of undercounting."""
    try:
        oldest = store.ring_oldest()
    except Exception:
        return ""
    if oldest is None:
        return ""
    start_dt = datetime.datetime(start_date.year, start_date.month, start_date.day,
                                 tzinfo=now_d.tzinfo)
    if oldest <= start_dt:
        return ""
    return (f'<div class="note">range asks from {start_date.isoformat()}, but the '
            f'ring covers from {oldest.strftime("%Y-%m-%d %H:%M")} — earlier records '
            f'live on the lane boxes (per-box dash / jq), not in RAM</div>')


def _day_series(recs, start, today):
    """Per-calendar-day (n, tokens) buckets; missing days stay 0."""
    buckets = {}
    for r in recs:
        dt = _ts_parts(r.get("ts"))
        if not dt:
            continue
        b = buckets.setdefault(dt.strftime("%Y-%m-%d"), [0, 0])
        u = r.get("usage") or {}
        b[0] += 1
        b[1] += (u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)
    out = []
    d = start
    while d <= today:
        n, tok = buckets.get(d.strftime("%Y-%m-%d"), (0, 0))
        out.append((d, n, tok))
        d += datetime.timedelta(days=1)
    return out


def _chart_svg(series, metric):
    """Server-rendered daily line+dots; <title> per dot (native hover tip)."""
    vals = [(n if metric == "requests" else tok) for _, n, tok in series]
    W, H, pl, pr, pt, pb = 980, 190, 10, 10, 18, 26
    vmax = max(vals) if vals and max(vals) else 1
    iw, ih = W - pl - pr, H - pt - pb
    n = len(series)
    xs = [pl + (iw * i / (n - 1) if n > 1 else iw / 2) for i in range(n)]
    ys = [pt + ih - (ih * v / vmax) for v in vals]
    pts = " ".join(f"{x:.1f},{y:.1f}" for x, y in zip(xs, ys))
    unit = "requests" if metric == "requests" else "tokens"
    dots = "".join(
        f'<circle cx="{x:.1f}" cy="{y:.1f}" r="3.5"><title>'
        f'{d.strftime("%a %m-%d")}: {v:,} {unit}</title></circle>'
        for (d, _, _), v, x, y in zip(series, vals, xs, ys))
    ticks = "".join(
        f'<text x="{xs[i]:.1f}" y="{H - 8}" '
        f'text-anchor="{"end" if i == n - 1 else ("start" if i == 0 else "middle")}">'
        f'{series[i][0].strftime("%m-%d")}</text>'
        for i in range(n) if n <= 10 or i % max(1, n // 6) == 0 or i == n - 1)
    return (f'<svg class="chart" viewBox="0 0 {W} {H}" role="img" '
            f'aria-label="daily {unit}">'
            f'<line class="grid" x1="{pl}" y1="{pt + ih}" x2="{W - pr}" y2="{pt + ih}"/>'
            f'<polyline class="line" points="{pts}"/>{dots}{ticks}'
            f'<text x="{pl}" y="{pt - 6}">max {vmax:,}</text></svg>')


def stats_page(recs, range_key, metric, ring_oldest=None, health_ok=True,
               lanes_html=None):
    tz = DISPLAY_TZ
    now_d = datetime.datetime.now(tz) if tz else datetime.datetime.now().astimezone()
    today = now_d.date()
    start = stats_range_start(range_key, today)
    seg = '<span class="seg">' + "".join(
        f'<a href="/stats?range={k}&metric={metric}" '
        f'class="{"on" if range_key == k else ""}">{lab}</a>'
        for k, lab in STATS_RANGES) + (
        f'<span class="off" title="{E(YEAR_TIP)}">Year</span>') + '</span>'
    mseg = '<span class="seg">' + "".join(
        f'<a href="/stats?range={range_key}&metric={k}" '
        f'class="{"on" if metric == k else ""}">{lab}</a>'
        for k, lab in STATS_METRICS) + '</span>'

    owners = {}
    total_tok = 0
    for r in recs:
        o = r.get("owner") or "(no identity)"
        st = owners.setdefault(o, {"n": 0, "p": 0, "c": 0, "cached": 0,
                                   "max_in": 0, "dur": [], "sess": {},
                                   "last": None})
        st["n"] += 1
        u = r.get("usage") or {}
        st["p"] += u.get("prompt_tokens") or 0
        st["max_in"] = max(st["max_in"], u.get("prompt_tokens") or 0)
        st["c"] += u.get("completion_tokens") or 0
        st["cached"] += u.get("cached_tokens") or 0
        if r.get("wallclock_s") is not None:
            st["dur"].append(r["wallclock_s"])
        ss = st["sess"].setdefault(r.get("sess") or "(no session)",
                                   {"n": 0, "tok": 0, "last": None})
        ss["n"] += 1
        ss["tok"] += (u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0)
        dt = _ts_parts(r.get("ts"))
        if dt:
            st["last"] = dt if st["last"] is None or dt > st["last"] else st["last"]
            ss["last"] = dt if ss["last"] is None or dt > ss["last"] else ss["last"]
    ranked = sorted(owners.items(), key=lambda kv: -(kv[1]["p"] + kv[1]["c"]))
    total_tok = sum(st["p"] + st["c"] for _, st in ranked) or 1

    cards = ""
    for i, (o, st) in enumerate(ranked[:3], 1):
        oc = owner_color(None if o == "(no identity)" else o)
        tok = st["p"] + st["c"]
        raw_cpct = (st["cached"] * 100.0 / st["p"]) if st["p"] else None
        cpct = min(raw_cpct, 100.0) if raw_cpct is not None else None
        clamp_attr = (f' title="CLAMPED — aggregate raw {raw_cpct:.1f}%"'
                      if raw_cpct is not None and raw_cpct > 100 else "")
        clamp_mark = " ⚠" if raw_cpct is not None and raw_cpct > 100 else ""
        avgd = sum(st["dur"]) / len(st["dur"]) if st["dur"] else None
        cards += f"""<div class="card"><h3><span class="who"><span class="sw" style="background:{oc}"></span><span style="color:{oc}">{E(o)}</span></span><span class="badge">#{i}</span></h3>
<div class="share"><i style="width:{round(tok * 100 / total_tok)}%;background:{oc}"></i></div>
<div class="kv"><span>tokens</span><b title="{tok:,}">{fmt_big(tok)}</b></div>
<div class="kv"><span>max In</span><b title="{st['max_in']:,}">{fmt_big(st["max_in"]) if st["max_in"] else "—"}</b></div>
<div class="kv"><span>requests</span><b>{st['n']:,}</b></div>
<div class="kv"><span>cache</span><b{clamp_attr}>{"—" if cpct is None else f"{cpct:.0f}%" + clamp_mark}</b></div>
<div class="kv"><span>avg duration</span><b>{"—" if avgd is None else format(avgd, ".1f") + "s"}</b></div>
</div>"""

    series = _day_series(recs, start, today)
    chart = (f'<div class="panel">{_chart_svg(series, metric)}'
             f'<div class="sub">{"requests" if metric == "requests" else "tokens"} per day · '
             f'{series[0][0].strftime("%m-%d")} → {today.strftime("%m-%d")} · one dot per day</div></div>')

    urows = ""
    for o, st in ranked:
        oc = owner_color(None if o == "(no identity)" else o)
        tot = st["p"] + st["c"]
        srows = "".join(
            f'<tr><td class="mono small">{E(s)}</td><td class="num">{v["n"]:,}</td>'
            f'<td class="num" title="{v["tok"]:,}">{fmt_big(v["tok"])}</td>'
            f'<td class="small">{E(v["last"].strftime("%m-%d %H:%M") if v["last"] else "—")}</td></tr>'
            for s, v in sorted(st["sess"].items(), key=lambda kv: -kv[1]["tok"])[:5])
        urows += f"""<details><summary><span class="who"><span class="sw" style="background:{oc}"></span><span style="color:{oc}">{E(o)}</span></span><span class="sub">{fmt_big(tot)} tokens · {st['n']:,} req · {len(st['sess'])} session(s) · max In {fmt_big(st['max_in']) if st['max_in'] else '—'}</span></summary>
<div class="wrapx"><table><thead><tr><th>session</th><th class="num">req</th><th class="num">tokens</th><th>last</th></tr></thead>
<tbody>{srows or '<tr><td colspan="4" class="small">no requests</td></tr>'}</tbody></table></div></details>"""

    note = ""
    if ring_oldest is not None:
        start_dt = datetime.datetime(start.year, start.month, start.day,
                                     tzinfo=now_d.tzinfo)
        if ring_oldest > start_dt:
            note = (f'<div class="note">ring covers from {ring_oldest.strftime("%Y-%m-%d %H:%M")} — '
                    f'earlier records live on the lane boxes (per-box dash / jq), not in RAM</div>')

    return chrome("stats", "stats",
                  f'<h1>Stats <span class="small">— activity over the held ring '
                  f'(no new store); source: collector ssh tails</span></h1>'
                  f'<div class="fpanel" style="align-items:center">{seg}{mseg}</div>'
                  + note
                  + f'<div class="cards">{cards or "<div class=\"note\">no records in this range.</div>"}</div>'
                  + chart
                  + f'<h2>Users &amp; sessions <span class="small">— top 5 sessions by '
                    f'total tokens, expand a user</span></h2>'
                  + (urows or '<div class="note">no records in this range.</div>')
                  + f'<div class="sub">Year greyed: not available from held data '
                    f'(ring cap + RAM budget) — on-demand aggregation is a future '
                    f'step.</div>',
                  health_ok, lanes_html=lanes_html)


def health_page(hdata, logstats, health_ok, lanes_html=None):
    proxy = hdata.get("proxy") or {}
    eng = hdata.get("engine") or {}

    def tile(lab, val):
        return (f'<div class="metric"><div class="lab">{E(lab)}</div>'
                f'<div class="val">{val}</div></div>')

    def ring(ok, lab):
        return (f'<div class="ring {"" if ok else "bad"}"><div class="c">{"OK" if ok else "DOWN"}</div>'
                f'<div class="lab">{E(lab)}</div></div>')

    rings = ('<div class="rings">'
             + ring(bool(proxy.get("ok")), "LLM proxy process")
             + ring(bool(proxy.get("upstream_ok")), "engine (loopback)")
             + '</div>')
    tiles = f"""<div class="metrics">
{tile("keys in table", E(str(proxy.get("keys", "—"))))}
{tile("running", E(str(eng.get("running", "—"))))}
{tile("waiting", E(str(eng.get("waiting", "—"))))}
{tile("KV usage", (format(eng["kv"] * 100, ".1f") + "%") if isinstance(eng.get("kv"), (int, float)) else "—")}
{tile("prefix hit", (format(eng["prefix"] * 100, ".1f") + "%") if isinstance(eng.get("prefix"), (int, float)) else "—")}
{tile("log files", E(str(logstats.get("files", "—"))))}
{tile("log volume", (format((logstats.get("bytes") or 0) / 1e6, ".1f") + " MB"))}
{tile("disk free", (format(logstats.get("disk", {}).get("free_gb", "?"), ".0f") + " GB") if logstats.get("disk") else "—")}
{tile("last record", E(fmt_clock(logstats.get("last_record_ts"))))}
{tile("dash uptime", E(hdata.get("dash_uptime", "—")))}
</div>"""
    sizes = logstats.get("sizes") or {}
    mx = max(sizes.values()) if sizes else 1
    files = "".join(
        f'<li class="mono sub">{E(n)} — {sizes.get(n, 0) / 1e6:.2f} MB'
        f'<div class="sizebar"><i style="width:{max(2, int(sizes.get(n, 0) * 100 / mx))}%"></i></div></li>'
        for n in (logstats.get("names") or [])[:24])
    links = ('<p class="small">Kuma: <a href="http://192.0.2.10:3001/monitor/58" target="_blank">lane monitor id 58</a>'
             ' · engine raw metrics via proxy: <a href="/proxy-metrics" target="_blank">/proxy-metrics</a> ·'
             ' full JSON: <a href="/healthz">/healthz</a></p>')
    return chrome("health", "health",
                  f'<h1>Lane health <span class="small">— read via loopback; dashboard never writes</span></h1>'
                  + rings + tiles + f'<h2>log dir</h2><div class="panel"><ul>{files or "<li>empty</li>"}</ul></div>' + links,
                  health_ok, lanes_html=lanes_html)


def error_page(msg, code, health_ok=None, lanes_html=None):
    return chrome("error", "", f'<div class="err">{E(msg)}</div><p class="back"><a href="/">« back</a></p>',
                  health_ok, lanes_html=lanes_html)


def health_matrix(lanes, rows):
    """Health comparison matrix — categories aligned as ROWS, lanes as COLUMNS,
    so the engines can be compared category-by-category (2026-12-07; replaces
    the per-engine band rows). lanes: list of (name, ring_html); rows: list of
    (category label, [cell_html per lane]) — cells pre-rendered + escaped by
    the caller. A leading 'status' row carries each lane's OK/DOWN ring."""
    thead = "<tr><th></th>" + "".join(f"<th>{E(name)}</th>" for name, _ in lanes) + "</tr>"
    trows = ['<tr><td>status</td>' + "".join(f"<td>{ring}</td>" for _, ring in lanes) + "</tr>"]
    trows += [f"<tr><td>{E(label)}</td>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>"
              for label, cells in rows]
    return (f'<div class="wrapx"><table class="hmatrix"><thead>{thead}</thead>'
            f'<tbody>{"".join(trows)}</tbody></table></div>')
