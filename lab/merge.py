#!/usr/bin/env python3
"""merge.py — data layer for the unified collector-dash (P4, the control node).

Merges BOTH lanes' proxy audit logs (laneA .231 + laneB .234) into one
in-RAM view for collect.py. STRICTLY READ-ONLY, twice over:

  * the lane boxes are never written to — every remote command is
    `stat`/`tail`/`cat`/`grep`/`zcat` over ssh (no redirection, no temp
    files, no service touches);
  * this node keeps NO durable copy — records live in bounded ring buffers
    and die with the process (disk was at 93 % when P4 was scoped; the
    handoff §15 design says "view-layer merge, zero storage").

Transport: one ssh call per lane per poll cycle (~2 s) over a persistent
ControlMaster connection (socket under the unit's RuntimeDirectory). The
remote command computes the box-local date, stats today's requests file and
tails from the last consumed byte offset. The marker line carries
(size, inode, mtime) — lab R2 (ARCHITECTURE-STUDY §3.1):

    f='.../requests-$(date +%Y%m%d).jsonl'; s=$(stat -c %s "$f" ...);
    i=$(stat -c %i "$f" ...); m=$(stat -c %Y "$f" ...);
    printf 'CDASH %s %s %s %s\n' "$s" "$i" "$m" "$f"; [ s > OFF ] && tail -c +OFF+1 "$f"

Rotation (size < offset, or the date-stamped path changed) resets the
offset and re-reads the fresh file. REPLACEMENT/TRUNCATION under a STABLE
path (new inode, size shrink, or mtime going backwards — e.g. an external
purge rebuild via os.replace) additionally CLEARS the RAM ring + seen-set
and reseeds from the file, so purged records stop showing WITHOUT a
collector restart. A trailing partial line is held in a carry buffer until
its newline arrives. Records are deduplicated by rid. A date-stamped path
change (midnight rotation) does NOT clear the ring — yesterday's records
are still valid audit history.

Detail lookups (rid -> record) stream a `grep -F` over ssh, newest day
first, bounded to 3 days, first match wins — same needle discipline as
logs.py `_stream_rid` (the proxy writer uses json.dumps defaults, so the
needle is '"rid": "<v>"' with the space).

`MODE=local` (COLLECT_LANE_n_MODE=local) swaps the ssh backend for direct
reads of a local directory with the same layout — test-only, exercised by
test_collect.py; production lanes are always ssh mode.
"""
from __future__ import annotations
import collections
import datetime
import json
import os
import re
import subprocess
import threading
import time
import urllib.request

import logs as logmod

# Seed window: how many days of lane log files the collector reads FULLY at
# startup (env-tunable). 31 = the whole current month, so the range views and
# the Stats tab are honest beyond today — the ring used to span yesterday+
# today only (2026-12-07 decision). The ring stays bounded by ring_max.
SEED_DAYS = int(os.environ.get("COLLECT_SEED_DAYS", "31"))

RIDGE_RE = re.compile(r"^CDASH (\d+) (\S+)$")            # legacy 2-field marker
RIDGE_RE4 = re.compile(r"^CDASH (\d+) (\d+) (\d+) (\S+)$")  # lab 4-field marker
RID_SAFE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")   # rids are obs-… hex; validated before any interpolation
MARK = "CDASH"


def _parse_marker(head):
    """Parse a CDASH marker line -> (size, inode, mtime, path).

    Lab 4-field form (CDASH <size> <inode> <mtime> <path>) lets the tailer
    notice os.replace-style file REPLACEMENT (new inode under the same
    date-stamped path — e.g. purge-monitor-records.py's quiescent rebuild),
    not just truncation (size < offset). The legacy 2-field form still
    parses (inode/mtime None => size-only detection, the pre-R2 behaviour),
    so fake-runner tests and any old marker keep working."""
    s = head.decode("utf-8", "replace") if isinstance(head, bytes) else head
    m = RIDGE_RE4.match(s)
    if m:
        return int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4)
    m = RIDGE_RE.match(s)
    if m:
        return int(m.group(1)), None, None, m.group(2)
    return None


