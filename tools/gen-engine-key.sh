#!/usr/bin/env bash
# gen-engine-key.sh — generate the engine key file for the observability proxy.
# Run ON the lane box, as root. The key value is NEVER printed (fleet precedent:
# 11-30 serve-log echo leak). File: 0640 root:llmproxy — consumed by BOTH the
# serve script (docker --env-file -> vLLM VLLM_API_KEY) and the proxy
# (VM_PROVIDER_KEY_FILE -> injected as Authorization on every upstream call).
#
# Usage: sudo gen-engine-key.sh [dest]   (default /etc/coreme-llm-proxy/engine.env)
#        append --force to knowingly overwrite an existing file (rotation).
set -euo pipefail
DEST="${1:-/etc/coreme-llm-proxy/engine.env}"
FORCE="${2:-}"
if [ -e "$DEST" ] && [ "$FORCE" != "--force" ]; then
  echo "REFUSING: $DEST already exists — rotation is an operator decision; re-run with --force knowingly" >&2
  exit 1
fi
umask 077
mkdir -p "$(dirname "$DEST")"
python3 -c 'import secrets,sys; k="sk-engine-"+secrets.token_urlsafe(32); open(sys.argv[1],"w").write("VLLM_API_KEY="+k+"\nSGLANG_API_KEY="+k+"\n")' "$DEST"
chmod 640 "$DEST"
if getent group llmproxy >/dev/null 2>&1; then chown root:llmproxy "$DEST"; else chown root:root "$DEST"; fi
echo "engine key written to $DEST (0640, owner group llmproxy if present) — value never printed"
