#!/usr/bin/env python3
"""test_render.py — LAB view-layer suite (audit-dash UI round, 2026-12-07).

Covers lab/render.py + the lab/collect.py wiring the vendored suites cannot
know about (the lab fork diverges from the vendored dash by design):

  U1  engine tabs dropped — chrome() nav has no /monitor/* links; the staged
      collector (lab collect/merge/render + vendored logs.py, the exact CT
      combination) exposes no MON_ENGINES and no monitor handlers
  U2  Time column — HH:MM:SS only (fits 00:00:00), full date/time/TZ in the
      title hover tip, nowrap
  U3  nowrap on Key/Model/IP/TTFT/Dur cells (no mid-token wraps)
  U4  headers renamed — "Cache" / "Think" (with tooltips), "Cache %" /
      "Reason %" gone
  U5  cache heat scale — >=80 green · 50-79 amber · 20-49 orange · <20 red ·
      unreported dim (boundaries 79.9/80, 49.9/50, 19.9/20)
  U6  duration steps — one per 100 s (boundaries 99.9/100, 199.9/200,
      299.9/300)
  U7  People & IPs cards — tokens in/out compact K/M, exact numbers in title
  U8  health matrix — rows=categories, cols=lanes, status ring row on top;
      _bool_cell colors True/False honestly
  U9  CSS/layout regression — sheet width 1860px, .nw helper, fmt_big intact

Usage: python3 lab/test_render.py   (exit 0 = all pass)
"""
from __future__ import annotations
import importlib.util
import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH = os.path.join(ROOT, "tools", "dash")
STAGE = "/tmp/opencode/labrender-staging"

sys.path.insert(0, HERE)
import render  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def rec(rid, ts, owner="owner-a", key_id="k-XXXXXX",
        model="qwen4-35b-a3b-nvfp4", engine="laneA vLLM", ip="192.0.2.49",
        pt=None, ct=None, cached=None, rtok=None, ft=None, wl=None, **kw):
    r = {"rid": rid, "ts": ts, "key_id": key_id, "owner": owner, "model": model,
         "engine": engine, "client_ip": ip, "path": "/v1/chat/completions",
         "http_status": 200, "state": "completed", "auth": "ok",
         "first_token_s": ft, "wallclock_s": wl, "usage": {}, **kw}
    if pt is not None:
        r["usage"]["prompt_tokens"] = pt
    if ct is not None:
        r["usage"]["completion_tokens"] = ct
    if cached is not None:
        r["usage"]["cached_tokens"] = cached
    if rtok is not None:
        r["usage"]["reasoning_tokens"] = rtok
    return r


def agg_of(recs):
    u = lambda k: sum((r["usage"].get(k) or 0) for r in recs)
    return {"n": len(recs), "prompt": u("prompt_tokens"),
            "completion": u("completion_tokens"), "reasoning": u("reasoning_tokens"),
            "cached": u("cached_tokens"),
            "rejected": sum(1 for r in recs if r.get("state") == "rejected"),
            "captured": 0}


class FakeStore:
    """The store surface the views consume (scan_meta + optional cache window)."""

    def __init__(self, recs):
        self.recs = recs

    def scan_meta(self, days, **kw):
        return list(self.recs)

    def cache_window_totals(self):
        return {"rate": 0.42}

    def ring_oldest(self):
        return None