def _ts(r):
    """Parsed ts for window/sort logic; unparseable -> now (kept, never dropped)."""
    try:
        return datetime.datetime.fromisoformat(r.get("ts") or "")
    except Exception:
        return datetime.datetime.now().astimezone()


class LaneTail:
    """Incremental read-only tail of ONE lane's requests JSONL into a ring."""

    def __init__(self, name, host=None, log_dir=None, mode="ssh",
                 ssh_user="ssh-user", ssh_key=None, ctl_dir=None,
                 ring_max=20000, runner=None, poll_s=2.0,
                 short=None, health_url=None, metrics_url=None):
        self.name = name
        self.short = short or name.split()[0] if name else name
        self.health_url = health_url
        self.metrics_url = metrics_url
        # windowed cache-rate sampling (engine /metrics passthrough):
        # deque of (epoch, a, b) — flavors: vllm (hits, queries) /
        # sglang (prompt_sum, uncached_sum). Read-only, RAM-bounded.
        self.metrics = collections.deque(maxlen=600)
        self.metrics_lock = threading.Lock()
        self.cache_flavor = None
        self.metrics_errors = 0
        self.host = host
        self.log_dir = log_dir
        self.mode = mode
        self.ssh_user = ssh_user
        self.ssh_key = ssh_key
        self.ctl_dir = ctl_dir
        self.poll_s = poll_s
        self.ring = collections.deque(maxlen=ring_max)
        # LAB FIX (2026-12-06, "deque mutated during iteration"): the poller
        # thread appends to self.ring while request handlers iterate it; a bare
        # deque raises RuntimeError mid-iteration (collector 500s on /frag/
        # requests + /). Guard every append + read with ring_lock and hand
        # readers a snapshot. Upstream-fix candidate — vendored merge.py is
        # never edited in place (PROVENANCE sync contract).
        self.ring_lock = threading.Lock()
        self.seen = set()
        self.off = 0
        self.carry = b""
        self.last_path = None
        # LAB R2 (ARCHITECTURE-STUDY §3.1): (inode, mtime) of the last
        # consumed source file. A change under a STABLE path (or size shrink /
        # mtime going backwards) means the file was replaced or truncated
        # (e.g. purge-monitor-records.py's os.replace rebuild) -> rebuild the
        # ring instead of leaving stale records until restart. None = legacy
        # marker (size-only detection, pre-R2 behaviour).
        self.last_inode = None
        self.last_mtime = None
        self.rebuilds = 0
        self.last_error = None
        self.last_ok_mono = None
        self.refreshes = 0
        self.errors = 0
        self.runner = runner            # injectable: fn(remote_cmd, timeout) -> (rc, out, err)

    def _ring_snap(self, reverse=True):
        """Snapshot of the ring taken under ring_lock. Readers must NEVER
        iterate the live deque (that is the mutated-during-iteration race);
        they iterate this copy instead. reverse=True => newest-first."""
        with self.ring_lock:
            return list(reversed(self.ring)) if reverse else list(self.ring)

    def _source_replaced(self, size, inode, mtime, path):
        """LAB R2: True when the source file was REPLACED or TRUNCATED under
        a STABLE date path (new inode / size below the consumed offset /
        mtime going backwards). A date-stamped path change (midnight
        rotation) is NOT a replacement — the ring keeps its history."""
        if self.last_path is None or path != self.last_path:
            return False
        if (inode is not None and self.last_inode is not None
                and inode != self.last_inode):
            return True
        if size < self.off:
            return True
        if (mtime is not None and self.last_mtime is not None
                and mtime < self.last_mtime):
            return True
        return False

    def _ring_rebuild(self):
        """LAB R2: drop every buffered record because the source was rebuilt
        underneath us. The mutation itself happens under ring_lock (SWMR
        discipline, §2.2); readers keep iterating their own snapshots."""
        with self.ring_lock:
            self.ring.clear()
            self.seen.clear()
        self.off = 0
        self.carry = b""
        self.rebuilds += 1

    # -- ssh plumbing --
    def _ssh_prefix(self):
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5",
               "-o", "StrictHostKeyChecking=yes",
               "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"]
        if self.ssh_key:
            cmd += ["-i", self.ssh_key]
        if self.ctl_dir:
            cp = os.path.join(self.ctl_dir, "ssh-%h")
            cmd += ["-o", f"ControlPath={cp}", "-o", "ControlMaster=auto",
                    "-o", "ControlPersist=600"]
        return cmd

    def _run_ssh(self, remote, timeout=12):
        target = f"{self.ssh_user}@{self.host}"
        # Run the script via `bash -s` over STDIN: the remote LOGIN shell must
        # never interpret the bash syntax. A fish login shell broke this on
        # the 4070 Ti lane (.49, 2026-12-07: 'bad marker b'' — the remote
        # command died in fish, ssh still rc=0). Login-shell independent now.
        full = self._ssh_prefix() + [target, "bash -s"]
        try:
            p = subprocess.run(full, capture_output=True, timeout=timeout,
                               input=remote.encode())
            return p.returncode, p.stdout, p.stderr.decode("utf-8", "replace")
        except subprocess.TimeoutExpired:
            return 124, b"", "timeout"
        except OSError as e:
            return 127, b"", str(e)

    def _fetch(self, remote, timeout=12):
        return (self.runner or self._run_ssh)(remote, timeout)

    # -- remote commands (read-only by construction) --
    def _cmd_refresh(self, off):
        # date computed ON THE BOX; marker line first, then raw new bytes.
        # LAB R2: marker carries (size, inode, mtime) — replacement detection.
        return (f"f='{self.log_dir}/requests-'$(date +%Y%m%d)'.jsonl'; "
                f"s=$(stat -c %s \"$f\" 2>/dev/null || echo 0); "
                f"i=$(stat -c %i \"$f\" 2>/dev/null || echo 0); "
                f"m=$(stat -c %Y \"$f\" 2>/dev/null || echo 0); "
                f"printf '{MARK} %s %s %s %s\\n' \"$s\" \"$i\" \"$m\" \"$f\"; "
                f"if [ \"$s\" -gt {off} ]; then tail -c +{off + 1} \"$f\"; fi")

    def _cmd_full(self, days_back):
        # NB: the $(date …) substitution must stay OUTSIDE the single quotes
        # (hit in production 2026-12-06: quoted -> literal filename -> size 0)
        d = "$(date +%Y%m%d)" if not days_back else f"$(date -d '-{days_back} day' +%Y%m%d)"
        return (f"f='{self.log_dir}/requests-'{d}'.jsonl'; "
                f"s=$(stat -c %s \"$f\" 2>/dev/null || echo 0); "
                f"i=$(stat -c %i \"$f\" 2>/dev/null || echo 0); "
                f"m=$(stat -c %Y \"$f\" 2>/dev/null || echo 0); "
                f"printf '{MARK} %s %s %s %s\\n' \"$s\" \"$i\" \"$m\" \"$f\"; "
                f"cat \"$f\" 2>/dev/null || true")

    def _cmd_search(self, kind, rid):
        """grep -F the needle across the last 3 days (plain + gz), newest first."""
        needle = '"rid": "' + rid + '"'
        parts = []
        for back in (0, 1, 2):
            d = "$(date +%Y%m%d)" if not back else f"$(date -d '-{back} day' +%Y%m%d)"
            parts.append(f"'{self.log_dir}/{kind}-'{d}'.jsonl'")
            parts.append(f"'{self.log_dir}/{kind}-'{d}'.jsonl.gz'")
        files = " ".join(parts)
        return (f"for f in {files}; do [ -f \"$f\" ] || continue; "
                f"case \"$f\" in *.gz) L=zcat ;; *) L=cat ;; esac; "
                f"H=$($L \"$f\" 2>/dev/null | grep -F '{needle}' | head -1); "
                f"if [ -n \"$H\" ]; then printf '{MARK} %s %s\\n' 1 \"$f\"; printf '%s\\n' \"$H\"; exit 0; fi; "
                f"done; exit 1")

    # -- consumption --
    def _consume(self, size, path, data, inode=None, mtime=None):
        if self.last_path is not None and path != self.last_path:
            self.off = 0            # date-stamped file changed -> full re-read
            self.carry = b""
        if size < self.off:
            self.off = 0            # truncated/rotated underneath us
            self.carry = b""
        self.last_path = path
        if inode is not None:
            self.last_inode = inode
        if mtime is not None:
            self.last_mtime = mtime
        self.off += len(data)
        buf = self.carry + data
        lines = buf.split(b"\n")
        self.carry = lines.pop()    # trailing partial line (b"" when complete)
        if len(self.carry) > 16 * 1024 * 1024:
            self.carry = b""        # pathological guard — never expected
        for ln in lines:
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            rid = r.get("rid")
            if rid:
                if rid in self.seen:
                    continue
                self.seen.add(rid)
            with self.ring_lock:
                self.ring.append(r)
        if len(self.seen) > 4 * self.ring.maxlen:
            with self.ring_lock:
                self.seen = {r.get("rid") for r in self.ring if r.get("rid")}

    def seed(self):
        return self.local_seed() if self.mode == "local" else self._seed_ssh()

    def _seed_ssh(self):
        """Initial fill: the last SEED_DAYS days, full files, oldest first.
        Cheap: metadata files are KB-MB. Gives the prev-window KPI deltas
        something to chew on AND makes ranges beyond today honest."""
        ok = True
        for back in range(SEED_DAYS - 1, -1, -1):
            rc, out, err = self._fetch(self._cmd_full(back), timeout=20)
            if rc != 0:
                self.errors += 1
                self.last_error = f"seed rc={rc}: {err.strip()[:200]}"
                ok = False
                continue
            head, _, rest = out.partition(b"\n")
            parsed = _parse_marker(head)
            if parsed is None:
                self.errors += 1
                self.last_error = f"seed: bad marker {head[:80]!r}"
                ok = False
                continue
            size, inode, mtime, path = parsed
            self._consume(size, path, rest, inode=inode, mtime=mtime)
            if back == 0:
                self.off = size      # start incremental from EOF of today
                self.carry = b""
        self.last_error = None if ok else self.last_error
        return ok

    def refresh(self):
        return self.local_refresh() if self.mode == "local" else self._refresh_ssh()

    def _refresh_ssh(self):
        """One incremental cycle. Returns True on success."""
        rc, out, err = self._fetch(self._cmd_refresh(self.off))
        if rc != 0:
            self.errors += 1
            self.last_error = f"rc={rc}: {err.strip()[:200]}"
            return False
        head, _, rest = out.partition(b"\n")
        parsed = _parse_marker(head)
        if parsed is None:
            self.errors += 1
            self.last_error = f"bad marker {head[:80]!r}"
            return False
        size, inode, mtime, path = parsed
        replaced = self._source_replaced(size, inode, mtime, path)
        if replaced or size < self.off or (self.last_path and path != self.last_path):
            if replaced:
                # LAB R2: the file was replaced/truncated under a stable path
                # (e.g. purge-monitor-records.py's os.replace rebuild) — every
                # buffered record is stale: clear ring + seen, reseed below.
                self._ring_rebuild()
            # rotation: the tail bytes we just got belong to the old file —
            # drop them and re-read the fresh one in this same cycle
            rc2, out2, err2 = self._fetch(self._cmd_refresh(0))
            if rc2 != 0:
                self.errors += 1
                self.last_error = f"rotation re-read rc={rc2}: {err2.strip()[:200]}"
                return False
            head2, _, rest2 = out2.partition(b"\n")
            parsed2 = _parse_marker(head2)
            if parsed2 is None:
                self.errors += 1
                self.last_error = "rotation re-read: bad marker"
                return False
            size2, inode2, mtime2, path2 = parsed2
            self.off = 0
            self.carry = b""
            self._consume(size2, path2, rest2, inode=inode2, mtime=mtime2)
        else:
            self._consume(size, path, rest, inode=inode, mtime=mtime)
        self.refreshes += 1
        self.last_error = None
        self.last_ok_mono = time.monotonic()
        return True

    # -- detail lookup (ring first, then bounded ssh grep) --
    def search_rid(self, kind, rid):
        return self.local_search(kind, rid) if self.mode == "local" else self._search_ssh(kind, rid)

    def _search_ssh(self, kind, rid):
        if not RID_SAFE_RE.match(rid or ""):
            return None
        for r in self._ring_snap():
            if r.get("rid") == rid and kind == "requests":
                return r
        rc, out, err = self._fetch(self._cmd_search(kind, rid), timeout=25)
        if rc != 0:
            return None
        _, _, rest = out.partition(b"\n")
        for ln in rest.split(b"\n"):
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:
                continue
            if r.get("rid") == rid:
                return r
        return None

    # -- local (test-only) backend --
    def _local_path(self, kind, back=0, gz=False):
        d = (datetime.date.today() - datetime.timedelta(days=back)).strftime("%Y%m%d")
        suffix = ".jsonl.gz" if gz else ".jsonl"
        return os.path.join(self.log_dir, f"{kind}-{d}{suffix}")

    def local_seed(self):
        ok = True
        for back in range(SEED_DAYS - 1, -1, -1):
            p = self._local_path("requests", back)
            inode = mtime = None
            try:
                st = os.stat(p)
                inode, mtime = st.st_ino, int(st.st_mtime)
            except OSError:
                pass
            try:
                with open(p, "rb") as f:
                    data = f.read()
            except OSError:
                data = b""
            self._consume(len(data), p, data, inode=inode, mtime=mtime)
            if back == 0:
                self.off = len(data)
                self.carry = b""
        self.last_error = None
        return ok

    def local_refresh(self):
        p = self._local_path("requests")
        try:
            st = os.stat(p)
        except OSError:
            st = None
        if st is None:
            self.refreshes += 1
            self.last_error = None
            self.last_ok_mono = time.monotonic()
            return True
        inode, mtime = st.st_ino, int(st.st_mtime)
        if self._source_replaced(st.st_size, inode, mtime, p):
            # LAB R2: replacement/truncation under a stable path -> rebuild
            self._ring_rebuild()
        if st.st_size < self.off or (self.last_path and self.last_path != p):
            self.off = 0
            self.carry = b""
        if st.st_size > self.off:
            with open(p, "rb") as f:
                f.seek(self.off)
                self._consume(st.st_size, p, f.read(), inode=inode, mtime=mtime)
        self.refreshes += 1
        self.last_error = None
        self.last_ok_mono = time.monotonic()
        return True

    def local_search(self, kind, rid):
        if not RID_SAFE_RE.match(rid or ""):
            return None
        for r in self._ring_snap():
            if r.get("rid") == rid and kind == "requests":
                return r
        needle = '"rid": "' + rid + '"'
        for back in (0, 1, 2):
            for gz in (False, True):
                p = self._local_path(kind, back, gz)
                if not os.path.exists(p):
                    continue
                import gzip as _gz
                opener = _gz.open if gz else open
                try:
                    with opener(p, "rt", encoding="utf-8", errors="replace") as f:
                        for line in f:
                            if needle in line:
                                try:
                                    r = json.loads(line)
                                except Exception:
                                    continue
                                if r.get("rid") == rid:
                                    return r
                except OSError:
                    continue
        return None

    # -- windowed cache-rate sampling (engine /metrics passthrough) --
    def sample_metrics(self, fetch=None):
        """One read-only scrape of the lane engine's /metrics into a
        timestamped counter pair. Flavors: vllm (prefix_cache hits/queries
        totals), flare (flare_cache_hits_total / flare_cache_lookups_total —
        same hit/query math as vllm), or sglang (prompt_tokens /
        uncached_prompt_tokens histogram sums). Failures only bump
        metrics_errors — never lane health."""
        url = self.metrics_url
        if not url:
            return False
        try:
            if fetch is not None:
                text = fetch(url)
            else:
                with urllib.request.urlopen(url, timeout=3) as r:
                    text = r.read().decode("utf-8", "replace")
        except Exception:
            self.metrics_errors += 1
            return False
        hits = queries = prompt = uncached = None
        f_hits = f_lookups = None
        for line in text.splitlines():
            if not line or line[0] == "#":
                continue
            name = line.split("{", 1)[0].split(" ", 1)[0]
            try:
                v = float(line.rsplit(" ", 1)[1])
            except Exception:
                continue
            if name == "vllm:prefix_cache_hits_total":
                hits = (hits or 0.0) + v
            elif name == "vllm:prefix_cache_queries_total":
                queries = (queries or 0.0) + v
            elif name == "flare_cache_hits_total":
                f_hits = (f_hits or 0.0) + v
            elif name == "flare_cache_lookups_total":
                f_lookups = (f_lookups or 0.0) + v
            elif name == "sglang:prompt_tokens_histogram_sum":
                prompt = (prompt or 0.0) + v
            elif name == "sglang:uncached_prompt_tokens_histogram_sum":
                uncached = (uncached or 0.0) + v
        if hits is not None and queries is not None:
            pair, flavor = (hits, queries), "vllm"
        elif f_hits is not None and f_lookups is not None:
            pair, flavor = (f_hits, f_lookups), "flare"
        elif prompt is not None and uncached is not None:
            pair, flavor = (prompt, uncached), "sglang"
        else:
            self.metrics_errors += 1
            return False
        if self.cache_flavor is None:
            self.cache_flavor = flavor
        with self.metrics_lock:
            self.metrics.append((time.time(), pair[0], pair[1]))
        return True

    def cache_window(self, window_s):
        """Windowed cache-hit rate from the sampled counters:
        vllm -> d(hits)/d(queries); sglang -> 1 - d(uncached)/d(prompt).
        Returns {rate, hit, prompt, samples} or None when not computable."""
        with self.metrics_lock:
            s = list(self.metrics)
        if not s:
            return None
        win = [x for x in s if x[0] >= time.time() - window_s] or s[-1:]
        if len(win) < 2:
            return None
        a, b = win[0], win[-1]
        if self.cache_flavor in ("vllm", "flare"):
            hit = b[1] - a[1]
            prompt = b[2] - a[2]
        else:
            prompt = b[1] - a[1]
            hit = prompt - (b[2] - a[2])
        if hit < 0 or prompt <= 0:
            # negative delta = engine counter reset (restart mid-window) —
            # honest "—" instead of a nonsense negative rate (2026-12-11 review)
            return None
        return {"rate": hit / prompt, "hit": hit, "prompt": prompt,
                "samples": len(win)}


