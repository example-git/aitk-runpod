"""RunPod pod environment for AI-Toolkit Workspace.

Reads the variables RunPod injects into every pod (RUNPOD_POD_ID, RUNPOD_DC_ID, RUNPOD_POD_HOSTNAME,
RUNPOD_GPU_COUNT, RUNPOD_CPU_COUNT, RUNPOD_PUBLIC_IP, RUNPOD_TCP_PORT_<port>, RUNPOD_VOLUME_ID,
RUNPOD_API_KEY, PUBLIC_KEY, CUDA_VERSION, PYTORCH_VERSION) with a fallback to /etc/rp_environment,
and drives pod actions through the pod-scoped API key.
"""

import json
import os
import re
import shlex
import subprocess
import urllib.error
import urllib.request
from functools import lru_cache
from pathlib import Path

API = "https://api.runpod.io/v2"
DASHBOARD_PORT = 8080
ACTIONS = ("restart", "stop")
RP_ENV_FILE = Path("/etc/rp_environment")


@lru_cache(maxsize=1)
def _rp_file_env() -> dict[str, str]:
    """Parse `export KEY=VALUE` lines written by start.sh to /etc/rp_environment as a fallback."""
    parsed: dict[str, str] = {}
    if not RP_ENV_FILE.is_file():
        return parsed
    try:
        for line in RP_ENV_FILE.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line or line.startswith("#"):
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            if not k or k == "PATH":
                continue
            try:
                parts = shlex.split(v)
                parsed[k] = parts[0] if parts else ""
            except ValueError:
                parsed[k] = v.strip("\"'")
    except OSError:
        pass
    return parsed


def env(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if val:
        return val
    return _rp_file_env().get(name, "").strip()


@lru_cache(maxsize=1)
def torch_version() -> str:
    python = os.path.join(env("AITK_DIR") or "/app/ai-toolkit", ".venv", "bin", "python")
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
    merged = dict(_rp_file_env())
    merged.update(os.environ)
    ports = {}
    for key, value in merged.items():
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


def workspace_mount_info(workspace_path: str = "/workspace") -> dict[str, str | bool]:
    """Inspect /proc/mounts to distinguish shared MooseFS/FUSE network volumes from local disks."""
    mount_point = ""
    fs_type = ""
    source = ""
    best_len = -1
    target = os.path.abspath(workspace_path)
    try:
        with open("/proc/mounts", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 3:
                    continue
                src, mnt, fstype = parts[0], parts[1].replace("\\040", " "), parts[2]
                src_clean = src.replace("\\043", "#")
                if target == mnt or target.startswith(mnt.rstrip("/") + "/") or mnt == "/":
                    if len(mnt) > best_len:
                        best_len = len(mnt)
                        mount_point, fs_type, source = mnt, fstype, src_clean
    except OSError:
        pass
    is_shared_fs = (
        fs_type.startswith("fuse")
        or "mfs" in source.lower()
        or fs_type in ("nfs", "nfs4", "ceph", "glusterfs", "lustre")
    )
    if "mfs" in source.lower():
        label = "RunPod Network Volume (MooseFS)"
    elif is_shared_fs:
        label = f"Network Volume ({fs_type})"
    elif env("RUNPOD_VOLUME_ID"):
        label = f"Volume {env('RUNPOD_VOLUME_ID')}"
    else:
        label = f"Container Volume ({fs_type or 'local'})"
    return {
        "mount": mount_point or workspace_path,
        "fs_type": fs_type,
        "source": source,
        "shared_pool": is_shared_fs,
        "label": label,
    }


def _ssh_key_count() -> int:
    env_keys = [l for l in env("PUBLIC_KEY").splitlines() if l.strip()]
    if env_keys:
        return len(env_keys)
    auth_keys = Path.home() / ".ssh" / "authorized_keys"
    if auth_keys.is_file():
        try:
            return len([l for l in auth_keys.read_text(errors="replace").splitlines() if l.strip() and not l.strip().startswith("#")])
        except OSError:
            pass
    return 0


def info() -> dict:
    ssh = ssh_target()
    workspace_output = "/workspace/ai-toolkit/output/"
    commands = {}
    if ssh:
        ip, port = ssh
        # Use `-l root` instead of `root@ip`: Cloudflare's email-obfuscation filter on
        # *.proxy.runpod.net rewrites `user@host` in HTML responses to `[email protected]`.
        rsync_excludes = (
            "--exclude='optimizer.pt' --exclude='optimizer_*.pt' --exclude='*.db-wal' "
            "--exclude='*.db-shm' --exclude='.thumbs/' --exclude='.tmp/'"
        )
        commands = {
            "ssh": f"ssh -i ~/.ssh/id_ed25519 -l root -p {port} {ip}",
            "pull_runs": f"rsync -avP {rsync_excludes} -e 'ssh -i ~/.ssh/id_ed25519 -l root -p {port}' {ip}:{workspace_output} ./aitk-output/",
            "push_dataset": f"rsync -avP --exclude='.thumbs/' --exclude='.DS_Store' -e 'ssh -i ~/.ssh/id_ed25519 -l root -p {port}' ./my_dataset/ {ip}:/workspace/ai-toolkit/datasets/my_dataset/",
        }
    ws_mount = workspace_mount_info(env("WORKSPACE") or "/workspace")
    return {
        "pod_id": env("RUNPOD_POD_ID"),
        "datacenter": env("RUNPOD_DC_ID"),
        "hostname": env("RUNPOD_POD_HOSTNAME"),
        "gpu_count": env("RUNPOD_GPU_COUNT"),
        "cpu_count": env("RUNPOD_CPU_COUNT"),
        "mem_gb": env("RUNPOD_MEM_GB"),
        "public_ip": env("RUNPOD_PUBLIC_IP"),
        "tcp_ports": tcp_ports(),
        "volume_id": env("RUNPOD_VOLUME_ID"),
        "mount": ws_mount,
        "cuda_version": env("CUDA_VERSION"),
        "pytorch_version": torch_version() or env("PYTORCH_VERSION"),
        "ssh_keys": _ssh_key_count(),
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
