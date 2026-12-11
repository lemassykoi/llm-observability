#!/usr/bin/env python3
"""gpu-textfile.py — nvidia-smi -> node_exporter textfile collector (.prom).

Lab R4 (ARCHITECTURE-STUDY §1.3): GPU telemetry for the engine-monitor tab
WITHOUT DCGM — DCGM targets datacenter SKUs; on GeForce/GB10-class GPUs its
field support is limited (no profiling counters, power can read 0). nvidia-smi
exists on every GPU box; a .prom file in the textfile directory is the
sanctioned node_exporter drop-in pattern.

Series (BOUNDED cardinality — engine + gpu index [+ gpu model] only; never
per-request labels, never owner/rid/key_id/client_ip — ARCHITECTURE-STUDY
§1.4/§4):

    llm_gpu_utilization_percent{gpu,engine}        gauge
    llm_gpu_memory_used_bytes{gpu,engine}          gauge   (MiB -> bytes)
    llm_gpu_memory_total_bytes{gpu,engine}         gauge   (MiB -> bytes)
    llm_gpu_temperature_celsius{gpu,engine}        gauge
    llm_gpu_power_draw_watts{gpu,engine}           gauge   (can read 0 on
                                                           GeForce — §1.3)
    llm_gpu_info{gpu,engine,gpu_model} 1           gauge   (constant 1)

N/A fields (GB10 unified memory reports memory.used/total = [N/A]) skip that
series for that GPU — never emit a fabricated value.

Failure semantics: nvidia-smi missing/failing -> keep the LAST GOOD file
(stale beats a gap in the TSDB), exit 1 so the timer unit shows the failure.

Env: GPU_TEXTFILE_DIR (default /var/lib/node_exporter/textfile-collector),
     GPU_TEXTFILE_ENGINE (label value; set per-box in the unit — the lane's
     PROXY_ENGINE_LABEL, e.g. "laneA vLLM" / "laneB Strata").

Usage: python3 gpu-textfile.py   (systemd oneshot; timer drives it)
"""
from __future__ import annotations
import os
import subprocess
import sys

OUT_DIR = os.environ.get("GPU_TEXTFILE_DIR",
                         "/var/lib/node_exporter/textfile-collector")
ENGINE = os.environ.get("GPU_TEXTFILE_ENGINE") or os.uname().nodename
OUT = os.path.join(OUT_DIR, "gpu.prom")
FIELDS = ["index", "name", "utilization.gpu", "memory.used",
          "memory.total", "temperature.gpu", "power.draw"]
MIB = 1024 * 1024


def _num(s):
    """csv field -> float or None (N/A, [N/A], empty, junk)."""
    s = (s or "").strip().strip("[]")
    if not s or s.upper() in ("N/A", "NOT SUPPORTED", "UNKNOWN"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _lbl(**kw):
    out = []
    for k, v in kw.items():
        v = str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        out.append(f'{k}="{v}"')
    return "{" + ",".join(out) + "}" if out else ""


def main():
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=" + ",".join(FIELDS),
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=30)
    except Exception as e:
        print(f"gpu-textfile: nvidia-smi exec failed: {e}", file=sys.stderr)
        return 1
    if p.returncode != 0:
        print(f"gpu-textfile: nvidia-smi rc={p.returncode}: "
              f"{p.stderr.strip()[:200]}", file=sys.stderr)
        return 1

    # metric -> (type, help, [(labels, value), ...])
    metrics = {
        "llm_gpu_utilization_percent": ("gauge", "GPU core utilization (nvidia-smi).", []),
        "llm_gpu_memory_used_bytes": ("gauge", "GPU memory used in bytes (nvidia-smi MiB).", []),
        "llm_gpu_memory_total_bytes": ("gauge", "GPU memory total in bytes (nvidia-smi MiB).", []),
        "llm_gpu_temperature_celsius": ("gauge", "GPU temperature Celsius (nvidia-smi).", []),
        "llm_gpu_power_draw_watts": ("gauge", "GPU power draw watts (nvidia-smi; 0 on some GeForce).", []),
        "llm_gpu_info": ("gauge", "Constant 1 with GPU model label (nvidia-smi).", []),
    }
    order = ["llm_gpu_utilization_percent", "llm_gpu_memory_used_bytes",
             "llm_gpu_memory_total_bytes", "llm_gpu_temperature_celsius",
             "llm_gpu_power_draw_watts", "llm_gpu_info"]

    n = 0
    for row in p.stdout.splitlines():
        parts = [c.strip() for c in row.split(",")]
        if len(parts) < len(FIELDS):
            continue
        idx, name = parts[0], parts[1]
        util, m_used, m_total, temp, power = (_num(x) for x in parts[2:7])
        g = _lbl(gpu=idx, engine=ENGINE)
        if util is not None:
            metrics["llm_gpu_utilization_percent"][2].append((g, util)); n += 1
        if m_used is not None:
            metrics["llm_gpu_memory_used_bytes"][2].append((g, m_used * MIB)); n += 1
        if m_total is not None:
            metrics["llm_gpu_memory_total_bytes"][2].append((g, m_total * MIB)); n += 1
        if temp is not None:
            metrics["llm_gpu_temperature_celsius"][2].append((g, temp)); n += 1
        if power is not None:
            metrics["llm_gpu_power_draw_watts"][2].append((g, power)); n += 1
        metrics["llm_gpu_info"][2].append(
            (_lbl(gpu=idx, engine=ENGINE, gpu_model=name), 1)); n += 1

    if n == 0:
        print("gpu-textfile: no usable nvidia-smi rows — keeping last good file",
              file=sys.stderr)
        return 1

    lines = ["# LAB R4 gpu-textfile — nvidia-smi subset, bounded cardinality "
             "(engine+gpu only). Refreshed by gpu-textfile.timer."]
    for name in order:
        typ, help_, samples = metrics[name]
        if not samples:
            continue
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {typ}")
        for labels, value in samples:
            v = f"{value:.1f}" if isinstance(value, float) else str(value)
            lines.append(f"{name}{labels} {v}")
    body = "\n".join(lines) + "\n"

    os.makedirs(OUT_DIR, exist_ok=True)
    tmp = OUT + f".tmp.{os.getpid()}"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.chmod(tmp, 0o644)
        os.replace(tmp, OUT)          # atomic: node_exporter never sees a partial file
    except Exception as e:
        print(f"gpu-textfile: write failed: {e}", file=sys.stderr)
        try:
            os.unlink(tmp)
        except Exception:
            pass
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