class MergedStore:
    """Store interface consumed by render.py / collect.py, backed by the
    per-lane rings. Implements the same query surface as logs.LogStore for
    the methods the views use (scan_meta / aggregates / owners / rid lookups).
    Depth is RAM-bounded by design — full history stays on the lane boxes
    (per-box dashboards + jq recipes, runbook §4w)."""

    def __init__(self, lanes):
        self.lanes = lanes

    def _recs(self):
        for ln in self.lanes:
            yield from ln._ring_snap(reverse=False)

    def ring_oldest(self):
        """Oldest record ts across the lane rings (aware dt, or None).
        Coverage-banner input: compares against a range start to say
        whether the ring actually spans it."""
        best = None
        for ln in self.lanes:
            for r in ln._ring_snap():
                t = _ts(r)
                if t is not None and (best is None or t < best):
                    best = t
        return best

    def scan_meta(self, days, owner=None, status=None, auth=None, path_sub=None,
                  ip_sub=None, q=None, model=None, engine=None, back=0,
                  since=None, until=None):
        now = datetime.datetime.now().astimezone()
        hi = until if until is not None else (
            now - datetime.timedelta(days=back) if back else None)
        # `since`/`until` (aware dt) override the rolling window — calendar-
        # anchored ranges (2026-12-08: "today" = [00:00, now), not rolling 24 h)
        lo = since if since is not None else (hi or now) - datetime.timedelta(days=days)
        q_l = (q or "").lower()
        out = []
        for r in self._recs():
            t = _ts(r)
            if t < lo:
                continue
            if hi and t >= hi:
                continue
            if owner and r.get("owner") != owner:
                continue
            st = r.get("http_status")
            if status:
                band = status[0]
                try:
                    st_i = int(st)
                except (TypeError, ValueError):
                    continue
                if str(st_i)[0] != band:
                    continue
            if auth and r.get("auth") != auth:
                continue
            if model and r.get("model") != model:
                continue
            if engine and r.get("engine") != engine:
                continue
            if path_sub and path_sub not in (r.get("path") or ""):
                continue
            if ip_sub and ip_sub not in (r.get("client_ip") or ""):
                continue
            if q_l:
                hay = " ".join(str(r.get(k) or "") for k in
                               ("rid", "vllm_id", "sess", "owner", "key_id")).lower()
                if q_l not in hay:
                    continue
            out.append(r)
        out.sort(key=_ts, reverse=True)
        return out

    def aggregates(self, recs):
        return logmod.aggregate_records(recs)

    def window_totals(self, days, back=0):
        return self.aggregates(self.scan_meta(days, back=back))

    def owners(self, days):
        seen = set()
        for r in self._recs():
            o = r.get("owner")
            if o:
                seen.add(o)
        return sorted(seen)

    def engines(self, days=None):
        seen = set()
        for r in self._recs():
            e = r.get("engine")
            if e:
                seen.add(e)
        return sorted(seen)

    def meta_by_rid(self, rid):
        for ln in self.lanes:
            r = ln.search_rid("requests", rid)
            if r:
                return r
        return None

    def body_by_rid(self, rid):
        for ln in self.lanes:
            r = ln.search_rid("bodies", rid)
            if r:
                return r
        return None

    def stats(self):
        """Per-lane healthz/health-page tiles."""
        out = []
        for ln in self.lanes:
            snap = ln._ring_snap()
            last_ts = snap[0].get("ts") if snap else None
            with ln.ring_lock:
                nrec = len(ln.ring)
            out.append({"name": ln.name, "host": ln.host, "mode": ln.mode,
                        "records": nrec, "last_record_ts": last_ts,
                        "ssh_ok": ln.last_error is None,
                        "last_error": ln.last_error,
                        "refreshes": ln.refreshes, "errors": ln.errors,
                        "rebuilds": ln.rebuilds})
        return out

    def cache_window_totals(self, window=None):
        """Merged windowed cache rate across lanes (feeds the Cached KPI sub):
        per-lane window deltas summed. {per_lane, hit, prompt, rate}."""
        window = window or getattr(self, "cache_window_s", 300)
        pairs = [(ln, ln.cache_window(window)) for ln in self.lanes]
        pairs = [(ln, w) for ln, w in pairs if w]
        if not pairs:
            return {"per_lane": [], "hit": 0.0, "prompt": 0.0, "rate": None}
        hit = sum(w["hit"] for _ln, w in pairs)
        prompt = sum(w["prompt"] for _ln, w in pairs)
        return {"per_lane": [{"name": ln.short, "rate": w["rate"]}
                             for ln, w in pairs],
                "hit": hit, "prompt": prompt,
                "rate": (hit / prompt) if prompt > 0 else None}
