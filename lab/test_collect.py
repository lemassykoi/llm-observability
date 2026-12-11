#!/usr/bin/env python3
"""test_collect.py — LAB collector suite: the deployed collector fork
(lab/merge.py) under the FULL vendored matrix + the lab regression checks
the vendored suite cannot know about (R2/R3, ARCHITECTURE-STUDY §2-§3).

Part A — the UNMODIFIED vendored tools/dash/test_collect.py
(37 checks: C1..C32) runs against lab/merge.py through a staging dir
(vendored collect.py/logs.py/render.py/htmx + the lab merge.py + a copy of
the suite). The lab marker format is BACKWARD-COMPATIBLE (the 4-field
CDASH marker degrades to the legacy 2-field parse), so the vendored fake
runners stay green. NOTE (2026-12-11 review): this is the merge-fork
compatibility proof, NOT the deployment shape — since the 2026-12-10 wave
the audit CT runs the lab trio (lab collect.py + lab render.py + lab
merge.py, byte-verified against this repo). The lab-collect behaviour is
covered by parts D/E here + test_render.py.

Part B — lab-specific checks against lab/merge.py directly:

  R2 inode-aware tail (§3.1) — an external purge/truncate must rebuild the
  RAM ring WITHOUT a collector restart:
    L1  truncation in place (same inode, size shrinks)   -> ring rebuilt
    L2  replacement via os.replace, NEW inode, BIGGER    -> ring rebuilt
        (size-only logic would read mid-file garbage here)
    L3  replacement, new inode, EQUAL size               -> ring rebuilt
        (the inode signal is the ONLY one that can see this)
    L4  date-stamped path change (midnight rotation)     -> ring KEPT
        (yesterday's records are still valid audit history)
    L5  legacy 2-field marker still parses (fake runner)
  R3 SWMR ring discipline (§2.2):
    L6  concurrent append + iterate stress vs lab/merge.py -> no RuntimeError
    L7  (informational) same stress vs the VENDORED racy merge.py — proves
        the test can actually catch the bug (deque iteration during
        mutation raises; reproduced 20/20 locally on 2026-12-06)

Usage: python3 lab/test_collect.py   (exit 0 = all pass)
"""
from __future__ import annotations
import datetime
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
DASH = os.path.join(ROOT, "tools", "dash")
STAGE = "/tmp/opencode/labcollect-staging"

results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else ""))


def rec(rid, ts=None, engine="L1", **kw):
    r = {"rid": rid, "ts": ts or datetime.datetime.now().astimezone().isoformat(),
         "key_id": "k-t", "owner": "tester", "client_ip": "127.0.0.1",
         "path": "/v1/chat/completions", "model": "m", "engine": engine,
         "state": "completed", "stream": False, "fmt": "json", "auth": "ok",
         "http_status": 200, "usage": {"prompt_tokens": 10, "completion_tokens": 5},
         "finish_reason": "stop", "error": None}
    r.update(kw)
    return r


def line(r):
    return json.dumps(r) + "\n"


# ------------------------------------------------------- Part A: vendored ----
def part_a_vendored_matrix():
    """The unmodified vendored suite, against lab/merge.py."""
    shutil.rmtree(STAGE, ignore_errors=True)
    os.makedirs(STAGE)
    for f in ("collect.py", "logs.py", "render.py", "setup-auth.py",
              "htmx.min.js", "test_collect.py"):
        shutil.copy2(os.path.join(DASH, f), STAGE)
    shutil.copy2(os.path.join(HERE, "merge.py"), os.path.join(STAGE, "merge.py"))
    r = subprocess.run([sys.executable, os.path.join(STAGE, "test_collect.py")],
                       capture_output=True, text=True, timeout=600)
    out = r.stdout + r.stderr
    summary = [l for l in out.splitlines() if "checks passed" in l]
    fails = [l for l in out.splitlines() if l.startswith("FAIL")]
    ok = r.returncode == 0 and not fails
    check("A  vendored collector matrix (C1..C32) green against lab/merge.py",
          ok, f"rc={r.returncode} {summary[-1] if summary else '(no summary)'} "
              f"fails={fails[:2]}")
    return ok


