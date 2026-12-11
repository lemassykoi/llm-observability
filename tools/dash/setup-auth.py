#!/usr/bin/env python3
"""setup-auth.py — generate the dashboard basic-auth credential ON the lane box.

The plaintext password NEVER transits agent/chat/tool output: it is written only
to /etc/coreme-llm-dash/INITIAL-PASS (0600 root) for the OPERATOR to read on the
machine, use once in the browser, then shred. The auth file keeps only
`user$salt_hex$scrypt_hex` (0640 root:lldash) — dash.py verifies against it.

Usage (on .231, as root):
    sudo python3 /opt/coreme-llm-dash/setup-auth.py [--user dash]
Then:  sudo cat /etc/coreme-llm-dash/INITIAL-PASS   (operator's terminal, once)
       ... log in at http://192.0.2.231/ ...
       sudo shred -u /etc/coreme-llm-dash/INITIAL-PASS
Rotation: re-run with --force (SIGHUP the dash unit after, or restart it).
"""
import argparse
import hashlib
import os
import secrets
import sys

ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
ap.add_argument("--user", default="dash")
ap.add_argument("--group", default="lldash",
                help="group that may read the hash file (node collector-dash: user)")
ap.add_argument("--file", default="/etc/coreme-llm-dash/htpasswd")
ap.add_argument("--plain-out", default="/etc/coreme-llm-dash/INITIAL-PASS")
ap.add_argument("--force", action="store_true", help="overwrite an existing auth file")
args = ap.parse_args()

if os.path.exists(args.file) and not args.force:
    print(f"REFUSING: {args.file} exists — re-run with --force to rotate "
          "(the old password keeps working until the dash unit reloads)", file=sys.stderr)
    sys.exit(1)

pw = secrets.token_urlsafe(18)          # 24 chars, high entropy
salt = os.urandom(16)
h = hashlib.scrypt(pw.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)

os.makedirs(os.path.dirname(os.path.abspath(args.file)), exist_ok=True)
tmp = args.file + ".tmp"
with open(tmp, "w") as f:
    f.write(f"{args.user}${salt.hex()}${h.hex()}\n")
os.chmod(tmp, 0o640)
os.replace(tmp, args.file)
try:
    import grp
    os.chown(args.file, 0, grp.getgrnam(args.group).gr_gid)
except (KeyError, PermissionError, OSError):
    pass

fd = os.open(args.plain_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    f.write(pw + "\n")

print(f"auth file written: {args.file} (hash only, 0640 root:lldash)")
print(f"PLAINTEXT at: {args.plain_out} (0600 root) — read it ON the machine, "
      "log in once, then: sudo shred -u " + args.plain_out)
print("the password never appeared in any output of this script")
