"""RunPod pod environment for AI-Toolkit Workspace.

Reads the variables RunPod injects into every pod (RUNPOD_POD_ID, RUNPOD_DC_ID, RUNPOD_POD_HOSTNAME,
RUNPOD_GPU_COUNT, RUNPOD_CPU_COUNT, RUNPOD_PUBLIC_IP, RUNPOD_TCP_PORT_<port>, RUNPOD_VOLUME_ID,
RUNPOD_API_KEY, PUBLIC_KEY, CUDA_VERSION, PYTORCH_VERSION) and drives pod actions through the
pod-scoped API key.
"""

import json
import os
import re
import subprocess
import urllib.error
import urllib.request
from functools import lru_cache

API = "https://api.runpod.io/v2"
DASHBOARD_PORT = 8080
ACTIONS = ("restart", "stop")


def env(name: str) -> str:
    return os.environ.get(name, "").strip()


@lru_cache(maxsize=1)
def torch_version() -> str:
    python = os.path.join(os.environ.get("AITK_DIR", "/app/ai-toolkit"), ".venv", "bin", "python")
    try:
        out = subprocess.run(
            [python, "-c", "import importlib.metadata as m; print(m.version('torch'))"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def tcp_ports() -> dict[str, str]:
    """{internal port or request id: public port} from RUNPOD_TCP_PORT_*."""
    ports = {}
    for key, value in os.environ.items():
        match = re.fullmatch(r"RUNPOD_TCP_PORT_(\d+)", key)
        if match and value.strip():
            ports[match.group(1)] = value.strip()
    return dict(sorted(ports.items(), key=lambda kv: int(kv[0])))


def proxy_url(port: int) -> str:
    pod_id = env("RUNPOD_POD_ID")
    return f"https://{pod_id}-{port}.proxy.runpod.net" if pod_id else ""


def ssh_target() -> tuple[str, str] | None:
    ip, port = env("RUNPOD_PUBLIC_IP"), tcp_ports().get("22", "")
    if ip and port:
        return ip, port
    return None


def info() -> dict:
    ssh = ssh_target()
    workspace_output = "/workspace/ai-toolkit/output/"
    commands = {}
    if ssh:
        ip, port = ssh
        # Use `-l root` instead of `root@ip`: Cloudflare's email-obfuscation filter on
        # *.proxy.runpod.net rewrites `user@host` in HTML responses to `[email protected]`.
        commands = {
            "ssh": f"ssh -l root -p {port} {ip}",
            "pull_runs": f"rsync -avP -e 'ssh -l root -p {port}' {ip}:{workspace_output} ./aitk-output/",
            "push_dataset": f"rsync -avP -e 'ssh -l root -p {port}' ./my_dataset/ {ip}:/workspace/ai-toolkit/datasets/my_dataset/",
        }
    return {
        "pod_id": env("RUNPOD_POD_ID"),
        "datacenter": env("RUNPOD_DC_ID"),
        "hostname": env("RUNPOD_POD_HOSTNAME"),
        "gpu_count": env("RUNPOD_GPU_COUNT"),
        "cpu_count": env("RUNPOD_CPU_COUNT"),
        "public_ip": env("RUNPOD_PUBLIC_IP"),
        "tcp_ports": tcp_ports(),
        "volume_id": env("RUNPOD_VOLUME_ID"),
        "cuda_version": env("CUDA_VERSION"),
        "pytorch_version": torch_version() or env("PYTORCH_VERSION"),
        "ssh_keys": len([l for l in env("PUBLIC_KEY").splitlines() if l.strip()]),
        "dashboard_url": proxy_url(DASHBOARD_PORT),
        "commands": commands,
        "can_control": bool(env("RUNPOD_API_KEY") and env("RUNPOD_POD_ID")),
    }


def action(name: str) -> str:
    """Trigger a pod state transition with the pod-scoped API key; returns the new status."""
    if name not in ACTIONS:
        raise ValueError(f"unsupported action {name!r}")
    key, pod_id = env("RUNPOD_API_KEY"), env("RUNPOD_POD_ID")
    if not key or not pod_id:
        raise RuntimeError("RUNPOD_API_KEY / RUNPOD_POD_ID are not set (not running on RunPod?)")
    req = urllib.request.Request(
        f"{API}/pods/{pod_id}/action",
        data=json.dumps({"action": name}).encode(),
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise RuntimeError(f"RunPod API refused '{name}': HTTP {exc.code} {detail}") from None
    except urllib.error.URLError as exc:
        raise RuntimeError(f"RunPod API unreachable: {exc.reason}") from None
    return str(body.get("desiredStatus") or body.get("status") or "requested")
