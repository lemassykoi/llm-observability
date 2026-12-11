#!/usr/bin/env python3
"""purge-monitor-records.py — audited one-shot purge of MONITORING-ONLY records
from a lane's daily requests JSONL. Follows the laneB purge-flood-20261206
pattern: backup -> dry-run count gate -> quiescent byte-verbatim rebuild ->
canary. Kept lines are preserved BYTE-verbatim (the dash's rid needle depends
on json.dumps spacing). The proxy appends per record with open(path,"a")
(no persistent fd), so os.replace is append-safe; a stat-compare retry loop
handles appends landing mid-rebuild.

PURGE predicate (monitoring-only — never real LLM usage):
    auth == "open"                                  (open passthroughs /metrics, /v1/models)
    OR owner in TOOL_OWNERS                         (retired tool identities' records)
    OR (auth == "bad-key" AND path == "/health")    (pre-fix tool flood)
KEEP: every other record (all inference-path traffic, incl. real rejects/drills).

Usage: purge-monitor-records.py <requests-YYYYMMDD.jsonl> [--force]
Dry-run by default (prints counts + breakdown); --force applies.
"""
import hashlib
import json
import os
import pwd
import sys
import time

TOOL_OWNERS = {"spark-dashboard", "vllm-monitor"}
# Paths that carry real LLM client activity. A bad-key/401 on anything OTHER
# than these is monitoring/infra noise (e.g. the Strata webUI polling /mcp,
# the retired spark-dashboard /health floods); a bad-key ON these is a real
# missed client and is kept (audit value).
INFERENCE_PATHS = {"/v1/chat/completions", "/v1/completions", "/v1/embeddings"}
MAX_TRIES = 6


def purgeable(r):
    if r.get("auth") == "open":
        return True
    if r.get("owner") in TOOL_OWNERS:
        return True
    if r.get("auth") == "bad-key" and (r.get("path") or "") not in INFERENCE_PATHS:
        return True
    return False


def split(data):
    kept, purged, breakdown = [], [], {}
    for line in data.decode("utf-8", "replace").splitlines(keepends=True):
        if not line.strip():
            continue
        try:
            r = json.loads(line)
        except Exception:
            kept.append(line)          # unparseable: keep byte-verbatim
            continue
        if purgeable(r):
            purged.append(line)
            k = (r.get("auth"), r.get("owner"), r.get("path"))
            breakdown[k] = breakdown.get(k, 0) + 1
        else:
            kept.append(line)
    return kept, purged, breakdown


def main():
    path = sys.argv[1]
    force = "--force" in sys.argv

    st0 = os.stat(path)
    with open(path, "rb") as f:
        data = f.read()
    sha_before = hashlib.sha256(data).hexdigest()

    bak = path + ".pre-monitorpurge-" + time.strftime("%Y%m%d%H%M%S")
    with open(bak, "wb") as f:
        f.write(data)
    os.chmod(bak, 0o600)

    kept, purged, breakdown = split(data)
    print(f"backup : {bak}  (sha256 {sha_before[:16]}...)")
    print(f"total {len(kept) + len(purged)}   purge {len(purged)}   keep {len(kept)}")
    for k, n in sorted(breakdown.items(), key=lambda x: -x[1]):
        print(f"   purge {n:6d}  auth={k[0]} owner={k[1]} path={k[2]}")

    if not force:
        print("DRY-RUN — re-run with --force to apply")
        return 0

    llm = pwd.getpwnam("llmproxy")
    out = path + ".purge.tmp"
    applied = False
    for attempt in range(1, MAX_TRIES + 1):
        with open(out, "w", encoding="utf-8") as f:
            f.write("".join(kept))
        os.chmod(out, 0o644)
        os.chown(out, llm.pw_uid, llm.pw_gid)
        st1 = os.stat(path)
        if (st1.st_size, st1.st_mtime_ns) == (st0.st_size, st0.st_mtime_ns):
            os.replace(out, path)
            applied = True
            print(f"applied on attempt {attempt}: purged {len(purged)}, kept {len(kept)}")
            break
        # proxy appended mid-rebuild: re-read and redo
        print(f"attempt {attempt}: file changed during read (proxy appended) — retrying")
        with open(path, "rb") as f:
            data = f.read()
        st0 = os.stat(path)
        kept, purged, breakdown = split(data)

    if not applied:
        print("FAILED to reach a quiescent window — no change applied (backup intact)")
        return 1

    st2 = os.stat(path)
    print(f"canary: size={st2.st_size} uid={st2.st_uid} gid={st2.st_gid} mode={oct(st2.st_mode & 0o777)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
