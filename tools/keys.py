#!/usr/bin/env python3
"""keys.py — key-table CLI for the LLM observability proxy.

Table: --file / $LP_KEYS_FILE (default /etc/coreme-llm-proxy/keys.json, 0640
root:llmproxy). Plaintext keys are NEVER printed: `add` writes the plaintext to
a one-shot issued file (0600) that the distribution step blind-pipes to the
client, then `burn` deletes it. Logs and this CLI only ever carry key_id.

Commands:
  list                             table view (key_id/owner/hosts/enabled/issued/expires/capture)
  add <owner> [--hosts a,b] [--no-capture] [--expires YYYY-MM-DD] [--out PATH]
                                   generate + append a row; plaintext -> --out
                                   (default <issued-dir>/<key_id>.key, 0600);
                                   prints key_id + out path ONLY
  burn <key_id>                    delete the issued plaintext file (after distribution)
  revoke <key_id>                  enabled=false  (next request with it: 403)
  enable <key_id>                  enabled=true
  purge <key_id>                   delete the row (refuses while an issued file
                                   exists — burn first)
  verify                           read a bearer from STDIN; print its key_id or
                                   NO-MATCH (never echoes the bearer)
  reload                           systemctl reload coreme-llm-proxy (SIGHUP ->
                                   the proxy rereads the table; no restart, no
                                   dropped connections)

After every mutation the reload is attempted best-effort; if systemd is not
reachable the instruction is printed instead.
Atomic writes: tmp file + os.replace, mode 0640.
"""
from __future__ import annotations
import argparse
import datetime
import hashlib
import json
import os
import secrets
import subprocess
import sys

DEFAULT_TABLE = os.environ.get("LP_KEYS_FILE", "/etc/coreme-llm-proxy/keys.json")
DEFAULT_ISSUED_DIR = os.environ.get("LP_ISSUED_DIR", "/etc/coreme-llm-proxy/issued")
UNIT = os.environ.get("LP_PROXY_UNIT", "coreme-llm-proxy.service")


def _now():
    return datetime.date.today().isoformat()


def _sha(bearer: str) -> str:
    return hashlib.sha256(bearer.encode("utf-8", "replace")).hexdigest()


def load(path):
    if not os.path.exists(path):
        return {"keys": []}
    with open(path) as f:
        doc = json.load(f)
    if not isinstance(doc, dict) or not isinstance(doc.get("keys"), list):
        raise SystemExit(f"FATAL: {path} is not a valid key table")
    return doc


def save(path, doc):
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, indent=1)
        f.write("\n")
    os.chmod(tmp, 0o640)
    # Keep the table readable by the proxy user (llmproxy) on lane boxes:
    # os.replace would otherwise reset group ownership to the creating user's
    # primary group on EVERY mutation (bit us at first deploy 2026-12-06:
    # root:root 0640 -> proxy FATAL permission denied -> refusing to start).
    try:
        import grp
        os.chown(tmp, -1, grp.getgrnam("llmproxy").gr_gid)
    except (KeyError, PermissionError, OSError):
        pass   # off-lane box (tests): keep the creating user's group
    os.replace(tmp, path)


def find(doc, key_id):
    for r in doc["keys"]:
        if r.get("key_id") == key_id:
            return r
    raise SystemExit(f"NO-SUCH-KEY: {key_id}")


def try_reload():
    try:
        r = subprocess.run(["systemctl", "reload", UNIT],
                           capture_output=True, text=True, timeout=15)
        if r.returncode == 0:
            print(f"reload: {UNIT} signalled (SIGHUP)")
        else:
            print(f"reload FAILED ({r.stderr.strip() or r.returncode}) — run: "
                  f"sudo systemctl reload {UNIT}")
    except Exception as e:
        print(f"reload not attempted ({type(e).__name__}) — run: "
              f"sudo systemctl reload {UNIT}")


def cmd_list(args):
    doc = load(args.file)
    if not doc["keys"]:
        print("(empty table)")
        return
    print(f"{'key_id':<12} {'owner':<24} {'enabled':<8} {'capture':<8} "
          f"{'issued':<12} {'expires':<12} hosts")
    for r in sorted(doc["keys"], key=lambda r: r.get("issued", "")):
        print(f"{r.get('key_id',''):<12} {r.get('owner',''):<24} "
              f"{str(r.get('enabled', True)):<8} {str(r.get('capture', True)):<8} "
              f"{r.get('issued',''):<12} {str(r.get('expires') or '-'):<12} "
              f"{','.join(r.get('hosts') or [])}")