# ---------------------------------------------------------- Part B: lab ------
def _fixture(dirname, records):
    """Write today's requests file; return (lane-tail-ready) path + size."""
    today = datetime.date.today().strftime("%Y%m%d")
    p = os.path.join(dirname, f"requests-{today}.jsonl")
    data = "".join(line(r) for r in records)
    with open(p, "w") as f:
        f.write(data)
    return p, len(data.encode())


def _local_tail(dirname, **kw):
    import merge
    lt = merge.LaneTail(kw.pop("name", "T"), log_dir=dirname, mode="local", **kw)
    lt.seed()
    return lt


def part_b_r2_rebuild():
    import merge

    now = datetime.datetime.now().astimezone().isoformat()

    # L1 — truncation in place (same inode, size shrinks)
    with tempfile.TemporaryDirectory() as d:
        recs = [rec(f"obs-l1-{i}", now) for i in range(5)]
        p, _ = _fixture(d, recs)
        lt = _local_tail(d, name="L1")
        ino0 = os.stat(p).st_ino
        with open(p, "w") as f:                      # truncate in place
            f.write(line(rec("obs-l1-0", now)) + line(rec("obs-l1-1", now)))
        lt.local_refresh()
        rids = {r["rid"] for r in lt._ring_snap()}
        check("L1 truncation in place -> ring rebuilt, stale records gone",
              rids == {"obs-l1-0", "obs-l1-1"} and lt.rebuilds == 1
              and os.stat(p).st_ino == ino0,
              f"rids={sorted(rids)} rebuilds={lt.rebuilds}")

    # L2 — os.replace replacement, new inode, BIGGER file
    with tempfile.TemporaryDirectory() as d:
        recs = [rec(f"obs-l2-{i}", now) for i in range(5)]
        p, size0 = _fixture(d, recs)
        lt = _local_tail(d, name="L2")
        big = recs + [rec("obs-l2-new1", now), rec("obs-l2-new2", now)]
        tmp = os.path.join(d, ".rebuild-tmp")
        with open(tmp, "w") as f:
            f.write("".join(line(r) for r in big))
        os.replace(tmp, p)                            # new inode, larger size
        st = os.stat(p)
        lt.local_refresh()
        rids = {r["rid"] for r in lt._ring_snap()}
        want = {r["rid"] for r in big}
        check("L2 replacement (new inode, bigger) -> ring == new file exactly",
              rids == want and lt.rebuilds == 1 and st.st_ino != 0
              and lt.off == st.st_size,
              f"missing={sorted(want - rids)} extra={sorted(rids - want)} "
              f"off={lt.off}/{st.st_size}")

    # L3 — os.replace replacement, new inode, EQUAL size (inode-only signal)
    with tempfile.TemporaryDirectory() as d:
        recs_a = [rec(f"obs-l3-a{i}", now) for i in range(4)]
        p, size_a = _fixture(d, recs_a)
        lt = _local_tail(d, name="L3")
        # file B: 3 different records, padded to EXACTLY size_a bytes
        recs_b = [rec(f"obs-l3-b{i}", now) for i in range(2)]

        def with_pad(pad):
            last = dict(recs_b[-1])
            if pad is not None:
                last["_pad"] = pad
            body = "".join(line(r) for r in recs_b[:-1]) + line(last)
            return body.encode()

        probe = with_pad("")
        pad_len = size_a - len(probe)
        if pad_len < 0:
            check("L3 equal-size replacement fixture", False,
                  f"pad_len={pad_len} — fixture construction failed")
            return
        body = with_pad("x" * pad_len)
        assert len(body) == size_a
        tmp = os.path.join(d, ".rebuild-tmp2")
        with open(tmp, "wb") as f:
            f.write(body)
        os.replace(tmp, p)
        st = os.stat(p)
        lt.local_refresh()
        rids = {r["rid"] for r in lt._ring_snap()}
        check("L3 replacement, new inode, EQUAL size -> ring rebuilt (inode signal)",
              rids == {"obs-l3-b0", "obs-l3-b1"} and lt.rebuilds == 1
              and st.st_size == size_a,
              f"rids={sorted(rids)} rebuilds={lt.rebuilds}")

    # L4 — date-stamped path change (midnight rotation) KEEPS the ring
    p1 = "/var/log/llm-proxy/requests-20261205.jsonl"
    p2 = "/var/log/llm-proxy/requests-20261206.jsonl"
    a_recs = [rec("obs-l4-a1", now), rec("obs-l4-a2", now)]
    b_recs = [rec("obs-l4-b1", now)]
    cur = {"path": p1, "inode": 101, "mtime": 1000,
           "data": "".join(line(r) for r in a_recs).encode()}
    calls = []

    def fake(remote, timeout=12):
        calls.append(remote)
        full = "tail -c +" not in remote          # _cmd_full cats; refresh tails
        m = re.search(r"tail -c \+(\d+)\+", remote)
        off = 0 if (full or not m) else int(m.group(1)) - 1
        size = len(cur["data"])
        head = (f"CDASH {size} {cur['inode']} {cur['mtime']} {cur['path']}\n").encode()
        return 0, head + (cur["data"][off:] if off < size else b""), b""

    lt = merge.LaneTail("L4", host="h", log_dir="/var/log/llm-proxy",
                        runner=fake)
    lt.refresh()                                   # seeds from P1
    cur.update(path=p2, inode=202, mtime=2000,     # midnight: new date path
               data="".join(line(r) for r in b_recs).encode())
    lt.refresh()                                   # rotation re-read of P2
    rids = {r["rid"] for r in lt._ring_snap()}
    check("L4 date rollover -> ring KEPT (history) + new day merged, no rebuild",
          rids == {"obs-l4-a1", "obs-l4-a2", "obs-l4-b1"} and lt.rebuilds == 0
          and lt.last_inode == 202 and lt.last_path == p2,
          f"rids={sorted(rids)} rebuilds={lt.rebuilds}")

    # L5 — legacy 2-field marker still parses (vendored fake-runner shape)
    def fake_legacy(remote, timeout=12):
        data = line(rec("obs-l5-1", now)).encode()
        return 0, f"CDASH {len(data)} {p1}\n".encode() + data, b""

    lt = merge.LaneTail("L5", host="h", log_dir="/var/log/llm-proxy",
                        runner=fake_legacy)
    ok = lt.refresh()
    check("L5 legacy 2-field marker -> parses, ring+off advance, inode stays None",
          ok and len(lt._ring_snap()) == 1 and lt.off > 0
          and lt.last_inode is None and lt.rebuilds == 0,
          f"ring={len(lt._ring_snap())} off={lt.off}")