def _load_collect():
    """Stage the collector exactly as the audit CT runs it (lab collect/merge/
    render + vendored logs.py + htmx) and import it — module-level checks for
    the dropped monitor wiring."""
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    for f in ("collect.py", "merge.py", "render.py"):
        shutil.copy2(os.path.join(HERE, f), STAGE)
    shutil.copy2(os.path.join(DASH, "logs.py"), STAGE)
    shutil.copy2(os.path.join(DASH, "htmx.min.js"), STAGE)
    spec = importlib.util.spec_from_file_location(
        "collect_lab", os.path.join(STAGE, "collect.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["collect_lab"] = mod
    spec.loader.exec_module(mod)
    return mod


# ------------------------------------------------------- fixtures ------------
REC_TODAY = rec("obs-r1", "2026-12-07T14:23:05+01:00",
                pt=1000, ct=200, cached=850, rtok=50, ft=0.09, wl=42.0)
REC_OLD = rec("obs-r2", "2026-12-01T09:00:00+01:00", owner="owner-b",
              key_id="k-XXXXXX", pt=5000, ct=1500, cached=100, rtok=900,
              ft=0.14, wl=350.0, model="qwen4-35b-a3b-ud-q4_k_xl",
              engine="laneB Strata")
REC_NOCACHE = rec("obs-r3", "2026-12-07T15:00:00+01:00",
                  pt=100, ct=10, cached=None, wl=150.0)
RECS = [REC_TODAY, REC_OLD, REC_NOCACHE]

# ------------------------------------------------------- U1: tabs dropped ----
def u1_engine_tabs_dropped():
    nav = render.chrome("t", "req", "<p>x</p>", True, lanes_html="")
    check("U1a nav: no /monitor links, no engine tabs",
          "/monitor/" not in nav and "laneA" not in nav and ">laneB<" not in nav,
          nav[nav.find("<nav>"):nav.find("</nav>") + 6] if "<nav>" in nav else "(no nav)")
    check("U1b nav: the 3 core tabs present",
          all(t in nav for t in ("Requests", "People &amp; IPs", "Health")))
    gone_render = ("monitor_page", "monitor_chrome", "monitor_content",
                   "_live_monitor", "_metric_card", "MON_IFRAME", "_SHELL_CSS", "MON_CSS")
    leftovers = [m for m in gone_render if hasattr(render, m)]
    check("U1c render: monitor chrome/page/fragment code removed", not leftovers, str(leftovers))
    try:
        collect = _load_collect()
    except Exception as e:
        check("U1d collect staged import (CT combination)", False, f"{type(e).__name__}: {e}")
        return
    check("U1d collect staged import (CT combination)", True)
    check("U1e collect: MON_ENGINES gone", not hasattr(collect, "MON_ENGINES"))
    meths = ("_view_monitor", "_frag_monitor", "_mon_metrics", "_mon_css", "_monitor_data")
    gone = [m for m in meths if hasattr(collect.Handler, m)]
    check("U1f collect: monitor handlers gone", not gone, str(gone))
    check("U1g collect: _bool_cell heat colors present",
          'var(--ok)' in collect._bool_cell(True)
          and 'var(--bad)' in collect._bool_cell(False)
          and collect._bool_cell("—") == "—")


# --------------------------------------------------- U2-U4: requests table ---
def u234_requests_table():
    store = FakeStore(RECS)
    agg = agg_of(RECS)
    h = render.requests_content(store, RECS, agg, {}, 1, 1,
                                ["owner-a", "owner-b"], len(RECS), None,
                                False, engines=["laneA vLLM", "laneB Strata"],
                                engine_col=True)
    # U2 — time column: 00:00:00-wide + date hover tip
    check("U2a time cell: HH:MM:SS only (no MM-DD prefix)",
          '>09:00:00<' in h and '>12-01' not in h)
    check("U2b time cell: full date/time/TZ hover tip",
          'title="2026-12-01 09:00:00' in h and 'class="mono nw" title="' in h)
    # U3 — nowrap everywhere it matters
    check("U3a key cell nowrap (no mid-key split)",
          '<td class="mono nw">k-XXXXXX</td>' in h
          and '<td class="mono nw">k-XXXXXX</td>' in h)
    check("U3b model cell nowrap",
          '<td class="nw"><span class="mono">qwen4-35b-a3b-ud-q4_k_xl</span></td>' in h)
    check("U3c IP + TTFT + Dur cells nowrap",
          '<span class="mono nw">192.0.2.49</span>' in h
          and h.count('class="num nw"') >= 3)
    # U4 — headers
    check("U4a headers renamed: Cache / Think",
          'title="prompt tokens served from cache">Cache</th>' in h
          and 'title="reasoning tokens, % of completion">Think</th>' in h)
    check("U4b old headers gone", "Cache %" not in h and "Reason %" not in h)
    # U5/U6 — colors land on the cells (pure helpers checked separately)
    check("U5a cache >=80 green on cell", 'style="color:var(--ok)">85.0%' in h)
    check("U5b cache <20 red on cell", 'style="color:var(--bad)">2.0%' in h)
    check("U6a dur >=300 red on cell", 'style="color:var(--bad)">350.0s' in h)
    check("U6b dur >=120 red on cell", 'style="color:var(--bad)">150.0s' in h)
    check("U6c dur <100 uncolored", '>42.0s</td>' in h and 'color:var(--warn)">42.0s' not in h)


# ------------------------------------------------------- U5/U6: helpers ------
def u56_color_helpers():
    cases_cache = [(None, ""), (0, "var(--bad)"), (19.9, "var(--bad)"),
                   (20, "#fb923c"), (49.9, "#fb923c"), (50, "var(--warn)"),
                   (79.9, "var(--warn)"), (80, "var(--ok)"), (100, "var(--ok)")]
    bad = [(p, e, render.cache_color(p)) for p, e in cases_cache if render.cache_color(p) != e]
    check("U5 cache heat scale boundaries", not bad, str(bad))
    cases_dur = [(None, ""), (0, ""), (59.9, ""), (60, "#fb923c"),
                 (119.9, "#fb923c"), (120, "var(--bad)"), (3600, "var(--bad)")]
    bad = [(s, e, render.dur_color(s)) for s, e in cases_dur if render.dur_color(s) != e]
    check("U6 duration 60/120 s steps boundaries", not bad, str(bad))


# ------------------------------------------------------- U7: people cards ----
def u7_people_km():
    recs = [rec("obs-p1", "2026-12-07T10:00:00+01:00", pt=1_500_000, ct=45_300),
            rec("obs-p2", "2026-12-07T11:00:00+01:00", owner="owner-c",
                key_id="k-XXXXXX", pt=9_999, ct=12)]
    h = render.people_page(FakeStore(recs), 7, {}, True)
    check("U7a tokens in/out compact K/M on the card",
          ">1.50M / 45.3k</b>" in h, h[h.find("tokens in/out"):h.find("tokens in/out") + 160])
    check("U7b exact numbers kept in the title",
          'title="1,500,000 / 45,300"' in h)
    check("U7c sub-10k stays exact", ">9,999 / 12</b>" in h)


# ------------------------------------------------------- U8: health matrix ---
def u8_health_matrix():
    lanes = [("laneA vLLM", "<div class=\"ring\"><div class=\"c\">OK</div></div>"),
             ("laneB Strata", "<div class=\"ring bad\"><div class=\"c\">DOWN</div></div>")]
    rows = [("LLM proxy", ["<b>True</b>", "<b>False</b>"]),
            ("records (RAM)", ["1,234", "56"]),
            ("cache hit (5m)", ["42.0%", "—"])]
    h = render.health_matrix(lanes, rows)
    check("U8a matrix: lane columns + category rows",
          "<th>laneA vLLM</th>" in h and "<th>laneB Strata</th>" in h
          and "<td>LLM proxy</td>" in h and "<td>records (RAM)</td>" in h)
    check("U8b matrix: status ring row on top",
          "<td>status</td>" in h and h.index("status") < h.index("LLM proxy")
          and "DOWN" in h)
    check("U8c matrix: cells per row aligned with columns",
          h.count("<td>") == (1 + len(rows)) * (1 + len(lanes)))


# ------------------------------------------------------- U9: css/layout ------
def u9_css_layout():
    check("U9a sheet enlarged to 1860px", "max-width:1860px" in render.CSS)
    check("U9b .nw nowrap helper defined", ".nw{white-space:nowrap}" in render.CSS)
    check("U9c band layout removed, matrix styles present",
          "lanerow" not in render.CSS and ".hmatrix" in render.CSS)
    check("U9e matrix headers centered over their columns",
          ".hmatrix th{text-align:center}" in render.CSS)
    big = [(9_999, "9,999"), (45_300, "45.3k"), (1_500_000, "1.50M"),
           (2_100_000_000, "2.10G")]
    bad = [(n, e, render.fmt_big(n)) for n, e in big if render.fmt_big(n) != e]
    check("U9d fmt_big regression", not bad, str(bad))


# --------------------------------------------------- U10: open filter -------
def u10_open_filter():
    # _keep matrix (collect side) via the staged CT import
    try:
        collect = _load_collect()
    except Exception as e:
        check("U10a _keep matrix (staged import)", False, f"{type(e).__name__}: {e}")
        return
    cases = [({"auth": "open", "http_status": 200}, False),
             ({"auth": "open", "http_status": None, "state": "error"}, False),
             ({"auth": "ok", "http_status": 200}, True),
             ({"auth": "no-key", "state": "rejected"}, True),
             ({"auth": "bad-key", "state": "rejected"}, True)]
    bad = [(r, collect._keep(r)) for r, want in cases if collect._keep(r) != want]
    check("U10a _keep: all open hidden, rejects kept", not bad, str(bad))
    # people page: open excluded, rejects kept + auth-mix line
    recs = [rec("obs-o1", "2026-12-07T10:00:00+01:00", owner=None, auth="open",
                pt=10, ct=5),
            rec("obs-o2", "2026-12-07T10:05:00+01:00", owner=None, auth="no-key",
                pt=None, ct=None, status=401, state="rejected"),
            rec("obs-o3", "2026-12-07T10:06:00+01:00", owner=None, auth="bad-key",
                pt=None, ct=None, status=401, state="rejected"),
            rec("obs-o4", "2026-12-07T10:07:00+01:00", pt=100, ct=10)]
    h = render.people_page(FakeStore(recs), 7, {}, True)
    check("U10b people: open records excluded (card count = rejects only)",
          h.count('class="card"') == 2 and "3 records</span>" in h,
          f"cards={h.count(chr(34) + 'card' + chr(34))}")
    check("U10b people: auth-mix line on the rejects card",
          "auth mix</span><b>no-key 1 · bad-key 1</b>" in h)
    check("U10b people: open record's last-seen absent (rejects only)",
          "10:06:00" in h and "10:00:00" not in h)
    # toggle label
    store = FakeStore(RECS)
    agg = agg_of(RECS)
    h_off = render.requests_content(store, RECS, agg, {}, 1, 1, [], len(RECS),
                                    None, False)
    h_on = render.requests_content(store, RECS, agg, {}, 1, 1, [], len(RECS),
                                   None, True)
    check("U10c toggle label: open records hidden/shown",
          "open records: hidden" in h_off and "open records: shown" in h_on
          and "open 200s" not in h_off)


# ------------------------------------------------------- U11: stats tab ------
def u11_stats_tab():
    import datetime as _dt
    today = _dt.datetime.now().astimezone().date()
    d1 = (today - _dt.timedelta(days=1)).isoformat()
    t0 = today.isoformat()
    recs = [
        rec("obs-t1", f"{t0}T10:00:00+01:00", owner="zed", key_id="k-XXXXXX",
            pt=1000, ct=500, sess="sess-a"),
        rec("obs-t2", f"{d1}T09:00:00+01:00", owner="alice", key_id="k-XXXXXX",
            pt=200, ct=100, sess="sess-b"),
        rec("obs-t3", f"{t0}T11:00:00+01:00", owner="alice", key_id="k-XXXXXX",
            pt=300, ct=150, sess="sess-c"),
    ]
    h = render.stats_page(recs, "7d", "requests")
    check("U11a chart: one dot per day (7d range)", h.count("<circle") == 7,
          f"circles={h.count('<circle')}")
    check("U11b Top-3 order by total tokens (zed 1500 > alice 750)",
          h.find(">zed<") != -1 and h.find(">zed<") < h.find(">alice<"))
    check("U11c sessions ordered by tokens (sess-c 450 before sess-b 300)",
          h.find("sess-c") < h.find("sess-b") and h.find("sess-c") != -1)
    check("U11d Year greyed with info tip", 'class="off"' in h
          and "not available yet" in h)
    h2 = render.stats_page(recs, "7d", "tokens")
    check("U11e metric toggle reaches the chart", 'aria-label="daily tokens"' in h2)
    import datetime as _dt2
    late = _dt2.datetime.now().astimezone()
    h3 = render.stats_page(recs, "7d", "requests", ring_oldest=late)
    check("U11f coverage note when ring shorter than range",
          "ring covers from" in h3)
    check("U11g no coverage note when ring spans range",
          "ring covers from" not in h)
    exp = {}
    for r in recs:
        m = (r.get("usage") or {}).get("prompt_tokens") or 0
        exp[r.get("owner")] = max(exp.get(r.get("owner"), 0), m)
    bad = [(o, m) for o, m in exp.items()
           if m and f"max In {render.fmt_big(m)}" not in h]
    check("U11h max In per user, period-scoped", not bad, str(bad))


# ------------------------------------------- U12: greyed 365d + guards -------
def u12_greyed_ranges():
    import datetime as _dt
    store = FakeStore(RECS)
    agg = agg_of(RECS)
    h = render.requests_content(store, RECS, agg, {"range": "365d"}, 1, 1,
                                [], len(RECS), None, False, note365=True)
    check("U12a 365d greyed out with info tip",
          '<span class="off" title="' in h and "not supported yet" in h)
    check("U12b fallback note shown", "365d is not supported yet" in h)
    fs = FakeStore(RECS)
    fs.ring_oldest = lambda: _dt.datetime.now().astimezone()
    h2 = render.requests_content(fs, RECS, agg, {"range": "30d"}, 1, 1,
                                 [], len(RECS), None, False)
    check("U12c coverage guard on partial ring", "ring covers from" in h2)
    h3 = render.requests_content(FakeStore(RECS), RECS, agg, {"range": "7d"},
                                 1, 1, [], len(RECS), None, False)
    check("U12d no guard when ring spans range", "ring covers from" not in h3)


def u13_readability_pass():
    """Readability pass 2026-12-10: ttft steps, engine tints, clamp, header."""
    cases_t = [(None, ""), (0, ""), (15, ""), (15.1, "#fb923c"),
               (30, "#fb923c"), (30.1, "var(--bad)"), (99, "var(--bad)")]
    bad = [(s, e, render.ttft_color(s)) for s, e in cases_t if render.ttft_color(s) != e]
    check("U13a ttft 15/30 s steps boundaries", not bad, str(bad))
    tints = [render.engine_tint("laneA vLLM"), render.engine_tint("laneB Strata"),
             render.engine_tint("laneC flare"), render.engine_tint("unknown")]
    check("U13b engine tints", tints == ["#7dd3fc", "#c4b5fd", "#fde68a", ""], str(tints))
    recs = [rec("r-ttft-o", "2026-12-09T10:00:00+01:00", ft=20.0, wl=70.0,
                pt=1000, ct=100, cached=500),
            rec("r-ttft-r", "2026-12-09T10:01:00+01:00", ft=40.0, wl=130.0,
                pt=1000, ct=100, cached=500, engine="laneB Strata"),
            rec("r-clamp", "2026-12-09T10:02:00+01:00", pt=497, ct=10,
                cached=4224, engine="laneC flare")]
    agg = agg_of(recs)
    h = render.requests_content(FakeStore(recs), recs, agg, {}, 1, 1,
                                ["owner-a"], len(recs), None, False,
                                engines=["laneA vLLM", "laneB Strata", "laneC flare"],
                                engine_col=True)
    check("U13c ttft orange cell", 'style="color:#fb923c">20.000s' in h)
    check("U13d ttft red cell", 'style="color:var(--bad)">40.000s' in h)
    check("U13e dur orange + red cells", 'style="color:#fb923c">70.0s' in h
          and 'style="color:var(--bad)">130.0s' in h)
    check("U13f engine tint pills", 'style="color:#7dd3fc">laneA vLLM' in h
          and 'style="color:#c4b5fd">laneB Strata' in h
          and 'style="color:#fde68a">laneC flare' in h)
    check("U13g cache clamp + anomaly marker", '100.0% ⚠' in h and "CLAMPED" in h)
    h2 = render.chrome("t", "req", "<p>x</p>", True, lanes_html="<p>dots</p>",
                       sub="ZZZVERSIONZZZ")
    check("U13h header sub-label removed", "ZZZVERSIONZZZ" not in h2
          and "v0.1" not in h2 and "<p>dots</p>" in h2)


def u14_tps_column():
    """TPS column (decode tokens/s) — 2026-12-10."""
    recs = [
        rec("t-stream", "2026-12-10T10:00:00+01:00", ft=2.0, wl=32.0,
            ct=3000, pt=100, stream=True),
        rec("t-nonstream", "2026-12-10T10:01:00+01:00", ft=10.0, wl=10.0,
            ct=1000, pt=10, stream=False),
        rec("t-gone", "2026-12-10T10:02:00+01:00", ft=1.0, wl=5.0,
            ct=400, pt=10, stream=True, client_gone=True),
        rec("t-noft", "2026-12-10T10:03:00+01:00", wl=6.0, ct=400, pt=10, stream=True),
        rec("t-short", "2026-12-10T10:04:00+01:00", ft=5.0, wl=5.02,
            ct=40, pt=10, stream=True),
    ]
    agg = agg_of(recs)
    h = render.requests_content(FakeStore(recs), recs, agg, {}, 1, 1,
                                ["owner-a"], len(recs), None, False)
    check("U14a TPS header present", ">TPS</th>" in h)
    check("U14b decode formula cell (3000/(32-2)=100.0)",
          'title="decode tokens/s = completion ÷ (wallclock − TTFT)">100.0</td>' in h)
    check("U14c non-stream -> — with reason", "non-stream responses" in h
          and "den = 0.000 s" in h)
    check("U14d client_gone -> — with reason", "client disconnected mid-stream" in h)
    check("U14e missing TTFT -> — with reason", "no TTFT in this record" in h)
    check("U14f short window -> — with reason", "decode window unobservable" in h)


def main():
    u1_engine_tabs_dropped()
    u234_requests_table()
    u56_color_helpers()
    u7_people_km()
    u8_health_matrix()
    u9_css_layout()
    u10_open_filter()
    u11_stats_tab()
    u12_greyed_ranges()
    u13_readability_pass()
    u14_tps_column()
    passed = sum(1 for _, ok in results if ok)
    print(f"\n{passed}/{len(results)} checks passed")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())