def cmd_add(args):
    if args.expires:
        datetime.date.fromisoformat(args.expires)   # validate or raise
    doc = load(args.file)
    bearer = "sk-coreme-" + secrets.token_urlsafe(32)
    key_id = "k-" + os.urandom(3).hex()
    hosts = [h.strip() for h in (args.hosts or "").split(",") if h.strip()]
    row = {
        "key_id": key_id,
        "sha256": _sha(bearer),
        "owner": args.owner,
        "hosts": hosts,
        "issued": _now(),
        "expires": args.expires,
        "enabled": True,
        "capture": not args.no_capture,
    }
    doc["keys"].append(row)
    save(args.file, doc)
    out = args.out or os.path.join(DEFAULT_ISSUED_DIR, key_id + ".key")
    os.makedirs(os.path.dirname(os.path.abspath(out)), mode=0o700, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(bearer + "\n")
    print(f"key_id={key_id} owner={args.owner} issued={_now()}")
    print(f"plaintext written to {out} (0600) — blind-pipe it to the client, "
          f"then: keys.py burn {key_id}")
    try_reload()


def cmd_burn(args):
    path = os.path.join(DEFAULT_ISSUED_DIR, args.key_id + ".key")
    if os.path.exists(path):
        os.unlink(path)
        print(f"burned {path}")
    else:
        print(f"no issued file for {args.key_id} (already burned?)")


def _mutate(args, fn):
    doc = load(args.file)
    r = find(doc, args.key_id)
    fn(r)
    save(args.file, doc)
    print(f"{args.key_id}: owner={r.get('owner')} -> "
          f"enabled={r.get('enabled')} expires={r.get('expires')}")
    try_reload()


def cmd_revoke(args):
    _mutate(args, lambda r: r.update(enabled=False))


def cmd_enable(args):
    _mutate(args, lambda r: r.update(enabled=True))


def cmd_purge(args):
    issued = os.path.join(DEFAULT_ISSUED_DIR, args.key_id + ".key")
    if os.path.exists(issued):
        raise SystemExit(f"REFUSED: issued plaintext still exists ({issued}) — "
                         f"burn it first")
    doc = load(args.file)
    before = len(doc["keys"])
    doc["keys"] = [r for r in doc["keys"] if r.get("key_id") != args.key_id]
    if len(doc["keys"]) == before:
        raise SystemExit(f"NO-SUCH-KEY: {args.key_id}")
    save(args.file, doc)
    print(f"{args.key_id}: row purged")
    try_reload()


def cmd_verify(_args):
    token = sys.stdin.read().strip()
    if not token:
        raise SystemExit("no bearer on stdin")
    doc = load(_args.file)
    h = _sha(token)
    for r in doc["keys"]:
        if r.get("sha256") == h:
            state = "ok" if r.get("enabled", True) else "DISABLED"
            exp = r.get("expires")
            if exp:
                try:
                    if datetime.date.today() > datetime.date.fromisoformat(str(exp)):
                        state = "EXPIRED"
                except Exception:
                    pass
            print(f"{r.get('key_id')} owner={r.get('owner')} state={state}")
            return
    print("NO-MATCH")


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--file", default=DEFAULT_TABLE, help="key table path")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("list")
    p = sub.add_parser("add")
    p.add_argument("owner")
    p.add_argument("--hosts", default="")
    p.add_argument("--no-capture", action="store_true")
    p.add_argument("--expires", default=None)
    p.add_argument("--out", default=None, help="issued-plaintext path (0600)")
    for name in ("burn", "revoke", "enable", "purge"):
        p = sub.add_parser(name)
        p.add_argument("key_id")
    sub.add_parser("verify")
    sub.add_parser("reload")

    args = ap.parse_args()
    {"list": cmd_list, "add": cmd_add, "burn": cmd_burn, "revoke": cmd_revoke,
     "enable": cmd_enable, "purge": cmd_purge, "verify": cmd_verify,
     "reload": lambda a: try_reload()}[args.cmd](args)


if __name__ == "__main__":
    main()