def _stress(lt_mod, mod_name, seconds=2.5):
    """Concurrent append + iterate against ONE LaneTail implementation.
    Returns (errors, n_reads). Reader uses the module's own read paths."""
    errors = []
    stop = threading.Event()
    n_reads = [0]

    def appender(lt, path):
        n = 0
        try:
            while not stop.is_set():
                r = rec(f"obs-stress-{mod_name}-{n}")
                with open(path, "a") as f:
                    f.write(line(r))
                lt.local_refresh()
                n += 1
        except Exception as e:
            errors.append(f"appender: {type(e).__name__}: {e}")

    def reader(lt, store):
        try:
            while not stop.is_set():
                snap = lt._ring_snap() if hasattr(lt, "_ring_snap") \
                    else list(reversed(lt.ring))
                for r in snap:
                    _ = r.get("rid")
                store.scan_meta(1)
                n_reads[0] += 1
        except Exception as e:
            errors.append(f"reader: {type(e).__name__}: {e}")

    with tempfile.TemporaryDirectory() as d:
        _fixture(d, [rec("obs-stress-seed")])
        lt = lt_mod.LaneTail(f"S-{mod_name}", log_dir=d, mode="local",
                             ring_max=300)
        lt.seed()
        path = lt._local_path("requests")
        store = lt_mod.MergedStore([lt])
        threads = ([threading.Thread(target=appender, args=(lt, path))]
                   + [threading.Thread(target=reader, args=(lt, store))
                      for _ in range(3)])
        for t in threads:
            t.start()
        time.sleep(seconds)
        stop.set()
        for t in threads:
            t.join(timeout=10)
    return errors, n_reads[0], lt


