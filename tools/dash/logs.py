#!/usr/bin/env python3
"""logs.py — read-only data layer for the coreme-llm-dash dashboard.

Reads the proxy's audit logs from LP/DASH_LOG_DIR (default /var/log/llm-proxy):
  requests-YYYYMMDD.jsonl   metadata records (one per request incl. rejects)
  bodies-YYYYMMDD.jsonl     body records (plain during the day)
  bodies-YYYYMMDD.jsonl.gz  body records (gzipped by housekeeping from the next day)

STRICTLY READ-ONLY: this module never writes anything. Per-file parse cache keyed
by (path, mtime, size); scans stream file-by-file and keep only filtered matches
so a 365-day range never materialises every record in RAM.
"""
from __future__ import annotations
import datetime
import glob
import gzip
import json
import os
import re
import time

DATE_RE = re.compile(r"^(requests|bodies)-(\d{8})(\.jsonl|\.jsonl\.gz)?$")


def aggregate_records(recs):
    """Token/state aggregates over a list of metadata records (module-level so
    the P4 merged store can reuse it without a LogStore instance)."""
    agg = {"n": len(recs), "prompt": 0, "completion": 0, "reasoning": 0,
           "cached": 0, "rejected": 0, "errors": 0, "captured": 0}
    for r in recs:
        u = r.get("usage") or {}
        agg["prompt"] += u.get("prompt_tokens") or 0
        agg["completion"] += u.get("completion_tokens") or 0
        agg["reasoning"] += u.get("reasoning_tokens") or 0
        agg["cached"] += u.get("cached_tokens") or 0
        if r.get("state") == "rejected":
            agg["rejected"] += 1
        elif r.get("state") == "error":
            agg["errors"] += 1
        if r.get("captured"):
            agg["captured"] += 1
    return agg


def _parse_ts(ts):
    try:
        return datetime.datetime.fromisoformat(ts)
    except Exception:
        return None


class LogStore:
    def __init__(self, log_dir, cache_max_files=8):
        self.log_dir = log_dir
        self.cache = {}          # path -> (mtime, size, [records])
        self.cache_max_files = cache_max_files

    # -- file discovery --
    def date_files(self, kind, days):
        """[(datestr, path)] for kind in (requests|bodies), newest first, within
        `days` (1 = today). Includes .gz bodies."""
        today = datetime.date.today()
        cutoff = (today - datetime.timedelta(days=days - 1)).strftime("%Y%m%d")
        out = []
        try:
            names = os.listdir(self.log_dir)
        except OSError:
            return out
        for name in names:
            m = DATE_RE.match(name)
            if not m or m.group(1) != kind:
                continue
            d = m.group(2)
            if d < cutoff or d > today.strftime("%Y%m%d"):
                continue
            out.append((d, os.path.join(self.log_dir, name)))
        out.sort(key=lambda t: t[0], reverse=True)
        return out

    # -- cached parse --
    def records(self, path):
        try:
            st = os.stat(path)
        except OSError:
            return []
        key = (st.st_mtime_ns, st.st_size)
        hit = self.cache.get(path)
        if hit and hit[0] == key:
            return hit[1]
        recs = []
        try:
            opener = gzip.open if path.endswith(".gz") else open
            with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        recs.append(json.loads(line))
                    except Exception:
                        continue
        except OSError:
            return []
        # cache with a size guard (pathological files stay uncached; the unit's
        # MemoryMax bounds us: metadata files are KB-MB, bodies stream via _stream_rid)
        if st.st_size < 64 * 1024 * 1024:
            if len(self.cache) >= self.cache_max_files:
                self.cache.pop(next(iter(self.cache)))
            self.cache[path] = (key, recs)
        return recs

    # -- metadata queries --
    def scan_meta(self, days, owner=None, status=None, auth=None, path_sub=None,
                  ip_sub=None, q=None, model=None, engine=None, back=0):
        """Filtered metadata records across the range, newest first.
        status: '2xx'|'4xx'|'5xx'|None(all); auth: exact value or None;
        engine: exact engine-label value or None (P4 multi-lane filter).
        back>0 shifts the window back N days (prev-window comparisons)."""
        hi = ((datetime.date.today() - datetime.timedelta(days=back)).strftime("%Y%m%d")
              if back else None)
        out = []
        q_l = (q or "").lower()
        for _d, path in self.date_files("requests", days + (back or 0)):
            if hi and _d > hi:
                continue
            for r in self.records(path):
                if owner and r.get("owner") != owner:
                    continue
                st = r.get("http_status")
                if status:
                    band = status[0]   # "2xx"->"2", "4xx"->"4", "5xx"->"5"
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
        out.sort(key=lambda r: r.get("ts") or "", reverse=True)
        return out

    def aggregates(self, recs):
        return aggregate_records(recs)

    def window_totals(self, days, back=0):
        """Aggregates for the `days`-long window ending `back` days ago
        (back=0 = current window; back=days = the preceding equal-length window)."""
        return self.aggregates(self.scan_meta(days, back=back))

    def owners(self, days):
        seen = {}
        for _d, path in self.date_files("requests", days):
            for r in self.records(path):
                o = r.get("owner")
                if o:
                    seen[o] = seen.get(o, 0) + 1
        return sorted(seen)

    def _stream_rid(self, kind, rid):
        """Memory-bounded rid lookup: stream lines, substring pre-filter BEFORE
        json.loads (the proxy writer uses json.dumps defaults -> '"rid": "<v>"'),
        hold only the match. Documented assumption: log format is fixed by the
        proxy; format drift would show as missing rids (fix the needle then)."""
        needle = '"rid": "' + rid + '"'
        for _d, path in self.date_files(kind, 365):
            opener = gzip.open if path.endswith(".gz") else open
            try:
                with opener(path, "rt", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        if needle not in line:
                            continue
                        try:
                            r = json.loads(line)
                        except Exception:
                            continue
                        if r.get("rid") == rid:
                            return r
            except OSError:
                continue
        return None

    def meta_by_rid(self, rid):
        return self._stream_rid("requests", rid)

    # -- body queries --
    def body_by_rid(self, rid):
        return self._stream_rid("bodies", rid)

    # -- health view helpers --
    def log_dir_stats(self):
        try:
            names = sorted(os.listdir(self.log_dir))
        except OSError as e:
            return {"error": str(e), "files": 0}
        total = 0
        per = {}
        for n in names:
            try:
                sz = os.path.getsize(os.path.join(self.log_dir, n))
            except OSError:
                sz = 0
            per[n] = sz
            total += sz
        try:
            du = os.statvfs(self.log_dir)
            disk = {"free_gb": round(du.f_bavail * du.f_frsize / 1e9, 1),
                    "total_gb": round(du.f_blocks * du.f_frsize / 1e9, 1)}
        except OSError:
            disk = {}
        last_ts = None
        todays = self.date_files("requests", 1)
        if todays:
            recs = self.records(todays[0][1])
            if recs:
                last_ts = recs[-1].get("ts")
        return {"files": len(names), "bytes": total, "disk": disk, "sizes": per,
                "last_record_ts": last_ts, "names": names}

    def readable(self):
        try:
            os.listdir(self.log_dir)
            return True
        except OSError:
            return False


def fmt_tokens(n):
    if n is None:
        return "—"
    return f"{n:,}"


def fmt_s(x, nd=1):
    if x is None:
        return "—"
    return f"{x:.{nd}f}s"