def part_b_r3_concurrency():
    import merge as lab_merge

    # L6 — the lab fix holds under stress
    errors, n_reads, lt = _stress(lab_merge, "lab")
    check("L6 concurrent append+iterate vs lab/merge.py -> no RuntimeError",
          not errors and n_reads > 100 and len(lt._ring_snap()) > 0,
          f"errors={errors[:2]} reads={n_reads} ring={len(lt._ring_snap())}")

    # L7 — informational: the vendored code CAN raise (proves the test bites)
    vend = os.path.join(DASH, "merge.py")
    spec = importlib.util.spec_from_file_location("vendored_merge", vend)
    vend_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vend_mod)
    errors_v, n_reads_v, _ltv = _stress(vend_mod, "vend")
    if errors_v:
        print(f"INFO  L7 vendored merge.py reproduced the race in this run "
              f"({len(errors_v)} error(s), e.g. {errors_v[0][:90]}) — the "
              f"regression test is meaningful")
    else:
        print(f"INFO  L7 vendored merge.py did NOT raise this run "
              f"(reads={n_reads_v}) — timing-dependent; lab suite does not "
              f"depend on it")
    check("L7 stress harness ran against both implementations",
          n_reads > 0 and n_reads_v > 0, f"lab_reads={n_reads} vend_reads={n_reads_v}")


def part_c_seed_window():
    """S1-S3 (2026-12-07): the seed window reads N days (COLLECT_SEED_DAYS),
    scan_meta honours the calendar `since` override, ring_oldest reports the
    oldest held record (coverage-guard input)."""
    import merge
    old = merge.SEED_DAYS
    merge.SEED_DAYS = 3
    try:
        with tempfile.TemporaryDirectory() as d:
            now = datetime.datetime.now().astimezone()
            for back, rid in ((2, "obs-c2"), (1, "obs-c1"), (0, "obs-c0")):
                day = (now - datetime.timedelta(days=back)).strftime("%Y%m%d")
                with open(os.path.join(d, f"requests-{day}.jsonl"), "a") as f:
                    f.write(line(rec(rid,
                                     ts=(now - datetime.timedelta(days=back)).isoformat())))
            lt = merge.LaneTail("C", log_dir=d, mode="local")
            lt.seed()
            rids = {r["rid"] for r in lt._ring_snap()}
            check("S1 seed window reads N days (COLLECT_SEED_DAYS=3)",
                  rids == {"obs-c0", "obs-c1", "obs-c2"}, str(sorted(rids)))
            ms = merge.MergedStore([lt])
            check("S2 ring_oldest returns the oldest held record",
                  ms.ring_oldest() is not None)
            since = now - datetime.timedelta(days=1, hours=12)
            n = len(ms.scan_meta(days=1, since=since))
            check("S3 scan_meta(since=) calendar override drops older records",
                  n == 2, f"n={n}")
    finally:
        merge.SEED_DAYS = old


def part_d_fragment_range():
    """D1: build_fragment runs end-to-end against the REAL MergedStore with
    range filters (regression 2026-12-07: the seg's `range` key leaked into
    scan_meta kwargs -> 500 on every requests-page poll)."""
    keep = {k: v for k, v in os.environ.items() if k.startswith("COLLECT_")}
    try:
        with tempfile.TemporaryDirectory() as d:
            now = datetime.datetime.now().astimezone()
            with open(os.path.join(d, f"requests-{now.strftime('%Y%m%d')}.jsonl"),
                      "w") as f:
                f.write(line(rec("obs-d1", ts=now.isoformat())))
            for k in list(os.environ):
                if k.startswith("COLLECT_"):
                    del os.environ[k]
            os.environ.update({
                "COLLECT_LANE_1_NAME": "T", "COLLECT_LANE_1_HOST": "",
                "COLLECT_LANE_1_LOG_DIR": d, "COLLECT_LANE_1_MODE": "local",
                "COLLECT_AUTH_FILE": "/nonexistent",
            })
            sys.modules.pop("collect", None)
            import collect as mod
            for ln in mod.LANES:      # seeding happens in main(); do it here
                ln.seed()
            inner, _h = mod.build_fragment({"range": "365d"})
            ok365 = "365d is not supported yet" in inner
            inner2, _h2 = mod.build_fragment({"range": "7d"})
            ok7 = "obs-d1" in inner2 and "365d is not supported yet" not in inner2
            check("D1 build_fragment: 365d fallback + plain range both render",
                  ok365 and ok7, f"365d={ok365} 7d={ok7}")
    except Exception as e:
        check("D1 build_fragment: 365d fallback + plain range both render",
              False, f"{type(e).__name__}: {e}")
    finally:
        sys.modules.pop("collect", None)
        for k in list(os.environ):
            if k.startswith("COLLECT_"):
                del os.environ[k]
        os.environ.update(keep)


def part_e_calendar_ranges():
    """S4 (2026-12-08): calendar-anchored windows — midnight boundaries and
    the KPI prev block (requests view; rolling 24h was the old behaviour)."""
    import merge
    with tempfile.TemporaryDirectory() as d:
        now = datetime.datetime.now().astimezone()
        t0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
        recs = [
            rec("obs-e1", ts=(t0 - datetime.timedelta(seconds=1)).isoformat()),
            rec("obs-e2", ts=(t0 + datetime.timedelta(seconds=1)).isoformat()),
            rec("obs-e3", ts=now.isoformat()),
            rec("obs-e4", ts=(t0 - datetime.timedelta(days=1, seconds=1)).isoformat()),
        ]
        with open(os.path.join(d, f"requests-{now.strftime('%Y%m%d')}.jsonl"), "w") as f:
            f.write("".join(line(r) for r in recs))
        lt = merge.LaneTail("E", log_dir=d, mode="local")
        lt.seed()
        ms = merge.MergedStore([lt])
        today = {r["rid"] for r in ms.scan_meta(days=1, since=t0)}
        check("S4a today window = [00:00, now)", today == {"obs-e2", "obs-e3"},
              str(sorted(today)))
        prev = {r["rid"] for r in
                ms.scan_meta(days=1, since=t0 - datetime.timedelta(days=1), until=t0)}
        check("S4b prev block = yesterday [00:00, 24:00)", prev == {"obs-e1"},
              str(sorted(prev)))
        w7 = {r["rid"] for r in ms.scan_meta(days=1, since=t0 - datetime.timedelta(days=6))}
        check("S4c 7d window = 7 calendar days", w7 == {"obs-e1", "obs-e2",
                                                        "obs-e3", "obs-e4"},
              str(sorted(w7)))


def main():
    # lab/ first on the path so `import merge` resolves to lab/merge.py;
    # tools/dash second for `import logs` (lab/merge.py's dep).
    sys.path.insert(0, DASH)
    sys.path.insert(0, HERE)
    part_a_vendored_matrix()
    part_b_r2_rebuild()
    part_b_r3_concurrency()
    part_c_seed_window()
    part_d_fragment_range()
    part_e_calendar_ranges()
    npass = sum(1 for _, ok in results if ok)
    print(f"\n{npass}/{len(results)} checks passed")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
