#!/usr/bin/env python3
"""AI-Toolkit Workspace: password-protected pages & APIs for files, datasets, cloud sync, and pod logs.

Environment:
  ACCESS_PASSWORD           shared login password (start.sh generates one when unset)
  ACCESS_PASSWORD_GENERATED "1" when the password was generated, so it is printed to the log
  HUB_ROOT                  directory to expose (default /workspace)
  HUB_HOST / HUB_PORT       listen address (default 127.0.0.1:8686, behind nginx)
  HUB_BASE_PATH             public path prefix nginx serves the hub under (e.g. /hub)
  DATASETS_ROOT             dataset import destination (default: the toolkit's DATASETS_FOLDER setting)
  RCLONE_CONFIG             rclone config path (rclone's own variable)
"""

import contextlib
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile
from datetime import datetime
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

import dataset_export
import dataset_import as datasets
import pod
import remotes

BRAND = "AI-Toolkit Workspace"
OAUTH = remotes.OAuthFlow()

BLANK_PRESETS = {"", "none", "null", "unset", "<unset>", "<optional>", "<none>"}
UNRESOLVED_SECRET_RE = re.compile(r"^\$?\{\{\s*(?:RUNPOD_SECRET_)?[A-Za-z0-9_.\-]+\s*\}\}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
RCLONE_PCT_RE = re.compile(r",\s*(\d{1,3})%\s*,")
EXTRACT_PCT_RE = re.compile(r"(?:extracted|zipped|archived)\s+(\d+)\s*/\s*(\d+)", re.IGNORECASE)
STEP_SAMPLE_RE = re.compile(r"__0*(\d+)_(\d+)\.(?:jpg|jpeg|png|webp|mp4|webm|gif)$", re.IGNORECASE)
CKPT_STEP_RE = re.compile(r"_0*(\d+)\.(?:safetensors|ckpt|pt)$", re.IGNORECASE)
SPEED_SEC_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:s|sec|secs)/it", re.IGNORECASE)
SPEED_ITS_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*it/s", re.IGNORECASE)
SUPERVISOR_SERVICES = ("aitk", "hub", "nginx", "sshd", "aitk-init")
SUPERVISOR_LOG_DIR = Path("/var/log/supervisor")
SUPERVISOR_CONF = "/etc/supervisor/supervisord.conf"
CACHE_DIR_NAMES = frozenset({
    ".thumbs", ".tmp", "_latent_cache", "_t_e_cache",
    "_text_embedding_cache", "_clip_vision_cache", "_controls", "__pycache__",
})
EDITABLE_TEXT_EXTS = frozenset({
    ".txt", ".caption", ".md", ".yaml", ".yml", ".json", ".jsonl", ".toml", ".cfg", ".ini", ".csv", ".log", ".sh",
})


def _clean_password() -> str:
    raw = os.environ.get("ACCESS_PASSWORD", "").strip()
    if raw.lower() in BLANK_PRESETS | {"auto", "random", "generate"} or UNRESOLVED_SECRET_RE.match(raw):
        return ""
    return raw


ROOT = Path(os.environ.get("HUB_ROOT", "/workspace")).resolve()
HOST = os.environ.get("HUB_HOST", "127.0.0.1")
PORT = int(os.environ.get("HUB_PORT", "8686"))
BASE_PATH = os.environ.get("HUB_BASE_PATH", "").rstrip("/")
PASSWORD = _clean_password() or secrets.token_urlsafe(18)
PASSWORD_GENERATED = os.environ.get("ACCESS_PASSWORD_GENERATED") == "1" or not _clean_password()
JOB_LOG_DIR = Path("/tmp/hub-jobs")
SESSION_STORE = Path("/run/hub-sessions.json")
UPLOAD_DIR = ROOT / ".uploads"
ENV_CONFIG_DIR = ROOT / ".config" / "aitk-workspace"
ENV_JSON_FILE = ENV_CONFIG_DIR / "env.json"
ENV_SH_FILE = ENV_CONFIG_DIR / "env.sh"

ENV_KNOWN_FIELDS = (
    ("HF_TOKEN", "Hugging Face Token", True, "hf_..."),
    ("CIVITAI_API_TOKEN", "Civitai API Token", True, ""),
    ("WANDB_API_KEY", "Weights & Biases API Key", True, ""),
    ("ACCESS_PASSWORD", "Workspace Access Password", True, ""),
    ("AITK_UPDATE", "Auto-update AI Toolkit on boot (1 or 0)", False, "1"),
    ("AITK_REPO", "AI Toolkit Git Repo URL", False, "https://github.com/ostris/ai-toolkit.git"),
    ("AITK_REF", "AI Toolkit Git Branch / Commit", False, "main"),
    ("AITK_GIT_TOKEN", "Git Token (private fork)", True, ""),
)
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
ENV_PROTECTED_KEYS = frozenset({"PATH", "HOME", "PWD", "HUB_ROOT", "HUB_HOST", "HUB_PORT", "HUB_BASE_PATH", "WORKSPACE"})

SESSION_TTL = 7 * 24 * 3600
CHUNK = 1024 * 1024
MAX_FORM_BYTES = 1024 * 1024
CSRF_KEY = hashlib.sha256(b"aitk-csrf:" + PASSWORD.encode()).digest()
REMOTE_NAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\-]*$")

SESSIONS: dict[str, float] = {}
SESSIONS_LOCK = threading.Lock()
JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()


def _load_sessions():
    if not SESSION_STORE.is_file():
        return
    try:
        raw = json.loads(SESSION_STORE.read_text())
        now = time.time()
        for tok, exp in raw.items():
            if isinstance(tok, str) and isinstance(exp, (int, float)) and exp > now:
                SESSIONS[tok] = float(exp)
    except (OSError, ValueError, TypeError):
        pass


def _save_sessions():
    try:
        tmp = SESSION_STORE.with_suffix(".tmp")
        tmp.write_text(json.dumps(SESSIONS))
        tmp.chmod(0o600)
        tmp.replace(SESSION_STORE)
    except OSError:
        pass


_load_sessions()

CSS = """
:root{
  --bg:#0a0a0a;--panel:#141414;--panel-2:#1e1e1e;--border:#262626;--border-hi:#3a3a3a;
  --text:#ededed;--muted:#9a9a9a;--accent:#60a5fa;--accent-bg:rgba(96,165,250,.14);
  --ok:#4ade80;--ok-bg:rgba(74,222,128,.12);--err:#f87171;--err-bg:rgba(248,113,113,.12);
  --warn:#fbbf24;--mono:ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--text);font:13.5px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif;-webkit-font-smoothing:antialiased}
a{color:var(--accent);text-decoration:none}
a:hover{text-decoration:underline}
code,pre,.mono{font-family:var(--mono);font-size:12.5px}
code{background:var(--panel-2);padding:1px 5px;border-radius:4px;border:1px solid var(--border)}
header.standalone-hdr{display:flex;gap:14px;align-items:center;height:40px;padding:0 16px;background:#070707;border-bottom:1px solid var(--border);position:sticky;top:0;z-index:20}
html.in-iframe header.standalone-hdr{display:none!important}
header.standalone-hdr .brand{font-weight:600;color:#fff;margin-right:8px;letter-spacing:-.01em}
header.standalone-hdr nav{display:flex;gap:4px;margin:0 auto}
header.standalone-hdr nav a{color:var(--muted);padding:4px 10px;border-radius:6px;font-weight:500;font-size:12.5px;text-decoration:none}
header.standalone-hdr nav a:hover{color:var(--text);background:var(--panel-2)}
header.standalone-hdr nav a.active{color:#fff;background:#262626;box-shadow:inset 0 0 0 1px #404040}
header.standalone-hdr form{margin:0}
main.wrap{max-width:1260px;margin:0 auto;padding:16px 20px 40px}
.toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:8px 12px;background:var(--panel);border:1px solid var(--border);border-radius:8px;margin-bottom:12px}
.toolbar .spacer{flex:1 1 auto}
.crumbs{display:flex;flex-wrap:wrap;align-items:center;gap:4px;font-size:13px}
.crumbs a,.crumbs span.cur{padding:2px 6px;border-radius:5px}
.crumbs a:hover{background:var(--panel-2);text-decoration:none}
.crumbs .sep{color:var(--muted);user-select:none}
.pills{display:flex;flex-wrap:wrap;gap:5px;align-items:center}
.pill{display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:999px;font-size:12px;font-weight:500;background:var(--panel-2);color:var(--muted);border:1px solid var(--border);text-decoration:none;cursor:pointer;transition:border-color .12s,color .12s,background .12s}
.pill:hover{color:var(--text);border-color:var(--border-hi);text-decoration:none}
.pill.active,.pill.accent{color:#fff;background:#262626;border-color:#444}
.card{background:var(--panel);border:1px solid var(--border);border-radius:10px;padding:14px 16px;margin-bottom:14px}
.card-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px}
.card-title{margin:0;font-size:13.5px;font-weight:600;color:#fff;display:flex;align-items:center;gap:8px}
.grid-2{display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:14px}
.muted{color:var(--muted)}
.ok{color:var(--ok)}
.err{color:var(--err)}
.banner{padding:9px 12px;border-radius:8px;margin-bottom:12px;border:1px solid var(--border);background:var(--panel-2);font-size:13px;display:flex;align-items:center;justify-content:space-between;gap:10px}
.banner.ok-b{background:var(--ok-bg);border-color:rgba(74,222,128,.3);color:#bbf7d0}
.banner.err-b{background:var(--err-bg);border-color:rgba(248,113,113,.3);color:#fecaca}
input:not([type=checkbox]):not([type=radio]),select,textarea{background:#0e0e0e;color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 9px;font:inherit;outline:none;transition:border-color .12s}
input:not([type=checkbox]):not([type=radio]):focus,select:focus,textarea:focus{border-color:#525252;box-shadow:0 0 0 2px rgba(255,255,255,.08)}
input[type=file]{padding:5px;background:var(--panel-2)}
button,.btn{display:inline-flex;align-items:center;justify-content:center;gap:6px;background:var(--panel-2);color:var(--text);border:1px solid var(--border-hi);border-radius:6px;padding:5px 11px;font:500 12.5px/1.3 inherit;cursor:pointer;text-decoration:none;white-space:nowrap;transition:background .12s,border-color .12s}
button:hover,.btn:hover{background:#292929;border-color:#4d4d4d;text-decoration:none}
button.primary,.btn.primary{background:#2563eb;border-color:#3b82f6;color:#fff}
button.primary:hover,.btn.primary:hover{background:#1d4ed8}
button.danger,.btn.danger{color:#fca5a5;border-color:rgba(248,113,113,.4);background:rgba(248,113,113,.08)}
button.danger:hover,.btn.danger:hover{background:rgba(248,113,113,.18)}
button.sm,.btn.sm{padding:3px 8px;font-size:11.5px;border-radius:5px}
button:disabled{opacity:.45;cursor:not-allowed}
.form-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;align-items:end}
.field{display:flex;flex-direction:column;gap:4px}
.field > span.lbl{font-size:11.5px;color:var(--muted);font-weight:500}
.field input,.field select,.field textarea{width:100%}
label.inline{display:inline-flex;align-items:center;gap:6px;margin-right:12px;cursor:pointer;font-size:12.5px}
.table-wrap{border:1px solid var(--border);border-radius:8px;overflow:hidden;background:var(--panel)}
table.dense{border-collapse:collapse;width:100%;font-size:13px}
table.dense th{background:#111111;color:var(--muted);font-weight:500;font-size:11.5px;text-transform:uppercase;letter-spacing:.03em;padding:6px 10px;border-bottom:1px solid var(--border);text-align:left;white-space:nowrap}
table.dense td{padding:5px 10px;border-bottom:1px solid #1f1f1f;vertical-align:middle;white-space:nowrap}
table.dense tr:last-child td{border-bottom:none}
table.dense tbody tr:hover td{background:#1b1b1b}
table.dense td.name-cell{width:auto;max-width:540px;overflow:hidden;text-overflow:ellipsis}
table.dense td.num{font-family:var(--mono);font-size:12px;color:var(--muted);text-align:right;width:95px}
table.dense td.date{font-family:var(--mono);font-size:12px;color:var(--muted);width:135px}
table.dense td.act{text-align:right;width:1%;white-space:nowrap}
.act-row{display:inline-flex;gap:5px;align-items:center;justify-content:flex-end}
.ico{display:inline-block;width:16px;text-align:center;margin-right:6px;opacity:.85}
.badge{display:inline-flex;align-items:center;gap:4px;padding:2px 7px;border-radius:999px;font-size:11px;font-weight:600;background:var(--panel-2);color:var(--muted);border:1px solid var(--border)}
.badge.running{color:#93c5fd;background:rgba(59,130,246,.14);border-color:rgba(59,130,246,.35)}
.badge.done,.badge.RUNNING{color:#86efac;background:var(--ok-bg);border-color:rgba(74,222,128,.3)}
.badge.failed,.badge.err,.badge.FATAL,.badge.EXITED{color:#fca5a5;background:var(--err-bg);border-color:rgba(248,113,113,.3)}
.pbar{height:7px;background:#0a0a0a;border:1px solid var(--border);border-radius:999px;overflow:hidden;min-width:120px}
.pbar > i{display:block;height:100%;background:linear-gradient(90deg,#3b82f6,#60a5fa);width:0%;transition:width .25s ease}
pre.logbox{background:#080808;border:1px solid var(--border);border-radius:8px;padding:10px 12px;overflow:auto;max-height:55vh;white-space:pre-wrap;word-break:break-word;margin:8px 0 0;color:#d4d4d4;line-height:1.4}
.term-card{background:#080808;border:1px solid var(--border);border-radius:10px;overflow:hidden}
.term-bar{display:flex;flex-wrap:wrap;align-items:center;gap:6px;padding:7px 12px;background:#111111;border-bottom:1px solid var(--border)}
.term-tabs{display:flex;flex-wrap:wrap;gap:4px}
.term-tab{padding:3px 9px;border-radius:5px;font:500 12px/1.3 var(--mono);color:var(--muted);background:transparent;border:1px solid transparent;cursor:pointer}
.term-tab:hover{color:var(--text);background:var(--panel-2)}
.term-tab.active{color:#fff;background:#262626;border-color:#444}
.term-out{margin:0;padding:10px 12px;height:360px;overflow:auto;font:12px/1.45 var(--mono);color:#d4d4d4;white-space:pre-wrap;word-break:break-word;background:#070707}
.modal-backdrop{position:fixed;inset:0;background:rgba(0,0,0,.72);backdrop-filter:blur(2px);display:none;align-items:center;justify-content:center;z-index:100;padding:16px}
.modal-backdrop.open{display:flex}
.modal-box{background:var(--panel);border:1px solid var(--border-hi);border-radius:12px;width:min(760px,100%);max-height:88vh;display:flex;flex-direction:column;box-shadow:0 24px 64px rgba(0,0,0,.75)}
.modal-hdr{display:flex;align-items:center;justify-content:space-between;padding:12px 16px;border-bottom:1px solid var(--border)}
.modal-hdr h3{margin:0;font-size:14.5px;color:#fff}
.modal-body{padding:14px 16px;overflow:auto}
.provider-tabs{display:flex;flex-wrap:wrap;gap:5px;margin:10px 0 12px;border-bottom:1px solid var(--border);padding-bottom:8px}
.provider-pane{display:none}
.provider-pane.active{display:block}
.upload-drop{border:1.5px dashed var(--border-hi);border-radius:8px;padding:12px 14px;background:#101010;transition:border-color .15s,background .15s}
.upload-drop.drag{border-color:var(--accent);background:var(--accent-bg)}
.sample-strip{display:grid;grid-template-columns:repeat(auto-fill,minmax(132px,1fr));gap:8px;margin-top:8px}
.sample-tile{background:#0f0f0f;border:1px solid var(--border);border-radius:8px;overflow:hidden;cursor:pointer;transition:border-color .14s,transform .12s}
.sample-tile:hover{border-color:#525252;transform:translateY(-1px)}
.sample-tile img{display:block;width:100%;aspect-ratio:1/1;object-fit:cover;background:#080808}
.sample-tile .cap{padding:4px 7px;font:11px/1.3 var(--mono);color:var(--muted);display:flex;justify-content:space-between;gap:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.run-card{background:var(--panel);border:1px solid var(--border);border-radius:11px;padding:14px 16px;margin-bottom:14px}
.run-card.active-run{border-color:rgba(74,222,128,.4);box-shadow:0 0 0 1px rgba(74,222,128,.12)}
.stat-chips{display:flex;flex-wrap:wrap;gap:6px;margin:8px 0}
.stat-chips .stat-chip,.stat-chip{padding:3px 8px;border-radius:6px;background:#101010;border:1px solid var(--border);font:11.5px/1.3 var(--mono);color:var(--text)}
.stat-chip span.k{color:var(--muted);margin-right:4px}
"""

LOGIN_CSS = """
*{box-sizing:border-box}
html,body{height:100%;margin:0;font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,system-ui,sans-serif;color:#ededed;background:radial-gradient(circle at 50% 0%,#1c1c1c 0%,#0a0a0a 60%);-webkit-font-smoothing:antialiased}
body{display:grid;place-items:center;padding:20px}
.login-card{width:min(390px,100%);background:#141414;border:1px solid #282828;border-radius:14px;padding:28px 26px 24px;box-shadow:0 24px 60px rgba(0,0,0,.65)}
.brand-row{display:flex;align-items:center;gap:10px;margin-bottom:6px}
.brand-dot{width:10px;height:10px;border-radius:50%;background:#d4d4d4;box-shadow:0 0 10px rgba(255,255,255,.25)}
h1{margin:0;font-size:18px;font-weight:650;color:#fff;letter-spacing:-.01em}
.sub{margin:0 0 18px;color:#9a9a9a;font-size:12.5px}
.meta-pill{display:inline-block;margin-bottom:14px;padding:3px 9px;border-radius:999px;font-size:11.5px;color:#d4d4d4;background:#1f1f1f;border:1px solid #303030}
.err-box{background:rgba(248,113,113,.12);border:1px solid rgba(248,113,113,.35);color:#fecaca;padding:8px 11px;border-radius:8px;font-size:12.5px;margin-bottom:14px}
label{display:block;font-size:12px;font-weight:500;color:#a8a8a8;margin-bottom:6px}
.pw-wrap{position:relative;display:flex;align-items:center;margin-bottom:14px}
.pw-wrap input{width:100%;background:#0c0c0c;color:#fff;border:1px solid #2e2e2e;border-radius:8px;padding:10px 62px 10px 12px;font:14px inherit;outline:none;transition:border-color .15s}
.pw-wrap input:focus{border-color:#525252;box-shadow:0 0 0 3px rgba(255,255,255,.08)}
.pw-toggle{position:absolute;right:6px;background:transparent;border:none;color:#9a9a9a;font-size:11.5px;padding:4px 8px;cursor:pointer;border-radius:5px}
.pw-toggle:hover{color:#fff;background:#222222}
button.submit{width:100%;background:#2563eb;border:1px solid #3b82f6;color:#fff;font:600 13.5px/1.2 inherit;padding:10px 14px;border-radius:8px;cursor:pointer;transition:background .15s}
button.submit:hover{background:#1d4ed8}
.foot{margin:14px 0 0;text-align:center;color:#737373;font-size:11.5px}
"""

COMMON_JS = """
(function(){
  if (window.self !== window.top) {
    document.documentElement.classList.add('in-iframe');
  }
  function notifyShellPath() {
    if (window.self !== window.top) {
      try {
        window.parent.postMessage({
          type: 'hub-route',
          path: location.pathname + location.search
        }, location.origin);
      } catch (e) {}
    }
  }
  notifyShellPath();
  window.openInAitk = function(aitkPath, ev) {
    if (window.self !== window.top) {
      if (ev) ev.preventDefault();
      window.parent.postMessage({ type: 'open-aitk', path: aitkPath }, location.origin);
      return false;
    }
    return true;
  };
  window.notifyJobStarted = function(job) {
    if (window.self !== window.top) {
      try { window.parent.postMessage({ type: 'hub-job-started', job: job }, location.origin); } catch (e) {}
    }
  };
  window.quickSync = async function(btn, payload) {
    const orig = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = 'Starting…'; }
    try {
      const body = new URLSearchParams(payload);
      const r = await fetch((window.HUB_BASE || '') + '/sync/quick', {
        method: 'POST',
        headers: { 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' },
        body: body.toString(),
        credentials: 'same-origin'
      });
      const data = await r.json();
      if (!r.ok || data.error) {
        alert(data.error || ('Quick sync failed (' + r.status + ')'));
      } else {
        window.notifyJobStarted(data.job);
        if (btn) { btn.textContent = 'Started ✓'; setTimeout(() => { btn.textContent = orig; btn.disabled = false; }, 1400); }
        if (typeof window.refreshJobsNow === 'function') window.refreshJobsNow();
        return data;
      }
    } catch (err) {
      alert('Quick sync error: ' + err);
    }
    if (btn) { btn.textContent = orig; btn.disabled = false; }
    return null;
  };
  window.hubPost = async function(btn, endpoint, payload) {
    const orig = btn ? btn.textContent : '';
    if (btn) { btn.disabled = true; btn.textContent = 'Working…'; }
    try {
      const body = new URLSearchParams(payload);
      const r = await fetch((window.HUB_BASE || '') + endpoint, {
        method: 'POST',
        headers: { 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' },
        body: body.toString(),
        credentials: 'same-origin'
      });
      const data = await r.json();
      if (!r.ok || data.error) {
        alert(data.error || ('Request failed (' + r.status + ')'));
      } else {
        if (data.job) window.notifyJobStarted(data.job);
        if (btn) { btn.textContent = 'Started ✓'; setTimeout(() => { btn.textContent = orig; btn.disabled = false; }, 1400); }
        if (typeof window.refreshJobsNow === 'function') window.refreshJobsNow();
        return data;
      }
    } catch (err) {
      alert('Error: ' + err);
    }
    if (btn) { btn.textContent = orig; btn.disabled = false; }
    return null;
  };
})();
"""


def esc(value) -> str:
    return html.escape(str(value), quote=True)


def url_path(rel: str) -> str:
    return quote(rel, safe="/")


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def resolve_rel(rel: str) -> Path | None:
    try:
        candidate = (ROOT / rel.strip("/")).resolve()
    except (OSError, ValueError):
        return None
    if candidate == ROOT or candidate.is_relative_to(ROOT):
        return candidate
    return None


def rel_of(path: Path) -> str:
    return "" if path == ROOT else path.relative_to(ROOT).as_posix()


LOCAL_LINK_RE = re.compile(r'((?:href|action|src)=")/(?!/|~/)')


def with_base(location: str) -> str:
    """Hub-local absolute path -> public path; '/~/x' addresses '/x' outside the hub."""
    if location.startswith("/~/"):
        return location[2:]
    if location.startswith("/") and not location.startswith("//"):
        return BASE_PATH + location
    return location


def rebase_html(body: str) -> str:
    body = LOCAL_LINK_RE.sub(lambda m: m.group(1) + BASE_PATH + "/", body)
    return body.replace('="/~/', '="/')


def safe_next(value: str) -> str:
    """A same-origin path to return to after login, else the dashboard."""
    if (
        value.startswith("/")
        and not value.startswith("//")
        and "\\" not in value
        and value not in ("/favicon.ico", "/apple-touch-icon.png", "/apple-touch-icon-precomposed.png")
    ):
        return value
    return "/"


def gpu_status() -> list[dict]:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in out.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 5:
            name, util, used, total, temp = parts[:5]
            power_raw = parts[5] if len(parts) >= 6 else ""
            try:
                power_w = str(int(round(float(power_raw))))
            except ValueError:
                power_w = ""
            gpus.append({"name": name, "util": util, "mem_used": used, "mem_total": total, "temp": temp, "power": power_w})
    return gpus


def aitk_db_path() -> Path:
    ws_db = ROOT / "ai-toolkit" / "aitk_db.db"
    if ws_db.exists():
        return ws_db
    return Path(os.environ.get("AITK_DIR", "/app/ai-toolkit")) / "aitk_db.db"


def training_root() -> Path:
    db = aitk_db_path()
    if db.exists():
        try:
            with contextlib.closing(sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=3)) as conn:
                row = conn.execute("SELECT value FROM Settings WHERE key = 'TRAINING_FOLDER'").fetchone()
            if row and row[0] and row[0].strip():
                return Path(row[0].strip()).resolve()
        except sqlite3.Error:
            pass
    return (ROOT / "ai-toolkit" / "output").resolve()


def _format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 365 * 86400:
        return ""
    secs = int(round(seconds))
    if secs < 60:
        return f"{secs}s"
    mins, s = divmod(secs, 60)
    if mins < 60:
        return f"{mins}m {s:02d}s" if mins < 10 else f"{mins}m"
    hrs, m = divmod(mins, 60)
    return f"{hrs}h {m:02d}m"


def _parse_sec_per_iter(speed_str: str) -> float | None:
    if not speed_str:
        return None
    m = SPEED_SEC_RE.search(speed_str)
    if m:
        val = float(m.group(1))
        return val if val > 0 else None
    m2 = SPEED_ITS_RE.search(speed_str)
    if m2:
        val = float(m2.group(1))
        return (1.0 / val) if val > 0 else None
    return None


def _latest_loss_for_run(run_dir: Path) -> tuple[float | None, float | None, float | None]:
    loss_db = run_dir / "loss_log.db"
    if not loss_db.is_file():
        return None, None, None
    loss_val, lr_val, min_wall = None, None, None
    try:
        with contextlib.closing(sqlite3.connect(f"file:{loss_db.resolve()}?mode=ro", uri=True, timeout=2)) as conn:
            row = conn.execute(
                "SELECT value_real FROM metrics WHERE key IN ('loss/loss', 'loss') ORDER BY step DESC LIMIT 1"
            ).fetchone()
            if row and row[0] is not None:
                loss_val = float(row[0])
            lr_row = conn.execute(
                "SELECT value_real FROM metrics WHERE key = 'learning_rate' ORDER BY step DESC LIMIT 1"
            ).fetchone()
            if lr_row and lr_row[0] is not None:
                lr_val = float(lr_row[0])
            st_row = conn.execute("SELECT MIN(wall_time) FROM steps").fetchone()
            if st_row and st_row[0] is not None:
                min_wall = float(st_row[0])
    except sqlite3.Error:
        pass
    return loss_val, lr_val, min_wall


def aitk_jobs_summary(include_loss: bool = False) -> list[dict]:
    """Read AI Toolkit's SQLite Job table in read-only mode so the shell & Runs tab track live training."""
    db = aitk_db_path()
    if not db.exists():
        return []
    out_root = training_root()
    results: list[dict] = []
    now_sec = time.time()
    try:
        with contextlib.closing(sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=3)) as conn:
            rows = conn.execute(
                "SELECT id, name, status, step, total_steps, info, speed_string, job_config, created_at, updated_at "
                "FROM Job ORDER BY CASE WHEN status IN ('running','queued','stopping') THEN 0 ELSE 1 END, updated_at DESC LIMIT 30"
            ).fetchall()
    except sqlite3.Error:
        return []

    for jid, name, status, step, total_steps, info_txt, speed_str, cfg_raw, created_raw, _updated in rows:
        step_n = int(step or 0)
        tot_n = int(total_steps) if total_steps else 0
        trigger = ""
        save_every = 0
        sample_every = 0
        datasets_used: list[str] = []
        if cfg_raw:
            try:
                cfg = json.loads(cfg_raw)
                proc = ((cfg.get("config") or {}).get("process") or [{}])[0]
                if not tot_n:
                    tot_n = int((proc.get("train") or {}).get("steps") or 0)
                trigger = str(proc.get("trigger_word") or "")
                save_every = int((proc.get("save") or {}).get("save_every") or 0)
                sample_every = int((proc.get("sample") or {}).get("sample_every") or 0)
                for ds in (proc.get("datasets") or []):
                    fp = str(ds.get("folder_path") or "").strip()
                    if fp:
                        datasets_used.append(Path(fp).name)
            except (ValueError, TypeError, KeyError, IndexError):
                pass
        pct = min(100, int(round(step_n * 100 / tot_n))) if tot_n > 0 else None
        sec_it = _parse_sec_per_iter(speed_str or "")
        eta_sec = int(round((tot_n - step_n) * sec_it)) if (sec_it and tot_n > step_n and status == "running") else None
        eta_str = _format_eta(eta_sec) if eta_sec else ""
        created_sec = None
        if isinstance(created_raw, (int, float)) and created_raw > 0:
            created_sec = float(created_raw) / 1000.0 if created_raw > 1e11 else float(created_raw)
        rec = {
            "id": jid,
            "name": name,
            "status": status,
            "step": step_n,
            "total_steps": tot_n,
            "percent": pct,
            "info": info_txt or "",
            "speed": speed_str or "",
            "eta": eta_str,
            "eta_sec": eta_sec,
            "trigger_word": trigger,
            "save_every": save_every,
            "sample_every": sample_every,
            "datasets": datasets_used,
        }
        if include_loss or status in ("running", "stopping"):
            loss_v, lr_v, min_wall = _latest_loss_for_run(out_root / name)
            rec["loss"] = loss_v
            rec["lr"] = lr_v
            start_ts = created_sec or min_wall
            if min_wall and (not created_sec or min_wall < created_sec):
                start_ts = min_wall
            if start_ts and status in ("running", "stopping") and now_sec >= start_ts:
                rec["started_at"] = round(start_ts, 1)
                rec["elapsed_sec"] = int(now_sec - start_ts)
        results.append(rec)
    return results


def scan_workspace_breakdown() -> list[dict]:
    """Compute on-demand byte & file counts for top-level workspace/ai-toolkit folders (`du -sb` avoids Python stat loops over FUSE)."""
    targets = [
        ("ai-toolkit/models", ROOT / "ai-toolkit" / "models"),
        ("ai-toolkit/output", ROOT / "ai-toolkit" / "output"),
        ("ai-toolkit/datasets", ROOT / "ai-toolkit" / "datasets"),
        ("ai-toolkit/data", ROOT / "ai-toolkit" / "data"),
        ("ai-toolkit/config", ROOT / "ai-toolkit" / "config"),
        (".cache/huggingface", ROOT / ".cache" / "huggingface"),
        ("exports", ROOT / "exports"),
    ]
    existing = [(lbl, p) for lbl, p in targets if p.exists()]
    if not existing:
        return []
    bytes_by_path: dict[str, int] = {}
    try:
        out = subprocess.run(
            ["du", "-sb"] + [str(p) for _, p in existing],
            capture_output=True, text=True, timeout=20,
        )
        for line in out.stdout.splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2 and parts[0].strip().isdigit():
                bytes_by_path[parts[1].strip()] = int(parts[0].strip())
    except (OSError, subprocess.TimeoutExpired):
        pass

    rows = []
    for label, path in existing:
        total_b = bytes_by_path.get(str(path), 0)
        count_f = 0
        try:
            with os.scandir(path) as it:
                count_f = sum(1 for _ in it)
        except OSError:
            pass
        rows.append({"label": label, "bytes": total_b, "human": human_size(total_b), "items": count_f})
    rows.sort(key=lambda r: r["bytes"], reverse=True)
    return rows


def _shell_quote(val: str) -> str:
    return "'" + val.replace("'", "'\"'\"'") + "'"


def read_env_overrides() -> dict[str, str]:
    if not ENV_JSON_FILE.is_file():
        return {}
    try:
        raw = json.loads(ENV_JSON_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and ENV_KEY_RE.match(k) and k not in ENV_PROTECTED_KEYS and isinstance(v, str):
            out[k] = v
    return out


def _effective_env_value(key: str, overrides: dict[str, str]) -> tuple[str, str]:
    if key in overrides:
        return overrides[key], "saved"
    rp = pod._rp_file_env()
    val = os.environ.get(key) or rp.get(key) or ""
    if val:
        return val, "runtime"
    if key == "HF_TOKEN":
        db = aitk_db_path()
        if db.is_file():
            try:
                with contextlib.closing(sqlite3.connect(f"file:{db.resolve()}?mode=ro", uri=True, timeout=2)) as conn:
                    row = conn.execute("SELECT value FROM Settings WHERE key = 'HF_TOKEN'").fetchone()
                    if row and row[0]:
                        return str(row[0]), "toolkit"
            except sqlite3.Error:
                pass
    return "", "unset"


def get_env_config_payload() -> dict:
    overrides = read_env_overrides()
    known_keys = {k for k, _, _, _ in ENV_KNOWN_FIELDS}
    items = []
    for key, label, secret, placeholder in ENV_KNOWN_FIELDS:
        val, source = _effective_env_value(key, overrides)
        items.append({
            "key": key,
            "label": label,
            "secret": secret,
            "placeholder": placeholder,
            "value": val,
            "source": source,
        })
    custom = [
        {"key": k, "value": v}
        for k, v in sorted(overrides.items())
        if k not in known_keys
    ]
    return {"fields": items, "custom": custom, "path": str(ENV_JSON_FILE)}


def write_env_overrides(entries: dict[str, str]) -> dict[str, str]:
    global PASSWORD, CSRF_KEY
    cleaned: dict[str, str] = {}
    for raw_k, raw_v in entries.items():
        k = raw_k.strip()
        if not k:
            continue
        if not ENV_KEY_RE.match(k):
            raise ValueError(f"Invalid variable name: {k}")
        if k in ENV_PROTECTED_KEYS:
            raise ValueError(f"{k} cannot be overridden here")
        v = str(raw_v).strip()
        if v:
            cleaned[k] = v

    ENV_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        ENV_CONFIG_DIR.chmod(0o700)
    except OSError:
        pass

    tmp_json = ENV_JSON_FILE.with_suffix(".tmp")
    tmp_json.write_text(json.dumps(cleaned, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp_json.chmod(0o600)
    tmp_json.replace(ENV_JSON_FILE)

    sh_lines = ["# Managed by AI-Toolkit Workspace\n"]
    for k, v in sorted(cleaned.items()):
        sh_lines.append(f"export {k}={_shell_quote(v)}\n")
    if "HF_TOKEN" in cleaned and "HUGGING_FACE_HUB_TOKEN" not in cleaned:
        sh_lines.append(f"export HUGGING_FACE_HUB_TOKEN={_shell_quote(cleaned['HF_TOKEN'])}\n")
    tmp_sh = ENV_SH_FILE.with_suffix(".tmp")
    tmp_sh.write_text("".join(sh_lines), encoding="utf-8")
    tmp_sh.chmod(0o600)
    tmp_sh.replace(ENV_SH_FILE)

    for k, v in cleaned.items():
        os.environ[k] = v
    if "HF_TOKEN" in cleaned:
        os.environ["HUGGING_FACE_HUB_TOKEN"] = cleaned["HF_TOKEN"]
        db = aitk_db_path()
        if db.is_file():
            try:
                with contextlib.closing(sqlite3.connect(str(db), timeout=2)) as conn:
                    conn.execute(
                        "INSERT INTO Settings (key, value) VALUES ('HF_TOKEN', ?) "
                        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (cleaned["HF_TOKEN"],),
                    )
                    conn.commit()
            except sqlite3.Error:
                pass

    if "ACCESS_PASSWORD" in cleaned and cleaned["ACCESS_PASSWORD"]:
        PASSWORD = cleaned["ACCESS_PASSWORD"]
        CSRF_KEY = hashlib.sha256(b"aitk-csrf:" + PASSWORD.encode()).digest()

    rp_file = Path("/etc/rp_environment")
    if rp_file.is_file():
        try:
            existing_lines = [
                ln for ln in rp_file.read_text(encoding="utf-8", errors="replace").splitlines()
                if not any(ln.startswith(f"export {k}=") for k in list(cleaned.keys()) + ["HUGGING_FACE_HUB_TOKEN"])
            ]
            for k, v in sorted(cleaned.items()):
                existing_lines.append(f"export {k}={_shell_quote(v)}")
            if "HF_TOKEN" in cleaned and "HUGGING_FACE_HUB_TOKEN" not in cleaned:
                existing_lines.append(f"export HUGGING_FACE_HUB_TOKEN={_shell_quote(cleaned['HF_TOKEN'])}")
            rp_file.write_text("\n".join(existing_lines) + "\n", encoding="utf-8")
        except OSError:
            pass

    return cleaned


for _k, _v in read_env_overrides().items():
    os.environ[_k] = _v
if os.environ.get("HF_TOKEN") and not os.environ.get("HUGGING_FACE_HUB_TOKEN"):
    os.environ["HUGGING_FACE_HUB_TOKEN"] = os.environ["HF_TOKEN"]
if _clean_password():
    PASSWORD = _clean_password()
    CSRF_KEY = hashlib.sha256(b"aitk-csrf:" + PASSWORD.encode()).digest()


def csrf_for(session: str) -> str:
    return hmac.new(CSRF_KEY, session.encode(), hashlib.sha256).hexdigest()


def list_remotes() -> list[str]:
    return [r["name"] for r in remotes.remote_details()]


class StreamWriter:
    """Write-only file object; zipfile switches to data-descriptor mode for unseekable output."""

    def __init__(self, wfile):
        self.wfile = wfile

    def write(self, data):
        self.wfile.write(data)
        return len(data)

    def flush(self):
        self.wfile.flush()


def _read_log_tail(log_path: Path, max_bytes: int = 8192) -> str:
    try:
        with open(log_path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            return f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def parse_job_progress(job: dict) -> tuple[int | None, str]:
    status = job["status"]
    if status == "done":
        return 100, "Completed"
    tail = _read_log_tail(job["log"], 6144)
    lines = [l.strip() for l in tail.splitlines() if l.strip() and not l.strip().startswith("$ ")]
    if not lines:
        return (0 if status == "running" else None), ("Starting…" if status == "running" else status)
    last = lines[-1]
    for line in reversed(lines):
        m = RCLONE_PCT_RE.search(line)
        if m:
            pct = min(100, max(0, int(m.group(1))))
            cleaned = re.sub(r"^\d{4}/\d{2}/\d{2}\s+\d{2}:\d{2}:\d{2}\s+NOTICE:\s*", "", line).strip()
            return pct, cleaned[:140]
        em = EXTRACT_PCT_RE.search(line)
        if em:
            done_n, total_n = int(em.group(1)), max(1, int(em.group(2)))
            pct = min(99, int(round(done_n * 100 / total_n)))
            return pct, line[:140]
    return None, last[:140]


def serialize_job(job: dict, include_tail: bool = False) -> dict:
    pct, progress_text = parse_job_progress(job)
    payload = {
        "id": job["id"],
        "kind": job["kind"],
        "summary": job["summary"],
        "status": job["status"],
        "started": job["started"],
        "ended": job["ended"],
        "started_str": datetime.fromtimestamp(job["started"]).strftime("%H:%M:%S"),
        "percent": pct,
        "progress_text": progress_text,
        "result_dataset": job.get("result_dataset", ""),
    }
    if include_tail:
        payload["tail"] = _read_log_tail(job["log"], 32768)
    return payload


def start_job(kind: str, summary: str, work, meta: dict | None = None) -> str:
    """Run a command list or a callable(ctx) in the background with a log file."""
    job_id = secrets.token_hex(4)
    JOB_LOG_DIR.mkdir(parents=True, exist_ok=True)
    job = {
        "id": job_id,
        "kind": kind,
        "summary": summary,
        "status": "running",
        "started": time.time(),
        "ended": None,
        "log": JOB_LOG_DIR / f"{job_id}.log",
        "proc": None,
        "cancel": threading.Event(),
    }
    if meta:
        job.update(meta)
    with JOBS_LOCK:
        JOBS[job_id] = job
    target = run_command_job if isinstance(work, list) else run_function_job
    threading.Thread(target=target, args=(job, work), daemon=True).start()
    return job_id


def run_command_job(job: dict, cmd: list[str]):
    with open(job["log"], "ab") as log:
        log.write(("$ " + " ".join(cmd) + "\n").encode())
        log.flush()
        try:
            proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        except OSError as exc:
            log.write(f"failed to start: {exc}\n".encode())
            job["status"] = "failed to start"
            job["ended"] = time.time()
            return
        job["proc"] = proc
        code = proc.wait()
    job["status"] = "done" if code == 0 else ("stopped" if job["cancel"].is_set() else f"exit {code}")
    job["ended"] = time.time()


class JobContext:
    def __init__(self, job: dict, log_file):
        self.job = job
        self.log_file = log_file

    def log(self, line: str):
        self.log_file.write(line + "\n")
        self.log_file.flush()

    def cancelled(self) -> bool:
        return self.job["cancel"].is_set()

    def run(self, cmd: list[str]):
        """Run a command with its output in the job log; raises on failure or stop."""
        self.log("$ " + " ".join(cmd))
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, text=True)
        self.job["proc"] = proc
        try:
            for line in proc.stdout:
                self.log(line.rstrip("\n"))
            code = proc.wait()
        finally:
            self.job["proc"] = None
        if self.cancelled():
            raise datasets.ImportCancelled()
        if code != 0:
            raise RuntimeError(f"{cmd[0]} exited with {code}")


def run_function_job(job: dict, fn):
    with open(job["log"], "a", encoding="utf-8") as log:
        ctx = JobContext(job, log)
        try:
            fn(ctx)
            job["status"] = "done"
        except datasets.ImportCancelled:
            ctx.log("stopped")
            job["status"] = "stopped"
        except Exception as exc:
            ctx.log(f"error: {exc}")
            job["status"] = "failed"
    job["ended"] = time.time()


def check_remote(remote: str) -> str | None:
    """None when the remote answers a fast reachability check, else a concise error string."""
    kind = dict(remotes.remotes()).get(remote, "")
    rbin = remotes.rclone_bin()
    if kind in ("drive", "dropbox", "box", "onedrive"):
        cmd = [rbin, "about", "--contimeout", "10s", "--timeout", "15s", "--low-level-retries", "2", "--retries", "1", f"{remote}:"]
    else:
        cmd = [rbin, "lsf", "--max-depth", "1", "--dirs-only", "--contimeout", "10s", "--timeout", "15s", "--low-level-retries", "2", "--retries", "1", f"{remote}:"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return str(exc)
    if out.returncode != 0:
        err = out.stderr.strip()
        if "RATE_LIMIT_EXCEEDED" in err or "rateLimitExceeded" in err:
            return "Google Drive rate-limited rclone's shared client_id (wait a few seconds or configure your own Google OAuth Client ID)"
        lines = [l for l in err.splitlines() if l.strip()]
        return lines[-1] if lines else f"rclone exited with {out.returncode}"
    return None


def supervisor_statuses() -> list[dict[str, str]]:
    try:
        out = subprocess.run(
            ["supervisorctl", "-c", SUPERVISOR_CONF, "status"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    items = []
    for line in out.stdout.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2:
            items.append({
                "name": parts[0],
                "state": parts[1],
                "detail": parts[2] if len(parts) > 2 else "",
            })
    return items


def read_service_logs(service: str, max_bytes: int = 32768) -> str:
    max_bytes = max(2048, min(max_bytes, 256 * 1024))
    if service == "all":
        chunks = []
        per_svc = max(4096, max_bytes // len(SUPERVISOR_SERVICES))
        for svc in SUPERVISOR_SERVICES:
            text = _single_service_log(svc, per_svc).strip()
            if text:
                tail_lines = text.splitlines()[-40:]
                chunks.append(f"=== {svc} ===\n" + "\n".join(tail_lines))
        return "\n\n".join(chunks) if chunks else "(no logs yet)"
    if service not in SUPERVISOR_SERVICES:
        return f"unknown service: {service}"
    return _single_service_log(service, max_bytes) or f"(no log output yet for {service})"


def _single_service_log(service: str, max_bytes: int) -> str:
    try:
        out = subprocess.run(
            ["supervisorctl", "-c", SUPERVISOR_CONF, "tail", f"-{max_bytes}", service],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and "ERROR (unknown error reading log)" not in out.stdout:
            return ANSI_RE.sub("", out.stdout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    log_file = SUPERVISOR_LOG_DIR / f"{service}.log"
    return ANSI_RE.sub("", _read_log_tail(log_file, max_bytes))


def parse_multipart(rfile, length: int, boundary: bytes, file_dest: Path) -> tuple[dict[str, str], str | None]:
    """Stream a multipart body; text fields go to a dict, the single file part to file_dest."""
    delimiter = b"\r\n--" + boundary
    remaining = length
    buf = b"\r\n"

    def fill() -> bool:
        nonlocal buf, remaining
        if remaining <= 0:
            return False
        chunk = rfile.read(min(CHUNK, remaining))
        if not chunk:
            remaining = 0
            return False
        remaining -= len(chunk)
        buf += chunk
        return True

    while delimiter not in buf:
        if not fill():
            raise ValueError("malformed multipart body")
    buf = buf[buf.index(delimiter) + len(delimiter):]

    fields: dict[str, str] = {}
    filename = None
    while True:
        while len(buf) < 2 and fill():
            pass
        if buf.startswith(b"--"):
            break
        while b"\r\n\r\n" not in buf:
            if not fill() or len(buf) > 64 * 1024:
                raise ValueError("malformed multipart headers")
        header_blob, buf = buf.split(b"\r\n\r\n", 1)
        headers = header_blob.decode("utf-8", errors="replace")
        disposition = next((h for h in headers.split("\r\n") if h.lower().startswith("content-disposition:")), "")
        name_match = re.search(r'\bname="([^"]*)"', disposition)
        file_match = re.search(r'\bfilename="([^"]*)"', disposition)
        field_name = name_match.group(1) if name_match else ""

        out = None
        value = bytearray()
        if file_match is not None:
            if filename is not None:
                raise ValueError("only one file per upload")
            filename = file_match.group(1)
            out = open(file_dest, "wb")
        try:
            while True:
                idx = buf.find(delimiter)
                if idx >= 0:
                    data, buf = buf[:idx], buf[idx + len(delimiter):]
                else:
                    cut = max(0, len(buf) - len(delimiter))
                    data, buf = buf[:cut], buf[cut:]
                if out is not None:
                    out.write(data)
                else:
                    value += data
                    if len(value) > MAX_FORM_BYTES:
                        raise ValueError("form field too large")
                if idx >= 0:
                    break
                if not fill():
                    raise ValueError("multipart body ended early")
        finally:
            if out is not None:
                out.close()
        if out is None and field_name:
            fields[field_name] = value.decode("utf-8", errors="replace")
    return fields, filename


def file_icon(is_dir: bool, name: str) -> str:
    if is_dir:
        return "📁"
    low = name.lower()
    if low.endswith((".jpg", ".jpeg", ".png", ".webp", ".gif")):
        return "🖼️"
    if low.endswith((".mp4", ".webm", ".mov", ".mkv", ".avi")):
        return "🎞️"
    if low.endswith((".safetensors", ".ckpt", ".pt", ".pth", ".bin", ".onnx")):
        return "🧠"
    if low.endswith(".zip"):
        return "📦"
    if low.endswith((".yaml", ".yml", ".json", ".toml", ".db")):
        return "⚙️"
    if low.endswith((".txt", ".caption", ".md", ".log")):
        return "📄"
    return "•"


def render_env_modal(csrf: str) -> str:
    return f"""
<div class="modal-backdrop" id="env-modal" aria-hidden="true">
  <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="env-modal-title" style="width:min(820px,100%)">
    <div class="modal-hdr">
      <h3 id="env-modal-title">Environment Configuration</h3>
      <button type="button" class="sm" onclick="window.closeEnvModal()">✕ Close</button>
    </div>
    <div class="modal-body">
      <div id="env-msg"></div>
      <p class="muted" style="margin:0 0 12px;font-size:12.5px">
        Saved to <code>/workspace/.config/aitk-workspace/env.json</code> so values persist across restarts. Leave a field blank to clear its saved override.
      </p>
      <form id="env-form" onsubmit="return window.saveEnvModal(event)">
        <input type="hidden" name="csrf" id="env-csrf" value="{csrf}">
        <div class="form-grid" id="env-known-grid" style="grid-template-columns:repeat(auto-fit,minmax(340px,1fr));gap:10px"></div>
        <div style="margin-top:14px;padding-top:12px;border-top:1px solid var(--border)">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
            <strong style="font-size:12.5px;color:#fff">Custom Variables</strong>
            <button type="button" class="sm" onclick="window.addCustomEnvRow('','')">+ Add Variable</button>
          </div>
          <div id="env-custom-rows" style="display:flex;flex-direction:column;gap:6px"></div>
        </div>
        <div style="display:flex;align-items:center;justify-content:flex-end;gap:8px;margin-top:14px;padding-top:12px;border-top:1px solid var(--border)">
          <button type="button" onclick="window.closeEnvModal()">Cancel</button>
          <button type="submit" class="primary" id="env-save-btn">Save Environment</button>
        </div>
      </form>
    </div>
  </div>
</div>
<script>
(function(){{
  const modal = document.getElementById('env-modal');
  function escE(s) {{
    return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
  }}
  function setEnvMsg(text, ok) {{
    const el = document.getElementById('env-msg');
    if (!text) {{ el.innerHTML = ''; return; }}
    el.innerHTML = '<div class="banner ' + (ok ? 'ok-b' : 'err-b') + '"><span></span><button type="button" class="sm" onclick="this.parentElement.remove()">✕</button></div>';
    el.querySelector('span').textContent = text;
  }}
  function renderEnvState(data) {{
    if (data.csrf) document.getElementById('env-csrf').value = data.csrf;
    const grid = document.getElementById('env-known-grid');
    grid.innerHTML = (data.fields || []).map((f, idx) => {{
      const badge = f.source === 'saved'
        ? '<span class="badge done" style="font-size:10px">saved</span>'
        : (f.source !== 'unset' ? '<span class="badge" style="font-size:10px">' + escE(f.source) + '</span>' : '');
      const inputId = 'env-f-' + idx;
      const typ = f.secret ? 'password' : 'text';
      const toggle = f.secret
        ? '<button type="button" class="sm" onclick="const i=document.getElementById(\\'' + inputId + '\\');const s=i.type===\\'password\\';i.type=s?\\'text\\':\\'password\\';this.textContent=s?\\'Hide\\':\\'Show\\'">Show</button>'
        : '';
      return '<div class="field">' +
        '<span class="lbl" style="display:flex;align-items:center;justify-content:space-between;gap:6px"><span>' + escE(f.label) + ' (<code>' + escE(f.key) + '</code>)</span>' + badge + '</span>' +
        '<input type="hidden" name="env_key" value="' + escE(f.key) + '">' +
        '<div style="display:flex;gap:5px"><input id="' + inputId + '" type="' + typ + '" name="env_val" class="mono" style="flex:1" value="' + escE(f.value || '') + '" placeholder="' + escE(f.placeholder || '') + '" autocomplete="off">' + toggle + '</div>' +
        '</div>';
    }}).join('');
    const customBox = document.getElementById('env-custom-rows');
    customBox.innerHTML = '';
    (data.custom || []).forEach(c => window.addCustomEnvRow(c.key, c.value));
  }}
  window.addCustomEnvRow = function(k, v) {{
    const row = document.createElement('div');
    row.style.cssText = 'display:flex;gap:6px;align-items:center';
    row.innerHTML =
      '<input name="env_key" class="mono" style="width:210px" placeholder="VAR_NAME" value="' + escE(k || '') + '">' +
      '<input name="env_val" class="mono" style="flex:1" placeholder="value" value="' + escE(v || '') + '">' +
      '<button type="button" class="sm danger" onclick="this.parentElement.remove()">✕</button>';
    document.getElementById('env-custom-rows').appendChild(row);
  }};
  window.openEnvModal = async function() {{
    setEnvMsg('', true);
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    const r = await fetch((window.HUB_BASE || '') + '/api/env', {{ credentials: 'same-origin' }});
    if (r.ok) renderEnvState(await r.json());
  }};
  window.closeEnvModal = function() {{
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');
  }};
  modal.addEventListener('click', e => {{ if (e.target === modal) window.closeEnvModal(); }});
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape' && modal.classList.contains('open')) window.closeEnvModal(); }});
  window.saveEnvModal = async function(ev) {{
    ev.preventDefault();
    const btn = document.getElementById('env-save-btn');
    btn.disabled = true;
    try {{
      const body = new URLSearchParams(new FormData(document.getElementById('env-form')));
      const r = await fetch((window.HUB_BASE || '') + '/env/save', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      setEnvMsg(data.message || data.error, r.ok && !data.error);
      if (data.fields) renderEnvState(data);
    }} catch (err) {{
      setEnvMsg('Save failed: ' + err, false);
    }} finally {{
      btn.disabled = false;
    }}
    return false;
  }};
}})();
</script>
"""


def render_remotes_modal(csrf: str) -> str:
    s3_meta = json.dumps(remotes.S3_PROVIDERS)
    oauth_meta = json.dumps({k: v["default_name"] for k, v in remotes.OAUTH_PROVIDERS.items()})
    provider_opts = "".join(
        f'<option value="{k}">{esc(v["label"])}</option>' for k, v in remotes.OAUTH_PROVIDERS.items()
    )
    s3_opts = "".join(
        f'<option value="{k}">{esc(v["label"])}</option>' for k, v in remotes.S3_PROVIDERS.items()
    )
    return f"""
<div class="modal-backdrop" id="remotes-modal" aria-hidden="true">
  <div class="modal-box" role="dialog" aria-modal="true" aria-labelledby="remotes-modal-title">
    <div class="modal-hdr">
      <h3 id="remotes-modal-title">Cloud Remotes &amp; Default Sync Directories</h3>
      <button type="button" class="sm" onclick="closeRemotesModal()">✕ Close</button>
    </div>
    <div class="modal-body">
      <div id="rm-msg"></div>
      <div class="card" style="margin-bottom:12px;background:#0f0f0f">
        <div class="card-head" style="margin-bottom:6px">
          <span class="card-title">Configured Remotes</span>
          <div class="act-row">
            <a class="btn sm" href="/remotes/export">⬇ Export rclone.conf</a>
            <label class="btn sm" style="margin:0;cursor:pointer">
              ⬆ Import .conf
              <input type="file" id="rm-import-file" accept=".conf,.cfg,.txt,text/plain" style="display:none" onchange="window.importRcloneFile(this)">
            </label>
          </div>
        </div>
        <div id="rm-list"></div>
      </div>

      <div class="card" style="margin-bottom:0;background:#0f0f0f">
        <div class="card-title" style="margin-bottom:4px">Add / Update Remote</div>
        <div class="provider-tabs" id="rm-tabs">
          <button type="button" class="pill active" data-pane="oauth">OAuth (Drive / Dropbox / Box)</button>
          <button type="button" class="pill" data-pane="s3">S3 / R2 / Wasabi</button>
          <button type="button" class="pill" data-pane="b2">Backblaze B2</button>
          <button type="button" class="pill" data-pane="sftp">SFTP / NAS</button>
          <button type="button" class="pill" data-pane="token">Token Paste</button>
          <button type="button" class="pill" data-pane="raw">Raw rclone.conf</button>
        </div>

        <div class="provider-pane active" data-pane="oauth" id="rm-oauth-pane">
          <div id="rm-oauth-step1">
            <form onsubmit="return submitRemoteForm(event, 'oauth-start')">
              <input type="hidden" name="csrf" value="{csrf}">
              <div class="form-grid">
                <div class="field"><span class="lbl">Service</span><select name="provider" id="rm-oauth-provider">{provider_opts}</select></div>
                <div class="field"><span class="lbl">Remote name</span><input name="name" id="rm-oauth-name" value="gdrive" required></div>
                <div class="field"><span class="lbl">Default sync dir</span><input name="default_dir" value="ai-toolkit" placeholder="ai-toolkit"></div>
              </div>
              <details style="margin:10px 0">
                <summary class="muted" style="cursor:pointer;font-size:12px">Custom OAuth Client ID / Secret (optional, avoids shared quota limits)</summary>
                <div class="form-grid" style="margin-top:8px">
                  <div class="field"><span class="lbl">Client ID</span><input name="client_id" placeholder="optional"></div>
                  <div class="field"><span class="lbl">Client secret</span><input type="password" name="client_secret" placeholder="optional"></div>
                </div>
                <p class="muted" style="margin:6px 0 0;font-size:11.5px">Redirect URI: <code>http://127.0.0.1:53682/</code></p>
              </details>
              <div style="margin-top:10px"><button class="primary">Start OAuth Sign-In</button></div>
            </form>
          </div>
          <div id="rm-oauth-step2" style="display:none"></div>
        </div>

        <div class="provider-pane" data-pane="s3">
          <form onsubmit="return submitRemoteForm(event, 's3')">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="form-grid">
              <div class="field"><span class="lbl">Provider</span><select name="provider" id="rm-s3-provider">{s3_opts}</select></div>
              <div class="field"><span class="lbl">Remote name</span><input name="name" id="rm-s3-name" value="r2" required></div>
              <div class="field"><span class="lbl">Default sync dir</span><input name="default_dir" value="ai-toolkit" placeholder="my-bucket/ai-toolkit"></div>
              <div class="field"><span class="lbl">Region</span><input name="region" id="rm-s3-region" value="auto"></div>
              <div class="field"><span class="lbl">Access Key ID</span><input name="access_key_id" required></div>
              <div class="field"><span class="lbl">Secret Access Key</span><input type="password" name="secret_access_key" required></div>
            </div>
            <div class="field" style="margin-top:8px">
              <span class="lbl">Endpoint URL (blank for AWS S3)</span>
              <input name="endpoint" id="rm-s3-endpoint" placeholder="https://&lt;account&gt;.r2.cloudflarestorage.com">
            </div>
            <div style="margin-top:10px"><button class="primary">Save S3 Remote</button></div>
          </form>
        </div>

        <div class="provider-pane" data-pane="b2">
          <form onsubmit="return submitRemoteForm(event, 'b2')">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="form-grid">
              <div class="field"><span class="lbl">Remote name</span><input name="name" value="b2" required></div>
              <div class="field"><span class="lbl">Default sync dir</span><input name="default_dir" value="ai-toolkit" placeholder="bucket-name/ai-toolkit"></div>
              <div class="field"><span class="lbl">Key ID</span><input name="account" required></div>
              <div class="field"><span class="lbl">Application Key</span><input type="password" name="key" required></div>
            </div>
            <div style="margin-top:10px"><button class="primary">Save B2 Remote</button></div>
          </form>
        </div>

        <div class="provider-pane" data-pane="sftp">
          <form onsubmit="return submitRemoteForm(event, 'sftp')">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="form-grid">
              <div class="field"><span class="lbl">Remote name</span><input name="name" value="nas" required></div>
              <div class="field"><span class="lbl">Host</span><input name="host" placeholder="storage.example.com" required></div>
              <div class="field"><span class="lbl">Port</span><input name="port" value="22"></div>
              <div class="field"><span class="lbl">User</span><input name="user" value="root" required></div>
              <div class="field"><span class="lbl">Password (or use PEM key below)</span><input type="password" name="password"></div>
              <div class="field"><span class="lbl">Default sync dir</span><input name="default_dir" value="ai-toolkit"></div>
            </div>
            <div class="field" style="margin-top:8px">
              <span class="lbl">SSH Private Key (PEM, optional instead of password)</span>
              <textarea name="key_pem" rows="3" class="mono" placeholder="-----BEGIN OPENSSH PRIVATE KEY-----"></textarea>
            </div>
            <div style="margin-top:10px"><button class="primary">Save SFTP Remote</button></div>
          </form>
        </div>

        <div class="provider-pane" data-pane="token">
          <form onsubmit="return submitRemoteForm(event, 'token')">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="form-grid">
              <div class="field"><span class="lbl">Backend type</span>
                <select name="type" id="rm-tok-type">
                  <option value="drive">drive (Google Drive)</option>
                  <option value="dropbox">dropbox</option>
                  <option value="onedrive">onedrive</option>
                  <option value="box">box</option>
                  <option value="pcloud">pcloud</option>
                  <option value="mega">mega</option>
                </select>
              </div>
              <div class="field"><span class="lbl">Remote name</span><input name="name" id="rm-tok-name" value="gdrive" required></div>
              <div class="field"><span class="lbl">Default sync dir</span><input name="default_dir" value="ai-toolkit"></div>
            </div>
            <div class="field" style="margin-top:8px">
              <span class="lbl">Token JSON (from local <code>rclone authorize</code>)</span>
              <textarea name="token" rows="3" class="mono" required placeholder='{{"access_token":"...","token_type":"Bearer",...}}'></textarea>
            </div>
            <div style="margin-top:10px"><button class="primary">Save Token Remote</button></div>
          </form>
        </div>

        <div class="provider-pane" data-pane="raw">
          <form onsubmit="return submitRemoteForm(event, 'raw')">
            <input type="hidden" name="csrf" value="{csrf}">
            <div class="field">
              <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:4px">
                <span class="lbl">Full <code>rclone.conf</code></span>
                <div class="act-row">
                  <a class="btn sm" href="/remotes/export">⬇ Download rclone.conf</a>
                  <button type="button" class="sm" onclick="navigator.clipboard.writeText(document.getElementById('rm-raw-text').value)">Copy</button>
                </div>
              </div>
              <textarea name="config" id="rm-raw-text" rows="11" class="mono"></textarea>
            </div>
            <div style="margin-top:10px"><button class="primary">Save rclone.conf</button></div>
          </form>
        </div>
      </div>
    </div>
  </div>
</div>
<script>
(function(){{
  const CSRF = {json.dumps(csrf)};
  const S3_META = {s3_meta};
  const OAUTH_DEFAULTS = {oauth_meta};
  const modal = document.getElementById('remotes-modal');
  let oauthNameTouched = false, s3NameTouched = false, tokNameTouched = false;

  document.querySelectorAll('#rm-tabs [data-pane]').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('#rm-tabs [data-pane]').forEach(b => b.classList.toggle('active', b === btn));
      document.querySelectorAll('#remotes-modal .provider-pane').forEach(p => p.classList.toggle('active', p.dataset.pane === btn.dataset.pane));
    }});
  }});

  const oauthProv = document.getElementById('rm-oauth-provider');
  const oauthName = document.getElementById('rm-oauth-name');
  oauthName.addEventListener('input', () => {{ oauthNameTouched = true; }});
  oauthProv.addEventListener('change', () => {{
    if (!oauthNameTouched || Object.values(OAUTH_DEFAULTS).includes(oauthName.value)) {{
      oauthName.value = OAUTH_DEFAULTS[oauthProv.value] || oauthProv.value;
    }}
  }});

  const s3Prov = document.getElementById('rm-s3-provider');
  const s3Name = document.getElementById('rm-s3-name');
  const s3Region = document.getElementById('rm-s3-region');
  const s3End = document.getElementById('rm-s3-endpoint');
  s3Name.addEventListener('input', () => {{ s3NameTouched = true; }});
  s3Prov.addEventListener('change', () => {{
    const m = S3_META[s3Prov.value] || {{}};
    if (!s3NameTouched || ['r2','s3','wasabi'].includes(s3Name.value)) s3Name.value = m.default_name || 's3';
    s3Region.value = m.region || 'auto';
    s3End.placeholder = m.endpoint_hint || '';
  }});

  const tokType = document.getElementById('rm-tok-type');
  const tokName = document.getElementById('rm-tok-name');
  tokName.addEventListener('input', () => {{ tokNameTouched = true; }});
  tokType.addEventListener('change', () => {{
    if (!tokNameTouched || ['gdrive','drive','dropbox','onedrive','box','pcloud','mega'].includes(tokName.value)) {{
      tokName.value = tokType.value === 'drive' ? 'gdrive' : tokType.value;
    }}
  }});

  function setMsg(text, ok) {{
    const el = document.getElementById('rm-msg');
    if (!text) {{ el.innerHTML = ''; return; }}
    el.innerHTML = '<div class="banner ' + (ok ? 'ok-b' : 'err-b') + '">' +
      '<span></span><button type="button" class="sm" onclick="this.parentElement.remove()">✕</button></div>';
    el.querySelector('span').textContent = text;
  }}

  function renderModalState(data) {{
    const listEl = document.getElementById('rm-list');
    const remotes = data.remotes || [];
    window.CURRENT_REMOTES = remotes;
    if (typeof window.onRemotesUpdated === 'function') window.onRemotesUpdated(remotes);
    if (window.self !== window.top) {{
      try {{ window.parent.postMessage({{ type: 'remotes-updated', remotes: remotes }}, location.origin); }} catch (e) {{}}
    }}
    if (!remotes.length) {{
      listEl.innerHTML = '<p class="muted" style="margin:4px 0">No remotes configured yet — add Google Drive, Dropbox, R2/S3, B2, or SFTP below.</p>';
    }} else {{
      let html = '<div class="table-wrap"><table class="dense"><thead><tr><th>Name</th><th>Backend</th><th>Default Sync Dir</th><th class="act">Actions</th></tr></thead><tbody>';
      remotes.forEach(r => {{
        html += '<tr>' +
          '<td><strong>' + escapeHtml(r.name) + '</strong></td>' +
          '<td class="muted">' + escapeHtml(r.type) + '</td>' +
          '<td><div style="display:flex;gap:5px;align-items:center">' +
            '<input class="mono" style="padding:3px 7px;width:190px;font-size:12px" id="dd-' + escapeHtml(r.name) + '" value="' + escapeHtml(r.default_dir || '') + '" placeholder="ai-toolkit">' +
            '<button type="button" class="sm" onclick="saveDefaultDir(' + JSON.stringify(r.name) + ', this)">Save dir</button>' +
          '</div></td>' +
          '<td class="act"><div class="act-row">' +
            '<button type="button" class="sm" onclick="remoteAct(\\'test\\',' + JSON.stringify(r.name) + ',this)">Test</button>' +
            '<button type="button" class="sm danger" onclick="if(confirm(\\'Delete remote ' + escapeHtml(r.name) + '?\\')) remoteAct(\\'delete\\',' + JSON.stringify(r.name) + ',this)">Delete</button>' +
          '</div></td></tr>';
      }});
      html += '</tbody></table></div>';
      listEl.innerHTML = html;
    }}
    const rawEl = document.getElementById('rm-raw-text');
    if (rawEl && typeof data.raw === 'string') rawEl.value = data.raw;

    const s1 = document.getElementById('rm-oauth-step1');
    const s2 = document.getElementById('rm-oauth-step2');
    if (data.oauth && data.oauth.active) {{
      s1.style.display = 'none';
      s2.style.display = 'block';
      s2.innerHTML =
        '<div class="banner" style="display:block">' +
        '<p style="margin:0 0 8px"><strong>Connecting ' + escapeHtml(data.oauth.label) + ' as <code>' + escapeHtml(data.oauth.name) + '</code></strong> (default dir: <code>' + escapeHtml(data.oauth.default_dir || 'ai-toolkit') + '</code>)</p>' +
        '<ol style="margin:0 0 10px;padding-left:20px;line-height:1.55">' +
        '<li><a href="' + escapeHtml(data.oauth.sign_in_url) + '" target="_blank" rel="noopener noreferrer"><strong>Open ' + escapeHtml(data.oauth.label) + ' sign-in page ↗</strong></a> and authorize access.</li>' +
        '<li>Your browser will redirect to <code>http://127.0.0.1:53682/?state=...&amp;code=...</code> (which refuses to connect locally). Copy that entire URL from the address bar and paste it below:</li>' +
        '</ol>' +
        '<form onsubmit="return submitRemoteForm(event, \\'oauth-finish\\')">' +
        '<input type="hidden" name="csrf" value="' + escapeHtml(CSRF) + '">' +
        '<div style="display:flex;gap:8px;flex-wrap:wrap">' +
        '<input name="callback" style="flex:1 1 360px" required placeholder="http://127.0.0.1:53682/?state=...&code=...">' +
        '<button class="primary">Complete Sign-In</button>' +
        '<button type="button" class="danger" onclick="remoteAct(\\'oauth-cancel\\',\\'\\',this)">Cancel</button>' +
        '</div></form></div>';
    }} else {{
      s1.style.display = 'block';
      s2.style.display = 'none';
      s2.innerHTML = '';
    }}
  }}

  function escapeHtml(s) {{
    return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
  }}

  window.loadRemotesModal = async function() {{
    const r = await fetch((window.HUB_BASE || '') + '/api/remotes', {{ credentials: 'same-origin' }});
    if (r.ok) renderModalState(await r.json());
  }};

  window.openRemotesModal = function() {{
    modal.classList.add('open');
    modal.setAttribute('aria-hidden', 'false');
    window.loadRemotesModal();
  }};

  window.closeRemotesModal = function() {{
    modal.classList.remove('open');
    modal.setAttribute('aria-hidden', 'true');
  }};

  modal.addEventListener('click', e => {{ if (e.target === modal) window.closeRemotesModal(); }});
  document.addEventListener('keydown', e => {{ if (e.key === 'Escape' && modal.classList.contains('open')) window.closeRemotesModal(); }});

  window.saveDefaultDir = async function(name, btn) {{
    const input = document.getElementById('dd-' + name);
    const body = new URLSearchParams({{ csrf: CSRF, name: name, default_dir: input ? input.value : '' }});
    btn.disabled = true;
    try {{
      const r = await fetch((window.HUB_BASE || '') + '/remotes/set-default-dir', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      setMsg(data.message || data.error, r.ok && !data.error);
      if (data.remotes) renderModalState(data);
    }} finally {{ btn.disabled = false; }}
  }};

  window.remoteAct = async function(act, name, btn) {{
    if (btn) btn.disabled = true;
    try {{
      const body = new URLSearchParams({{ csrf: CSRF, name: name }});
      const r = await fetch((window.HUB_BASE || '') + '/remotes/' + act, {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      setMsg(data.message || data.error, r.ok && !data.error);
      if (data.remotes) renderModalState(data);
    }} finally {{ if (btn) btn.disabled = false; }}
  }};

  window.importRcloneFile = async function(input) {{
    const f = input.files && input.files[0];
    if (!f) return;
    try {{
      const text = await f.text();
      if (!text.trim()) {{ setMsg('Selected file is empty.', false); return; }}
      const body = new URLSearchParams({{ csrf: CSRF, config: text }});
      const r = await fetch((window.HUB_BASE || '') + '/remotes/raw', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      setMsg(data.message || data.error, r.ok && !data.error);
      if (data.remotes) renderModalState(data);
    }} catch (err) {{
      setMsg('Import failed: ' + err, false);
    }} finally {{
      input.value = '';
    }}
  }};

  window.submitRemoteForm = async function(ev, act) {{
    ev.preventDefault();
    const form = ev.target;
    const btn = form.querySelector('button.primary, button.danger');
    if (btn) btn.disabled = true;
    try {{
      const body = new URLSearchParams(new FormData(form));
      const r = await fetch((window.HUB_BASE || '') + '/remotes/' + act, {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      setMsg(data.message || data.error, r.ok && !data.error);
      if (data.remotes) renderModalState(data);
    }} catch (err) {{
      setMsg('Request failed: ' + err, false);
    }} finally {{
      if (btn) btn.disabled = false;
    }}
    return false;
  }};
}})();
</script>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "ai-toolkit-workspace"
    sys_version = ""

    def log_message(self, fmt, *args):
        sys.stdout.write(f"[hub] {self.address_string()} {fmt % args}\n")

    # ---------------------------------------------------------------- helpers

    def wants_json(self) -> bool:
        accept = self.headers.get("Accept", "")
        xhr = self.headers.get("X-Requested-With", "")
        return "application/json" in accept or xhr == "XMLHttpRequest"

    def session(self) -> str | None:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
        except CookieError:
            return None
        morsel = cookie.get("hub_session")
        if not morsel:
            return None
        token = morsel.value
        with SESSIONS_LOCK:
            expires = SESSIONS.get(token)
            if expires is None or expires < time.time():
                SESSIONS.pop(token, None)
                return None
        return token

    def secure_cookie(self) -> bool:
        proto = self.headers.get("X-Forwarded-Proto", "").lower()
        host = self.headers.get("Host", "").split(":")[0].lower()
        return proto == "https" or host.endswith(".proxy.runpod.net")

    def security_headers(self):
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def send_json(self, payload, status: int = 200):
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)

    def send_html(self, body: str, status: int = 200, extra_headers: dict | None = None):
        data = rebase_html(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; media-src 'self'; connect-src 'self'; frame-ancestors 'self'; form-action 'self'",
        )
        self.security_headers()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, location: str, extra_headers: dict | None = None):
        self.send_response(303)
        self.send_header("Location", with_base(location))
        self.send_header("Content-Length", "0")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()

    def page(self, title: str, body: str, session: str | None, active_nav: str = "", refresh: int | None = None, embed: bool = False) -> str:
        nav = ""
        if session:
            def nav_cls(key: str) -> str:
                return ' class="active"' if active_nav == key else ""

            nav = (
                '<nav>'
                '<a href="/~/">Workspace Shell</a>'
                f'<a href="/runs"{nav_cls("runs")}>Runs</a>'
                f'<a href="/datasets"{nav_cls("datasets")}>Datasets</a>'
                f'<a href="/browse/"{nav_cls("files")}>Files</a>'
                f'<a href="/sync"{nav_cls("sync")}>Sync &amp; Status</a>'
                '</nav>'
                f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
                '<button class="sm">Log out</button></form>'
            )
        meta = f'<meta http-equiv="refresh" content="{refresh}">' if refresh else ""
        html_cls = ' class="in-iframe"' if embed else ""
        hub_base_js = f"<script>window.HUB_BASE={json.dumps(BASE_PATH)};</script><script>{COMMON_JS}</script>"
        return (
            f'<!doctype html><html{html_cls}><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"{meta}<title>{esc(title)} · {BRAND}</title><style>{CSS}</style></head>"
            f'<body><header class="standalone-hdr"><span class="brand">{BRAND}</span>{nav}</header>'
            f'<main class="wrap">{body}</main>{hub_base_js}</body></html>'
        )

    def read_form(self) -> dict[str, str] | None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return None
        if length > MAX_FORM_BYTES:
            return None
        raw = self.rfile.read(length).decode("utf-8", errors="replace")
        self.form_lists = parse_qs(raw, keep_blank_values=True)
        return {k: v[0] for k, v in self.form_lists.items()}

    # ---------------------------------------------------------------- routing

    def do_GET(self):
        try:
            self.route_get()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        try:
            self.route_post()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def route_get(self):
        url = urlsplit(self.path)
        path = unquote(url.path)
        query = parse_qs(url.query)
        embed = query.get("embed", [""])[0] == "1"
        if path == "/login":
            return self.send_html(self.login_page("", safe_next(query.get("next", ["/"])[0])))
        if path == "/auth":
            self.send_response(204 if self.session() else 401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        session = self.session()
        if not session:
            if self.wants_json() or path.startswith("/api/"):
                return self.send_json({"error": "unauthenticated"}, 401)
            return self.redirect("/login")
        if path == "/api/status":
            return self.status(session)
        if path == "/api/remotes":
            return self.api_remotes(session)
        if path == "/api/env":
            return self.send_json(get_env_config_payload())
        if path == "/api/workspace-usage":
            return self.send_json({"items": scan_workspace_breakdown()})
        if path == "/api/file-text":
            return self.api_file_text(query.get("path", [""])[0])
        if path == "/api/logs":
            svc = query.get("service", ["aitk"])[0]
            try:
                max_b = int(query.get("bytes", ["32768"])[0])
            except ValueError:
                max_b = 32768
            return self.send_json({
                "service": svc,
                "services": supervisor_statuses(),
                "logs": read_service_logs(svc, max_b),
            })
        if path == "/api/job":
            jid = query.get("id", [""])[0]
            job = JOBS.get(jid)
            if not job:
                return self.send_json({"error": "job not found"}, 404)
            return self.send_json({"job": serialize_job(job, include_tail=True)})
        if path == "/logout":
            body = (
                '<div class="card"><h3>Sign out of AI-Toolkit Workspace?</h3>'
                f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{csrf_for(session)}">'
                '<button class="danger">Log out</button></form></div>'
            )
            return self.send_html(self.page("Log out", body, session, embed=embed))
        if path == "/":
            return self.redirect("/runs")
        if path == "/runs":
            return self.runs_page(session, "", embed=embed)
        if path.startswith("/browse/") or path == "/browse":
            sub = path[len("/browse/"):] if path.startswith("/browse/") else ""
            try:
                page_num = max(1, int(query.get("page", ["1"])[0]))
            except ValueError:
                page_num = 1
            sort_by = query.get("sort", ["name"])[0]
            return self.browse(sub, session, embed=embed, page_num=page_num, sort_by=sort_by)
        if path.startswith("/dl/"):
            return self.download(path[len("/dl/"):], inline="inline" in query)
        if path.startswith("/zip/") or path == "/zip":
            sub = path[len("/zip/"):] if path.startswith("/zip/") else ""
            return self.zip_dir(sub)
        if path == "/sync":
            open_remotes = query.get("remotes", [""])[0] == "1"
            open_env = query.get("env", [""])[0] == "1"
            focus_job = query.get("job", [""])[0]
            return self.sync_page(session, query.get("path", [""])[0], "", embed=embed, open_remotes=open_remotes, open_env=open_env, focus_job=focus_job)
        if path.startswith("/jobs/"):
            return self.job_page(path[len("/jobs/"):], session, embed=embed)
        if path == "/remotes/export":
            return self.remotes_export()
        if path == "/remotes":
            return self.redirect("/sync?remotes=1")
        if path == "/pod":
            return self.pod_page(session, "", embed=embed)
        if path == "/datasets":
            return self.datasets_page(session, "", embed=embed)
        if path == "/datasets/plan":
            return self.dataset_plan_page(session, {k: v[0] for k, v in query.items()}, embed=embed)
        if path == "/datasets/export":
            return self.dataset_export_page(session, query, embed=embed)
        if path == "/datasets/export.zip":
            return self.dataset_export_download(query)
        self.send_error(404)

    def route_post(self):
        path = urlsplit(self.path).path
        if path in ("/datasets/upload", "/datasets/upload-chunk", "/files/upload-chunk"):
            session = self.session()
            if not session:
                if self.wants_json():
                    return self.send_json({"error": "session expired, please sign in again"}, 401)
                return self.redirect("/login")
            if path == "/datasets/upload":
                return self.dataset_upload(session)
            if path == "/datasets/upload-chunk":
                return self.dataset_upload_chunk(session)
            return self.files_upload_chunk(session)
        form = self.read_form()
        if form is None:
            return self.send_error(413)
        if path == "/login":
            return self.login(form)
        session = self.session()
        if not session:
            if self.wants_json():
                return self.send_json({"error": "unauthenticated"}, 401)
            return self.redirect("/login")
        if not hmac.compare_digest(form.get("csrf", ""), csrf_for(session)):
            if self.wants_json():
                return self.send_json({"error": "invalid CSRF token (reload page)"}, 403)
            return self.send_error(403, "bad csrf token")
        if path == "/logout":
            with SESSIONS_LOCK:
                SESSIONS.pop(session, None)
                _save_sessions()
            cookie = "hub_session=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax"
            if self.secure_cookie():
                cookie += "; Secure"
            return self.redirect("/login", {"Set-Cookie": cookie})
        if path == "/sync/run":
            return self.start_transfer(form, session)
        if path == "/sync/quick":
            return self.quick_sync(form, session)
        if path == "/sync/dataset-zip":
            return self.dataset_zip_sync(form, session)
        if path == "/sync/datasets-bundle":
            return self.datasets_bundle_sync(form, session)
        if path == "/files/save":
            return self.file_save(form)
        if path == "/files/delete":
            return self.file_delete(form)
        if path.startswith("/jobs/stop/"):
            return self.stop_job(path[len("/jobs/stop/"):])
        if path == "/datasets/import":
            return self.dataset_import(form, session)
        if path == "/datasets/export":
            return self.dataset_export_start(form, session)
        if path == "/datasets/pull-zips":
            return self.datasets_pull_zips(form, session)
        if path == "/env/save":
            return self.env_save(session)
        if path.startswith("/remotes/"):
            return self.remotes_post(path[len("/remotes/"):], form, session)
        if path.startswith("/pod/"):
            return self.pod_action(path[len("/pod/"):], session)
        if path == "/service/restart":
            return self.service_restart(form)
        self.send_error(404)

    # ---------------------------------------------------------------- auth

    def login_page(self, error: str, next_path: str = "/") -> str:
        pinfo = pod.info()
        gpus = gpu_status()
        meta_bits = []
        if pinfo["pod_id"]:
            meta_bits.append(f"pod {pinfo['pod_id']}")
        if pinfo["datacenter"]:
            meta_bits.append(pinfo["datacenter"])
        if gpus:
            meta_bits.append(gpus[0]["name"])
        pill = f'<div class="meta-pill">{esc(" · ".join(meta_bits))}</div>' if meta_bits else ""
        err = f'<div class="err-box">{esc(error)}</div>' if error else ""
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>Sign in · {BRAND}</title><style>{LOGIN_CSS}</style></head><body>"
            '<div class="login-card">'
            f'<div class="brand-row"><span class="brand-dot"></span><h1>{BRAND}</h1></div>'
            '<p class="sub">Sign in to access AI Toolkit, datasets, workspace files, and cloud sync.</p>'
            f"{pill}{err}"
            '<form method="post" action="/login">'
            f'<input type="hidden" name="next" value="{esc(next_path)}">'
            '<label for="pw">Access password</label>'
            '<div class="pw-wrap">'
            '<input id="pw" type="password" name="password" autocomplete="current-password" autofocus required placeholder="Enter workspace password">'
            '<button type="button" class="pw-toggle" onclick="const i=document.getElementById(\'pw\');const s=i.type===\'password\';i.type=s?\'text\':\'password\';this.textContent=s?\'Hide\':\'Show\'">Show</button>'
            '</div>'
            '<button class="submit" type="submit">Sign in</button>'
            '</form>'
            '<p class="foot">Single shared session across AI Toolkit &amp; Workspace tools.</p>'
            '</div></body></html>'
        )

    def login(self, form: dict[str, str]):
        next_path = safe_next(form.get("next", "/"))
        if not hmac.compare_digest(form.get("password", "").encode(), PASSWORD.encode()):
            time.sleep(1)
            return self.send_html(self.login_page("Incorrect password — check ACCESS_PASSWORD or container startup logs.", next_path), 401)
        token = secrets.token_urlsafe(32)
        now = time.time()
        with SESSIONS_LOCK:
            for key in [k for k, exp in SESSIONS.items() if exp < now]:
                del SESSIONS[key]
            SESSIONS[token] = now + SESSION_TTL
            _save_sessions()
        cookie = f"hub_session={token}; Path=/; Max-Age={SESSION_TTL}; HttpOnly; SameSite=Lax"
        if self.secure_cookie():
            cookie += "; Secure"
        self.redirect("/~" + next_path, {"Set-Cookie": cookie})

    def status(self, session: str):
        usage = shutil.disk_usage(ROOT)
        with JOBS_LOCK:
            ordered = sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:15]
            jobs = [serialize_job(j) for j in ordered]
        rem_details = remotes.remote_details()
        aitk_jobs = aitk_jobs_summary(include_loss=False)
        active_train = next((j for j in aitk_jobs if j["status"] in ("running", "stopping", "queued")), None)
        self.send_json({
            "brand": BRAND,
            "csrf": csrf_for(session),
            "workspace": {"path": str(ROOT), "free": usage.free, "total": usage.total},
            "gpus": gpu_status(),
            "jobs": jobs,
            "aitk_active": active_train,
            "base": BASE_PATH,
            "pod": pod.info(),
            "remotes": [r["name"] for r in rem_details],
            "remote_details": rem_details,
            "services": supervisor_statuses(),
        })

    def api_remotes(self, session: str):
        self.send_json({
            "remotes": remotes.remote_details(),
            "oauth": OAUTH.state_dict(),
            "raw": remotes.read_raw(),
            "csrf": csrf_for(session),
        })

    # ---------------------------------------------------------------- runs

    def runs_page(self, session: str, message: str, embed: bool = False):
        csrf = csrf_for(session)
        out_root = training_root()
        inside = out_root == ROOT or out_root.is_relative_to(ROOT)
        rem_details = remotes.remote_details()
        primary_remote = rem_details[0]["name"] if rem_details else ""
        rem_opts = "".join(
            f'<option value="{esc(r["name"])}">{esc(r["name"])} ({esc(r["type"])} · {esc(r["default_dir"] or "/")})</option>'
            for r in rem_details
        )

        jobs_by_name = {j["name"]: j for j in aitk_jobs_summary(include_loss=True)}
        run_dirs: list[Path] = []
        if out_root.is_dir():
            try:
                with os.scandir(out_root) as it:
                    run_dirs = [
                        Path(de.path)
                        for de in it
                        if not de.name.startswith(".") and de.is_dir(follow_symlinks=True)
                    ]
            except OSError:
                run_dirs = []

        def _run_sort_key(d: Path):
            j = jobs_by_name.get(d.name)
            is_live = 0 if (j and j["status"] in ("running", "queued", "stopping")) else 1
            try:
                mt = d.stat().st_mtime
            except OSError:
                mt = 0.0
            return (is_live, -mt, d.name.lower())

        run_dirs.sort(key=_run_sort_key)

        cards: list[str] = []
        gallery_items: list[dict] = []
        for rdir in run_dirs:
            rname = rdir.name
            rrel = rel_of(rdir) if inside else ""
            jmeta = jobs_by_name.get(rname)
            status_lbl = jmeta["status"] if jmeta else "saved"
            is_active = status_lbl in ("running", "queued", "stopping")
            st_cls = "running" if is_active else ("done" if status_lbl in ("completed", "done", "saved") else "")

            ckpts: list[tuple[int, str, int, float]] = []
            opt_bytes = 0
            has_cfg = False
            has_notes = False
            try:
                with os.scandir(rdir) as rit:
                    for de in rit:
                        if not de.is_file(follow_symlinks=False):
                            continue
                        low = de.name.lower()
                        if low.endswith((".safetensors", ".ckpt")):
                            st = de.stat()
                            m = CKPT_STEP_RE.search(de.name)
                            step_num = int(m.group(1)) if m else 999999999
                            ckpts.append((step_num, de.name, st.st_size, st.st_mtime))
                        elif low.startswith("optimizer") and low.endswith(".pt"):
                            try:
                                opt_bytes += de.stat().st_size
                            except OSError:
                                pass
                        elif de.name in ("config.yaml", ".job_config.json"):
                            has_cfg = True
                        elif de.name == "notes.md":
                            has_notes = True
            except OSError:
                pass
            ckpts.sort(key=lambda c: (c[0], c[1]))

            samples_dir = rdir / "samples"
            sample_files: list[tuple[int, int, str]] = []
            if samples_dir.is_dir():
                try:
                    with os.scandir(samples_dir) as sit:
                        for sde in sit:
                            if sde.name.startswith(".") or not sde.is_file(follow_symlinks=False):
                                continue
                            slow = sde.name.lower()
                            if slow.endswith((".jpg", ".jpeg", ".png", ".webp")):
                                sm = STEP_SAMPLE_RE.search(sde.name)
                                s_step = int(sm.group(1)) if sm else -1
                                s_idx = int(sm.group(2)) if sm else 0
                                sample_files.append((s_step, s_idx, sde.name))
                except OSError:
                    pass
            sample_files.sort(key=lambda x: (-x[0], x[1], x[2]))

            chips = []
            if jmeta and jmeta["total_steps"]:
                pct_txt = f" ({jmeta['percent']}%)" if jmeta["percent"] is not None else ""
                chips.append(f'<span class="stat-chip"><span class="k">Step</span>{jmeta["step"]}/{jmeta["total_steps"]}{pct_txt}</span>')
            if jmeta and jmeta.get("speed"):
                chips.append(f'<span class="stat-chip"><span class="k">Speed</span>{esc(jmeta["speed"])}</span>')
            if jmeta and jmeta.get("elapsed_sec"):
                chips.append(f'<span class="stat-chip"><span class="k">Runtime</span>{esc(_format_eta(jmeta["elapsed_sec"]))}</span>')
            if jmeta and jmeta.get("eta"):
                chips.append(f'<span class="stat-chip"><span class="k">ETA</span>{esc(jmeta["eta"])}</span>')
            if jmeta and jmeta.get("loss") is not None:
                chips.append(f'<span class="stat-chip"><span class="k">Loss</span>{jmeta["loss"]:.4f}</span>')
            if jmeta and jmeta.get("trigger_word"):
                chips.append(f'<span class="stat-chip"><span class="k">Trigger</span>{esc(jmeta["trigger_word"])}</span>')
            chips.append(f'<span class="stat-chip"><span class="k">Checkpoints</span>{len(ckpts)}</span>')
            chips.append(f'<span class="stat-chip"><span class="k">Samples</span>{len(sample_files)}</span>')
            if opt_bytes:
                chips.append(f'<span class="stat-chip"><span class="k">Optimizer</span>{human_size(opt_bytes)}</span>')

            aitk_job_btn = ""
            if jmeta and jmeta.get("id"):
                jurl = f"/jobs/{quote(jmeta['id'])}"
                aitk_job_btn = (
                    f'<a class="btn sm primary" href="/~{jurl}" target="_top" '
                    f'onclick="return openInAitk({esc(json.dumps(jurl))}, event)">Open Job in AI Toolkit ↗</a>'
                )
            sync_run_btn = ""
            if primary_remote and inside:
                sync_run_btn = (
                    f'<button type="button" class="sm primary" onclick="syncRunFolder(this, {esc(json.dumps(rrel))})">'
                    f'⬆ Backup Run</button>'
                )
            cfg_btn = ""
            if inside and (rdir / "config.yaml").is_file():
                cfg_rel = f"{rrel}/config.yaml"
                cfg_btn = f'<button type="button" class="sm" onclick="openTextModal({esc(json.dumps(cfg_rel))})">config.yaml</button>'
            notes_btn = ""
            if inside and has_notes:
                notes_rel = f"{rrel}/notes.md"
                notes_btn = f'<button type="button" class="sm" onclick="openTextModal({esc(json.dumps(notes_rel))})">notes.md</button>'
            files_btn = f'<a class="btn sm" href="/browse/{url_path(rrel)}/">Files</a>' if inside else ""
            zip_btn = f'<a class="btn sm" href="/zip/{url_path(rrel)}">Zip run</a>' if inside else ""

            ckpt_html = ""
            if ckpts and inside:
                crows = []
                for step_num, cname, csize, cmtime in reversed(ckpts):
                    crel = f"{rrel}/{cname}"
                    chref = url_path(crel)
                    step_badge = f"step {step_num}" if step_num < 999999999 else "final"
                    push_c = (
                        f'<button type="button" class="sm" onclick="syncSingleCkpt(this, {esc(json.dumps(crel))})">⬆ Cloud</button>'
                        if primary_remote
                        else ""
                    )
                    crows.append(
                        f'<tr><td class="name-cell"><span class="ico">🧠</span><strong>{esc(cname)}</strong> <span class="badge">{step_badge}</span></td>'
                        f'<td class="num">{human_size(csize)}</td>'
                        f'<td class="date">{datetime.fromtimestamp(cmtime).strftime("%Y-%m-%d %H:%M")}</td>'
                        f'<td class="act"><div class="act-row">{push_c}<a class="btn sm" href="/dl/{chref}">⬇ Download</a></div></td></tr>'
                    )
                ckpt_html = (
                    '<div class="table-wrap" style="margin-top:8px"><table class="dense">'
                    f'<tbody>{"".join(crows)}</tbody></table></div>'
                )

            sample_html = ""
            if sample_files and inside:
                shown = sample_files[:12]
                tiles = []
                for s_step, s_idx, sname in shown:
                    srel = f"{rrel}/samples/{sname}"
                    raw_surl = f"/dl/{url_path(srel)}?inline=1"
                    g_idx = len(gallery_items)
                    lbl = f"step {s_step} #{s_idx}" if s_step >= 0 else sname
                    gallery_items.append({"src": with_base(raw_surl), "title": f"{rname} · {lbl} ({sname})"})
                    tiles.append(
                        f'<div class="sample-tile" onclick="openSampleLight({g_idx})">'
                        f'<img loading="lazy" src="{esc(raw_surl)}" alt="{esc(lbl)}">'
                        f'<div class="cap"><span>{esc(lbl)}</span></div></div>'
                    )
                more_link = (
                    f'<div style="margin-top:6px;font-size:12px"><a href="/browse/{url_path(rrel + "/samples")}/">View all {len(sample_files)} sample images &rarr;</a></div>'
                    if len(sample_files) > len(shown)
                    else ""
                )
                sample_html = f'<div class="sample-strip">{"".join(tiles)}</div>{more_link}'

            pbar_html = ""
            if jmeta and jmeta["percent"] is not None and is_active:
                pbar_html = f'<div class="pbar" style="margin:8px 0"><i style="width:{jmeta["percent"]}%"></i></div>'

            cards.append(
                f'<div class="run-card{" active-run" if is_active else ""}">'
                f'<div class="card-head" style="margin-bottom:4px">'
                f'<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">'
                f'<h3 class="card-title" style="font-size:15px">{esc(rname)}</h3>'
                f'<span class="badge {st_cls}">{esc(status_lbl)}</span>'
                + (f'<span class="muted" style="font-size:12px">datasets: {esc(", ".join(jmeta["datasets"]))}</span>' if jmeta and jmeta["datasets"] else "")
                + f'</div>'
                f'<div class="act-row" style="flex-wrap:wrap">{aitk_job_btn}{sync_run_btn}{cfg_btn}{notes_btn}{files_btn}{zip_btn}</div>'
                f'</div>'
                f'{pbar_html}'
                f'<div class="stat-chips">{"".join(chips)}</div>'
                f'{ckpt_html}{sample_html}'
                f'</div>'
            )

        empty_html = (
            f'<div class="card"><p class="muted" style="margin:0">No training output folders in <code>{esc(out_root)}</code> yet. '
            '<a href="/~/jobs/new" target="_top" onclick="return openInAitk(\'/jobs/new\', event)">Create a job in AI Toolkit ↗</a></p></div>'
        )
        top_sync = ""
        if rem_details:
            top_sync = (
                f'<select id="runs-remote" style="min-width:185px">{rem_opts}</select>'
                '<button type="button" class="sm primary" onclick="syncAllRuns(this)">⬆ Backup All Runs</button>'
            )
        else:
            top_sync = '<a class="btn sm accent pill" href="/sync?remotes=1">+ Configure Cloud Remote</a>'

        msg = f'<div class="banner">{message}</div>' if message else ""
        body = f"""{msg}
<div class="toolbar">
  <strong style="color:#fff">Training Runs</strong>
  <span class="muted" style="font-size:12px">{len(run_dirs)} run(s) in <code>{esc(out_root)}</code></span>
  <div class="spacer"></div>
  {top_sync}
  <a class="btn sm" href="/~/jobs" target="_top" onclick="return openInAitk('/jobs', event)">All Jobs in AI Toolkit ↗</a>
</div>
{"".join(cards) if cards else empty_html}

<div class="modal-backdrop" id="sample-modal" onclick="if(event.target===this)closeSampleLight()">
  <div class="modal-box" style="width:94vw;max-width:1680px;height:92vh;max-height:92vh">
    <div class="modal-hdr">
      <h3 id="sample-modal-title">Sample</h3>
      <div class="act-row">
        <button type="button" class="sm" onclick="stepSampleLight(-1)">&larr; Prev</button>
        <button type="button" class="sm" onclick="stepSampleLight(1)">Next &rarr;</button>
        <button type="button" class="sm" onclick="closeSampleLight()">✕</button>
      </div>
    </div>
    <div class="modal-body" style="flex:1;display:flex;align-items:center;justify-content:center;overflow:auto"><img id="sample-modal-img" style="max-width:100%;max-height:100%;object-fit:contain;border-radius:6px" alt=""></div>
  </div>
</div>

{self._text_editor_modal_html(csrf)}

<script>
(function(){{
  const CSRF = {json.dumps(csrf)};
  const GALLERY = {json.dumps(gallery_items)};
  let curIdx = 0;

  function selectedRemote() {{
    const el = document.getElementById('runs-remote');
    return el ? el.value : '';
  }}

  window.syncAllRuns = function(btn) {{
    const rem = selectedRemote();
    if (!rem) return;
    window.quickSync(btn, {{ csrf: CSRF, direction: 'push', local: 'ai-toolkit/output', remote: rem, skip_run_bloat: '1', include_configs: '1' }});
  }};

  window.syncRunFolder = function(btn, relPath) {{
    const rem = selectedRemote();
    if (!rem) return;
    window.quickSync(btn, {{ csrf: CSRF, direction: 'push', local: relPath, remote: rem, skip_run_bloat: '1', include_configs: '1' }});
  }};

  window.syncSingleCkpt = function(btn, relPath) {{
    const rem = selectedRemote();
    if (!rem) return;
    window.quickSync(btn, {{ csrf: CSRF, direction: 'push', local: relPath, remote: rem }});
  }};

  window.openSampleLight = function(idx) {{
    if (!GALLERY.length) return;
    curIdx = (idx + GALLERY.length) % GALLERY.length;
    document.getElementById('sample-modal-title').textContent = GALLERY[curIdx].title + ' (' + (curIdx + 1) + '/' + GALLERY.length + ')';
    document.getElementById('sample-modal-img').src = GALLERY[curIdx].src;
    document.getElementById('sample-modal').classList.add('open');
  }};
  window.closeSampleLight = function() {{ document.getElementById('sample-modal').classList.remove('open'); }};
  window.stepSampleLight = function(delta) {{ window.openSampleLight(curIdx + delta); }};

  document.addEventListener('keydown', e => {{
    const m = document.getElementById('sample-modal');
    if (!m.classList.contains('open')) return;
    if (e.key === 'Escape') window.closeSampleLight();
    else if (e.key === 'ArrowLeft') window.stepSampleLight(-1);
    else if (e.key === 'ArrowRight') window.stepSampleLight(1);
  }});
}})();
</script>
"""
        self.send_html(self.page("Runs", body, session, active_nav="runs", embed=embed))

    def _text_editor_modal_html(self, csrf: str) -> str:
        return f"""
<div class="modal-backdrop" id="txt-modal" onclick="if(event.target===this)closeTextModal()">
  <div class="modal-box" style="width:94vw;max-width:1680px;height:90vh;max-height:90vh">
    <div class="modal-hdr">
      <h3 id="txt-modal-title" class="mono" style="font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">File</h3>
      <div class="act-row">
        <span id="txt-modal-status" class="muted" style="font-size:11.5px"></span>
        <button type="button" class="sm primary" id="txt-save-btn" onclick="saveTextModal()">Save</button>
        <button type="button" class="sm" onclick="closeTextModal()">✕ Close</button>
      </div>
    </div>
    <div class="modal-body" style="flex:1;display:flex;flex-direction:column;min-height:0;overflow:hidden;padding:12px 14px">
      <textarea id="txt-modal-area" class="mono" spellcheck="false" style="flex:1;width:100%;height:100%;min-height:0;resize:none;font-size:13px;line-height:1.5;padding:10px 12px"></textarea>
    </div>
  </div>
</div>
<script>
(function(){{
  const T_CSRF = {json.dumps(csrf)};
  let curTextPath = '';
  window.openTextModal = async function(relPath) {{
    curTextPath = relPath;
    document.getElementById('txt-modal-title').textContent = relPath;
    document.getElementById('txt-modal-status').textContent = 'Loading…';
    const area = document.getElementById('txt-modal-area');
    const saveBtn = document.getElementById('txt-save-btn');
    area.value = '';
    document.getElementById('txt-modal').classList.add('open');
    const r = await fetch((window.HUB_BASE || '') + '/api/file-text?path=' + encodeURIComponent(relPath), {{ credentials: 'same-origin' }});
    const d = await r.json();
    if (!r.ok || d.error) {{
      document.getElementById('txt-modal-status').textContent = d.error || 'Failed to read';
      saveBtn.style.display = 'none';
      return;
    }}
    area.value = d.content || '';
    area.readOnly = !d.editable;
    saveBtn.style.display = d.editable ? 'inline-flex' : 'none';
    document.getElementById('txt-modal-status').textContent = d.truncated ? 'Showing last 256 KB (read-only)' : (d.editable ? 'Editable' : 'Read-only');
  }};
  window.closeTextModal = function() {{ document.getElementById('txt-modal').classList.remove('open'); }};
  window.saveTextModal = async function() {{
    if (!curTextPath) return;
    const btn = document.getElementById('txt-save-btn');
    const st = document.getElementById('txt-modal-status');
    btn.disabled = true;
    try {{
      const body = new URLSearchParams({{ csrf: T_CSRF, path: curTextPath, content: document.getElementById('txt-modal-area').value }});
      const r = await fetch((window.HUB_BASE || '') + '/files/save', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const d = await r.json();
      st.textContent = (r.ok && !d.error) ? 'Saved ✓' : (d.error || 'Save failed');
    }} finally {{ btn.disabled = false; }}
  }};
  document.addEventListener('keydown', e => {{
    const tm = document.getElementById('txt-modal');
    if (!tm || !tm.classList.contains('open')) return;
    if (e.key === 'Escape') window.closeTextModal();
    else if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === 's') {{
      const sb = document.getElementById('txt-save-btn');
      if (sb && sb.style.display !== 'none') {{ e.preventDefault(); window.saveTextModal(); }}
    }}
  }});
}})();
</script>
"""

    def api_file_text(self, rel: str):
        target = resolve_rel(rel)
        if target is None or not target.is_file():
            return self.send_json({"error": "File not found"}, 404)
        size = target.stat().st_size
        ext = target.suffix.lower()
        max_read = 256 * 1024
        truncated = size > max_read
        with open(target, "rb") as fh:
            if truncated:
                fh.seek(size - max_read)
            raw = fh.read(max_read)
        text = ANSI_RE.sub("", raw.replace(b"\r", b"\n").decode("utf-8", errors="replace"))
        editable = (ext in EDITABLE_TEXT_EXTS and ext != ".log" and not truncated and size <= 512 * 1024)
        self.send_json({"path": rel_of(target), "content": text, "editable": editable, "truncated": truncated})

    def file_save(self, form: dict[str, str]):
        rel = form.get("path", "").strip()
        target = resolve_rel(rel)
        if target is None or target == ROOT or not target.is_file():
            return self.send_json({"error": "Target file not found"}, 404)
        if target.suffix.lower() not in EDITABLE_TEXT_EXTS or target.suffix.lower() == ".log":
            return self.send_json({"error": "Editing this file type is not permitted"}, 400)
        content = form.get("content", "").replace("\r\n", "\n")
        tmp = target.with_name(f".{target.name}.tmp-{secrets.token_hex(3)}")
        try:
            tmp.write_text(content, encoding="utf-8")
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
        self.send_json({"ok": True})

    def file_delete(self, form: dict[str, str]):
        rel = form.get("path", "").strip().strip("/")
        target = resolve_rel(rel)
        if target is None or target == ROOT or not target.exists():
            return self.send_json({"error": "Path not found"}, 404)
        protected = {
            ROOT / "ai-toolkit",
            ROOT / "ai-toolkit" / "output",
            ROOT / "ai-toolkit" / "datasets",
            ROOT / "ai-toolkit" / "models",
            ROOT / "ai-toolkit" / "config",
            ROOT / "ai-toolkit" / "data",
            ROOT / "ai-toolkit" / "aitk_db.db",
            ROOT / ".config",
            ROOT / ".local",
        }
        if target in protected:
            return self.send_json({"error": "Protected workspace root cannot be deleted"}, 400)
        try:
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
        except OSError as exc:
            return self.send_json({"error": str(exc)}, 500)
        self.send_json({"ok": True})

    # ---------------------------------------------------------------- files

    def browse(self, rel: str, session: str, embed: bool = False, page_num: int = 1, sort_by: str = "name"):
        target = resolve_rel(rel)
        if target is None or not target.exists():
            return self.send_error(404)
        if target.is_file():
            return self.redirect("/dl/" + url_path(rel_of(target)) + "?inline=1")

        csrf = csrf_for(session)
        rel_dir = rel_of(target)
        crumbs = ['<a href="/browse/">workspace</a>']
        acc = ""
        parts = rel_dir.split("/") if rel_dir else []
        for idx, part in enumerate(parts):
            acc = f"{acc}/{part}" if acc else part
            crumbs.append('<span class="sep">/</span>')
            if idx == len(parts) - 1:
                crumbs.append(f'<span class="cur"><strong>{esc(part)}</strong></span>')
            else:
                crumbs.append(f'<a href="/browse/{url_path(acc)}/">{esc(part)}</a>')

        quick_dirs = [
            ("Output", "ai-toolkit/output"),
            ("Datasets", "ai-toolkit/datasets"),
            ("Models", "ai-toolkit/models"),
            ("Configs", "ai-toolkit/config"),
            ("Exports", "exports"),
        ]
        jumps = []
        for label, qpath in quick_dirs:
            qtarget = resolve_rel(qpath)
            if qtarget is not None and qtarget.is_dir():
                active = " active" if (rel_dir == qpath or rel_dir.startswith(qpath + "/")) else ""
                jumps.append(f'<a class="pill{active}" href="/browse/{url_path(qpath)}/">{esc(label)}</a>')

        rem_details = remotes.remote_details()
        primary_remote = rem_details[0]["name"] if rem_details else ""

        rows = []
        if rel_dir:
            parent = rel_of(target.parent)
            parent_href = f"/browse/{url_path(parent)}/" if parent else "/browse/"
            rows.append(
                f'<tr><td class="name-cell"><span class="ico">↩</span><a href="{parent_href}">..</a></td>'
                '<td class="num">—</td><td class="date"></td><td class="act"></td></tr>'
            )
        # Use os.scandir d_type (no per-entry stat() during sort) and paginate at 250 items
        # so folders with thousands of dataset images/captions load in <50ms over RunPod FUSE volumes.
        raw_entries: list[tuple[bool, str, os.DirEntry]] = []
        try:
            with os.scandir(target) as it:
                for de in it:
                    if de.name in (".uploads", ".exports"):
                        continue
                    try:
                        is_d = de.is_dir(follow_symlinks=True)
                    except OSError:
                        continue
                    raw_entries.append((is_d, de.name.lower(), de))
        except PermissionError:
            pass

        total_entries = len(raw_entries)
        if sort_by in ("newest", "size") and total_entries <= 500:
            enriched: list[tuple[bool, float, int, str, os.DirEntry]] = []
            for is_d, low, de in raw_entries:
                try:
                    st = de.stat()
                    mt, sz = st.st_mtime, st.st_size
                except OSError:
                    mt, sz = 0.0, 0
                enriched.append((is_d, mt, sz, low, de))
            if sort_by == "newest":
                enriched.sort(key=lambda x: (not x[0], -x[1], x[3]))
            else:
                enriched.sort(key=lambda x: (not x[0], -x[2], x[3]))
            raw_entries = [(x[0], x[3], x[4]) for x in enriched]
        else:
            sort_by = "name"
            raw_entries.sort(key=lambda item: (not item[0], item[1]))

        per_page = 250
        total_pages = max(1, (total_entries + per_page - 1) // per_page)
        page_num = min(max(1, page_num), total_pages)
        page_slice = raw_entries[(page_num - 1) * per_page : page_num * per_page]

        protected_rels = {
            "ai-toolkit", "ai-toolkit/output", "ai-toolkit/datasets", "ai-toolkit/models",
            "ai-toolkit/config", "ai-toolkit/data", "ai-toolkit/aitk_db.db", ".config", ".local",
        }
        img_gallery: list[dict] = []

        for is_d, _, entry in page_slice:
            try:
                stat = entry.stat()
            except OSError:
                continue
            entry_rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
            href = url_path(entry_rel)
            mtime = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M")
            icon = file_icon(is_d, entry.name)
            can_del = entry_rel not in protected_rels
            del_btn = (
                f'<button type="button" class="sm danger" title="Delete" onclick="deleteEntry(this, {esc(json.dumps(entry_rel))})">✕</button>'
                if can_del
                else ""
            )
            if is_d:
                aitk_btn = ""
                if rel_dir == "ai-toolkit/datasets":
                    ds_url = f"/datasets/{quote(entry.name)}"
                    aitk_btn = (
                        f'<a class="btn sm primary" href="/~{ds_url}" target="_top" '
                        f'onclick="return openInAitk({esc(json.dumps(ds_url))}, event)">AI Toolkit ↗</a>'
                    )
                elif rel_dir == "ai-toolkit/output":
                    aitk_btn = '<a class="btn sm primary" href="/runs">Run view</a>'
                qsync_btn = ""
                if primary_remote:
                    is_run = rel_dir == "ai-toolkit/output" or entry_rel.startswith("ai-toolkit/output/")
                    payload = {"csrf": csrf, "direction": "push", "local": entry_rel, "remote": primary_remote}
                    if is_run:
                        payload["skip_run_bloat"] = "1"
                    qsync_btn = (
                        f'<button type="button" class="sm" onclick=\'quickSync(this, '
                        f'{esc(json.dumps(payload))})\'>'
                        f'Push &rarr; {esc(primary_remote)}</button>'
                    )
                rows.append(
                    f'<tr data-name="{esc(entry.name.lower())}"><td class="name-cell"><span class="ico">{icon}</span><a href="/browse/{href}/"><strong>{esc(entry.name)}/</strong></a></td>'
                    f'<td class="num">folder</td><td class="date">{mtime}</td>'
                    f'<td class="act"><div class="act-row">{aitk_btn}{qsync_btn}'
                    f'<a class="btn sm" href="/zip/{href}">zip</a>'
                    f'<a class="btn sm" href="/sync?path={quote(entry_rel)}">sync…</a>{del_btn}</div></td></tr>'
                )
            else:
                extra_btn = ""
                low_name = entry.name.lower()
                ext = Path(entry.name).suffix.lower()
                name_link = f'<a href="/dl/{href}?inline=1">{esc(entry.name)}</a>'
                if low_name.endswith(".zip"):
                    extra_btn = f'<a class="btn sm primary" href="/datasets/plan?path={quote(entry_rel)}">import dataset</a>'
                elif low_name.endswith((".jpg", ".jpeg", ".png", ".webp")):
                    g_idx = len(img_gallery)
                    img_src = with_base("/dl/" + href + "?inline=1")
                    cap_txt = ""
                    txt_sib = entry.path.rsplit(".", 1)[0] + ".txt"
                    if os.path.isfile(txt_sib):
                        try:
                            with open(txt_sib, "r", encoding="utf-8", errors="replace") as cfh:
                                cap_txt = cfh.read(600).strip()
                        except OSError:
                            pass
                    img_gallery.append({"src": img_src, "title": entry.name, "caption": cap_txt, "rel": entry_rel})
                    name_link = f'<a href="/dl/{href}?inline=1" onclick="openImgIdx({g_idx});return false">{esc(entry.name)}</a>'
                    extra_btn = f'<button type="button" class="sm" onclick="openImgIdx({g_idx})">preview</button>'
                elif ext in EDITABLE_TEXT_EXTS:
                    lbl = "view" if ext == ".log" else "edit"
                    name_link = f'<a href="/dl/{href}?inline=1" onclick="openTextModal({esc(json.dumps(entry_rel))});return false">{esc(entry.name)}</a>'
                    extra_btn = f'<button type="button" class="sm" onclick="openTextModal({esc(json.dumps(entry_rel))})">{lbl}</button>'
                elif low_name.endswith((".safetensors", ".ckpt")) and primary_remote:
                    extra_btn = (
                        f'<button type="button" class="sm" onclick=\'quickSync(this, '
                        f'{esc(json.dumps({"csrf": csrf, "direction": "push", "local": entry_rel, "remote": primary_remote}))})\'>'
                        f'⬆ {esc(primary_remote)}</button>'
                    )
                rows.append(
                    f'<tr data-name="{esc(entry.name.lower())}"><td class="name-cell"><span class="ico">{icon}</span>{name_link}</td>'
                    f'<td class="num">{human_size(stat.st_size)}</td><td class="date">{mtime}</td>'
                    f'<td class="act"><div class="act-row">{extra_btn}<a class="btn sm" href="/dl/{href}">dl</a>{del_btn}</div></td></tr>'
                )

        if not rows:
            rows.append('<tr><td colspan="4" class="muted" style="padding:16px;text-align:center">Folder is empty.</td></tr>')

        base_browse = f"/browse/{url_path(rel_dir)}/" if rel_dir else "/browse/"
        sort_q = f"&sort={quote(sort_by)}" if sort_by != "name" else ""
        pager_html = ""
        if total_pages > 1:
            prev_link = f'<a class="btn sm" href="{base_browse}?page={page_num - 1}{sort_q}">&larr; Prev</a>' if page_num > 1 else ""
            next_link = f'<a class="btn sm" href="{base_browse}?page={page_num + 1}{sort_q}">Next &rarr;</a>' if page_num < total_pages else ""
            start_i = (page_num - 1) * per_page + 1
            end_i = min(total_entries, page_num * per_page)
            pager_html = (
                f'<div class="toolbar" style="margin-top:10px;margin-bottom:0">'
                f'<span class="muted" style="font-size:12px">Showing {start_i}–{end_i} of {total_entries} items (page {page_num}/{total_pages})</span>'
                f'<div class="spacer"></div>{prev_link}{next_link}</div>'
            )

        sort_pills = ""
        if total_entries <= 500:
            sort_pills = (
                '<div class="pills">'
                f'<a class="pill{" active" if sort_by == "name" else ""}" href="{base_browse}?sort=name">Name</a>'
                f'<a class="pill{" active" if sort_by == "newest" else ""}" href="{base_browse}?sort=newest">Newest</a>'
                f'<a class="pill{" active" if sort_by == "size" else ""}" href="{base_browse}?sort=size">Size</a>'
                '</div>'
            )

        folder_qsync = ""
        if primary_remote and rel_dir:
            is_run_dir = rel_dir == "ai-toolkit/output" or rel_dir.startswith("ai-toolkit/output/")
            q_payload = {"csrf": csrf, "direction": "push", "local": rel_dir, "remote": primary_remote}
            if is_run_dir:
                q_payload["skip_run_bloat"] = "1"
            folder_qsync = (
                f'<button type="button" class="sm primary" onclick=\'quickSync(this, {esc(json.dumps(q_payload))})\'>'
                f'Quick Push &rarr; {esc(primary_remote)}</button>'
            )
        body = f"""
<div class="toolbar">
  <div class="crumbs">{"".join(crumbs)}</div>
  <div class="pills" style="margin-left:6px">{"".join(jumps)}</div>
  <div class="spacer"></div>
  <input id="file-filter" placeholder="Filter page…" style="width:155px;padding:4px 8px;font-size:12px">
  {sort_pills}
  <label class="btn sm" style="margin:0;cursor:pointer">
    ⬆ Upload
    <input type="file" id="fb-upload-in" multiple style="display:none" onchange="window.uploadBrowseFiles(this.files)">
  </label>
  {folder_qsync}
  <a class="btn sm" href="/zip/{url_path(rel_dir)}">Zip folder</a>
  <a class="btn sm" href="/sync?path={quote(rel_dir)}">Custom sync</a>
</div>
<div id="fb-up-bar" class="banner" style="display:none">
  <span id="fb-up-txt" class="mono" style="font-size:12px">Uploading…</span>
  <div style="display:flex;align-items:center;gap:8px;min-width:220px">
    <div class="pbar" style="flex:1"><i id="fb-up-fill"></i></div>
    <button type="button" class="sm danger" id="fb-up-cancel">Cancel</button>
  </div>
</div>
<div class="table-wrap">
  <table class="dense" id="files-tbl">
    <thead><tr><th>Name</th><th style="text-align:right">Size</th><th>Modified</th><th class="act">Actions</th></tr></thead>
    <tbody>{"".join(rows)}</tbody>
  </table>
</div>
{pager_html}
<div class="modal-backdrop" id="img-modal" onclick="if(event.target===this)closeImgModal()">
  <div class="modal-box" style="width:94vw;max-width:1680px;height:92vh;max-height:92vh">
    <div class="modal-hdr">
      <h3 id="img-modal-title">Preview</h3>
      <div class="act-row">
        <button type="button" class="sm" onclick="stepImgModal(-1)">&larr; Prev</button>
        <button type="button" class="sm" onclick="stepImgModal(1)">Next &rarr;</button>
        <button type="button" class="sm" onclick="closeImgModal()">✕</button>
      </div>
    </div>
    <div class="modal-body" style="flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;min-height:0;overflow:auto">
      <img id="img-modal-el" style="max-width:100%;max-height:calc(92vh - 125px);object-fit:contain;border-radius:6px" alt="">
      <div id="img-modal-cap" class="mono muted" style="margin-top:8px;width:100%;max-width:1100px;font-size:12px;white-space:pre-wrap;text-align:left"></div>
    </div>
  </div>
</div>
{self._text_editor_modal_html(csrf)}
<script>
(function(){{
  const CSRF = {json.dumps(csrf)};
  const IMGS = {json.dumps(img_gallery)};
  let curImg = 0;

  const filt = document.getElementById('file-filter');
  if (filt) {{
    filt.addEventListener('input', () => {{
      const q = filt.value.trim().toLowerCase();
      document.querySelectorAll('#files-tbl tbody tr[data-name]').forEach(tr => {{
        tr.style.display = (!q || tr.dataset.name.includes(q)) ? '' : 'none';
      }});
    }});
  }}

  window.openImgIdx = function(idx) {{
    if (!IMGS.length) return;
    curImg = (idx + IMGS.length) % IMGS.length;
    const item = IMGS[curImg];
    document.getElementById('img-modal-title').textContent = item.title + ' (' + (curImg + 1) + '/' + IMGS.length + ')';
    document.getElementById('img-modal-el').src = item.src;
    document.getElementById('img-modal-cap').textContent = item.caption || '';
    document.getElementById('img-modal').classList.add('open');
  }};
  window.closeImgModal = function() {{ document.getElementById('img-modal').classList.remove('open'); }};
  window.stepImgModal = function(d) {{ window.openImgIdx(curImg + d); }};

  document.addEventListener('keydown', e => {{
    const m = document.getElementById('img-modal');
    if (!m.classList.contains('open')) return;
    if (e.key === 'Escape') window.closeImgModal();
    else if (e.key === 'ArrowLeft') window.stepImgModal(-1);
    else if (e.key === 'ArrowRight') window.stepImgModal(1);
  }});

  window.deleteEntry = async function(btn, relPath) {{
    if (!confirm('Delete "' + relPath + '" permanently from /workspace?')) return;
    btn.disabled = true;
    try {{
      const body = new URLSearchParams({{ csrf: CSRF, path: relPath }});
      const r = await fetch((window.HUB_BASE || '') + '/files/delete', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const d = await r.json();
      if (!r.ok || d.error) {{ alert(d.error || 'Delete failed'); btn.disabled = false; return; }}
      const tr = btn.closest('tr');
      if (tr) tr.remove();
    }} catch (err) {{
      alert('Delete failed: ' + err);
      btn.disabled = false;
    }}
  }};

  const CUR_DIR = {json.dumps(rel_dir)};
  function fmtB(b) {{
    const u = ['B','KB','MB','GB']; let i = 0;
    while (b >= 1024 && i < u.length - 1) {{ b /= 1024; i++; }}
    return b.toFixed(i ? 1 : 0) + ' ' + u[i];
  }}
  window.uploadBrowseFiles = async function(fileList) {{
    if (!fileList || !fileList.length) return;
    const files = Array.from(fileList);
    const barWrap = document.getElementById('fb-up-bar');
    const txtEl = document.getElementById('fb-up-txt');
    const fillEl = document.getElementById('fb-up-fill');
    const cancelBtn = document.getElementById('fb-up-cancel');
    const CHUNK_SIZE = 40 * 1024 * 1024;
    let aborted = false;
    let curXhr = null;
    let curId = '';

    barWrap.style.display = 'flex';
    cancelBtn.onclick = function() {{
      aborted = true;
      if (curXhr) curXhr.abort();
      if (curId) {{
        fetch((window.HUB_BASE || '') + '/files/upload-chunk?id=' + curId + '&abort=1', {{
          method: 'POST', headers: {{ 'X-CSRF-Token': CSRF }}, credentials: 'same-origin'
        }}).catch(() => {{}});
      }}
      barWrap.style.display = 'none';
    }};

    try {{
      for (let fi = 0; fi < files.length; fi++) {{
        if (aborted) return;
        const file = files[fi];
        const totalChunks = Math.max(1, Math.ceil(file.size / CHUNK_SIZE));
        curId = Array.from(crypto.getRandomValues(new Uint8Array(6))).map(b => b.toString(16).padStart(2, '0')).join('');
        const t0 = Date.now();
        for (let ci = 0; ci < totalChunks; ci++) {{
          if (aborted) return;
          const start = ci * CHUNK_SIZE;
          const end = Math.min(file.size, start + CHUNK_SIZE);
          const blob = file.slice(start, end);
          const qs = new URLSearchParams({{
            id: curId, index: String(ci), total: String(totalChunks), dir: CUR_DIR, filename: file.name
          }});
          await new Promise((resolve, reject) => {{
            const xhr = new XMLHttpRequest();
            curXhr = xhr;
            xhr.upload.onprogress = function(e) {{
              const loaded = start + (e.lengthComputable ? e.loaded : 0);
              const pct = file.size > 0 ? Math.min(100, Math.round((loaded / file.size) * 100)) : 100;
              const spd = loaded / Math.max(0.2, (Date.now() - t0) / 1000);
              fillEl.style.width = pct + '%';
              txtEl.textContent = '(' + (fi + 1) + '/' + files.length + ') ' + file.name + ' · ' + pct + '% · ' + fmtB(loaded) + '/' + fmtB(file.size) + ' · ' + fmtB(spd) + '/s';
            }};
            xhr.onload = function() {{
              if (xhr.status >= 200 && xhr.status < 300) {{
                try {{
                  const d = JSON.parse(xhr.responseText);
                  if (d.error) return reject(new Error(d.error));
                  return resolve(d);
                }} catch (e) {{ return reject(new Error('Invalid response')); }}
              }}
              reject(new Error('HTTP ' + xhr.status));
            }};
            xhr.onerror = () => reject(new Error('Network error'));
            xhr.onabort = () => reject(new Error('Cancelled'));
            xhr.open('POST', (window.HUB_BASE || '') + '/files/upload-chunk?' + qs.toString(), true);
            xhr.setRequestHeader('Accept', 'application/json');
            xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
            xhr.setRequestHeader('X-CSRF-Token', CSRF);
            xhr.setRequestHeader('Content-Type', 'application/octet-stream');
            xhr.send(blob);
          }});
        }}
      }}
      location.reload();
    }} catch (err) {{
      if (!aborted) alert('Upload failed: ' + (err.message || err));
      barWrap.style.display = 'none';
    }} finally {{
      document.getElementById('fb-upload-in').value = '';
    }}
  }};
}})();
</script>
"""
        self.send_html(self.page(rel_dir or "Files", body, session, active_nav="files", embed=embed))

    def download(self, rel: str, inline: bool):
        target = resolve_rel(rel)
        if target is None or not target.is_file():
            return self.send_error(404)
        size = target.stat().st_size
        start, end, status = 0, size - 1, 200

        match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", "").strip())
        if match and size > 0 and (match.group(1) or match.group(2)):
            if match.group(1):
                start = int(match.group(1))
                if match.group(2):
                    end = min(int(match.group(2)), size - 1)
            else:
                start = max(0, size - int(match.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            status = 206

        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if inline and ctype.startswith("text/"):
            ctype = "text/plain; charset=utf-8"
        elif inline and (ctype == "image/svg+xml" or not ctype.startswith(("image/", "video/", "audio/"))):
            inline = False
        if not inline:
            ctype = "application/octet-stream"

        self.send_response(status)
        self.send_header("Content-Type", ctype)
        disposition = "inline" if inline else "attachment"
        self.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{quote(target.name)}")
        self.send_header("Content-Security-Policy", "sandbox")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1 if size else 0))
        if status == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.security_headers()
        self.end_headers()

        remaining = end - start + 1 if size else 0
        with target.open("rb") as handle:
            handle.seek(start)
            while remaining > 0:
                chunk = handle.read(min(CHUNK, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)

    def zip_dir(self, rel: str):
        target = resolve_rel(rel)
        if target is None or not target.is_dir():
            return self.send_error(404)
        base = target.name or "workspace"

        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(base)}.zip")
        self.send_header("Connection", "close")
        self.security_headers()
        self.end_headers()
        self.close_connection = True

        skip_file_names = {"optimizer.pt", "pid.txt", ".ds_store", "thumbs.db"}
        with zipfile.ZipFile(StreamWriter(self.wfile), "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames[:] = sorted(d for d in dirnames if d not in CACHE_DIR_NAMES and d not in (".uploads", ".exports"))
                current = Path(dirpath)
                for name in sorted(filenames):
                    low = name.lower()
                    if (
                        low in skip_file_names
                        or (low.startswith("optimizer_") and low.endswith(".pt"))
                        or low.startswith(".aitk_size.")
                        or low.endswith((".db-wal", ".db-shm", ".db-journal"))
                    ):
                        continue
                    file_path = current / name
                    real = resolve_rel(rel_of(file_path))
                    if real is None or not real.is_file():
                        continue
                    arcname = f"{base}/{file_path.relative_to(target).as_posix()}"
                    try:
                        archive.write(real, arcname)
                    except OSError as exc:
                        sys.stdout.write(f"[hub] zip skipped {file_path}: {exc}\n")

    # ---------------------------------------------------------------- sync & status

    def sync_page(self, session: str, local_path: str, message: str, embed: bool = False, open_remotes: bool = False, open_env: bool = False, focus_job: str = ""):
        csrf = csrf_for(session)
        rem_details = remotes.remote_details()
        primary = rem_details[0]["name"] if rem_details else ""
        prefill_local = local_path.strip() or "ai-toolkit/output"
        prefill_remote_path = remotes.remote_subpath(primary, prefill_local) if primary else prefill_local

        rem_select_opts = "".join(
            f'<option value="{esc(r["name"])}">{esc(r["name"])} ({esc(r["type"])} · {esc(r["default_dir"] or "/")})</option>'
            for r in rem_details
        ) or '<option value="">— configure a remote first —</option>'

        with JOBS_LOCK:
            all_jobs = [serialize_job(j) for j in sorted(JOBS.values(), key=lambda j: j["started"], reverse=True)[:25]]

        msg = f'<div class="banner">{message}</div>' if message else ""
        rem_json = json.dumps(rem_details)
        jobs_json = json.dumps(all_jobs)

        body = f"""{msg}
<div class="toolbar">
  <strong style="color:#fff">Quick Sync</strong>
  <select id="qs-remote" style="min-width:190px">{rem_select_opts}</select>
  <button type="button" class="sm primary" onclick="runPresetSync('push','ai-toolkit/output',this,{{skip_run_bloat:'1',include_configs:'1'}})" {"disabled" if not rem_details else ""}>⬆ Backup Runs</button>
  <button type="button" class="sm primary" onclick="runBundleZipSync(this)" {"disabled" if not rem_details else ""}>📦 Zip &amp; Push Datasets</button>
  <button type="button" class="sm" onclick="runPullDatasetZips(this)" {"disabled" if not rem_details else ""}>⬇ Pull Dataset Zips</button>
  <button type="button" class="sm" onclick="runPresetSync('push','ai-toolkit/datasets',this)" {"disabled" if not rem_details else ""}>⬆ Push Dataset Folders</button>
  <div class="spacer"></div>
  <button type="button" class="sm pill" onclick="window.openEnvModal()">⚙ Env Config</button>
  <button type="button" class="sm accent pill" onclick="openRemotesModal()">☁ Remotes (<span id="rem-count">{len(rem_details)}</span>)</button>
</div>

<div class="card">
  <div class="card-head">
    <h3 class="card-title">Custom Rclone Transfer</h3>
    <div class="pills">
      <span class="muted" style="font-size:11.5px">Presets:</span>
      <button type="button" class="pill" onclick="setLocalPreset('ai-toolkit/output')">output</button>
      <button type="button" class="pill" onclick="setLocalPreset('ai-toolkit/datasets')">datasets</button>
      <button type="button" class="pill" onclick="setLocalPreset('ai-toolkit/models')">models</button>
      <button type="button" class="pill" onclick="setLocalPreset('ai-toolkit/config')">config</button>
      <button type="button" class="pill" onclick="setLocalPreset('exports')">exports</button>
    </div>
  </div>
  <form method="post" action="/sync/run" id="custom-sync-form">
    <input type="hidden" name="csrf" value="{csrf}">
    <div class="form-grid">
      <div class="field"><span class="lbl">Direction</span>
        <select name="direction">
          <option value="push">Workspace &rarr; Cloud Remote</option>
          <option value="pull">Cloud Remote &rarr; Workspace</option>
        </select>
      </div>
      <div class="field"><span class="lbl">Mode</span>
        <select name="mode">
          <option value="copy">copy (safe, never deletes)</option>
          <option value="sync">sync (mirror, deletes extras at dest)</option>
        </select>
      </div>
      <div class="field"><span class="lbl">Remote</span>
        <select name="remote" id="cs-remote" required>{rem_select_opts}</select>
      </div>
      <div class="field"><span class="lbl">Workspace path (<code>/workspace/...</code>)</span>
        <input name="local" id="cs-local" value="{esc(prefill_local)}" required>
      </div>
      <div class="field"><span class="lbl">Remote destination path</span>
        <input name="remote_path" id="cs-rpath" value="{esc(prefill_remote_path)}">
      </div>
      <div class="field"><span class="lbl">&nbsp;</span>
        <button class="primary" type="submit" id="cs-submit" {"disabled" if not rem_details else ""}>Start Transfer</button>
      </div>
    </div>
    <div style="display:flex;flex-wrap:wrap;align-items:center;gap:12px;margin-top:10px;padding-top:10px;border-top:1px solid var(--border)">
      <label class="inline" style="margin:0">
        <input type="checkbox" name="skip_caches" value="1" checked>
        Skip cache &amp; temp files
      </label>
      <label class="inline" style="margin:0">
        <input type="checkbox" name="skip_run_bloat" value="1" checked>
        Skip <code>optimizer.pt</code>
      </label>
      <div style="display:flex;align-items:center;gap:6px;flex:1 1 260px">
        <span class="muted" style="font-size:11.5px;white-space:nowrap">Exclude:</span>
        <input name="excludes" id="cs-excludes" style="flex:1;padding:4px 8px;font-size:12px" class="mono" placeholder="logs, *.pt">
      </div>
    </div>
  </form>
</div>

<div class="card">
  <div class="card-head">
    <h3 class="card-title">Active &amp; Recent Workspace Jobs</h3>
    <span class="muted" style="font-size:12px" id="jobs-poll-lbl">Live updating</span>
  </div>
  <div id="jobs-container"></div>
  <div id="job-log-drawer" style="display:none;margin-top:12px">
    <div style="display:flex;align-items:center;justify-content:space-between">
      <strong id="job-log-title" style="font-size:12.5px">Job log</strong>
      <button type="button" class="sm" onclick="closeJobDrawer()">✕ Hide log</button>
    </div>
    <pre class="logbox" id="job-log-pre"></pre>
  </div>
</div>

<div class="term-card">
  <div class="term-bar">
    <strong style="color:#fff;font-size:12.5px;margin-right:6px">Container Logs (<code>supervisorctl</code>)</strong>
    <div class="term-tabs" id="term-tabs">
      <button type="button" class="term-tab active" data-svc="aitk">aitk</button>
      <button type="button" class="term-tab" data-svc="hub">hub</button>
      <button type="button" class="term-tab" data-svc="aitk-init">aitk-init</button>
      <button type="button" class="term-tab" data-svc="nginx">nginx</button>
      <button type="button" class="term-tab" data-svc="sshd">sshd</button>
      <button type="button" class="term-tab" data-svc="all">all</button>
    </div>
    <span id="svc-state-badge" class="badge">…</span>
    <div class="spacer" style="flex:1"></div>
    <select id="term-bytes" style="padding:2px 6px;font-size:11.5px">
      <option value="16384">16 KB</option>
      <option value="32768" selected>32 KB</option>
      <option value="98304">96 KB</option>
    </select>
    <button type="button" class="sm" id="term-pause-btn" onclick="toggleTermPause()">Pause</button>
    <button type="button" class="sm" onclick="restartSelectedSvc()">Restart service</button>
  </div>
  <pre class="term-out" id="term-out">Loading container logs…</pre>
</div>

{render_remotes_modal(csrf)}
{render_env_modal(csrf)}

<script>
(function(){{
  const CSRF = {json.dumps(csrf)};
  let REMOTES = {rem_json};
  let rpathManual = false;
  let activeJobLog = {json.dumps(focus_job)};
  let currentSvc = 'aitk';
  let termPaused = false;
  let stickBottom = true;

  const csRemote = document.getElementById('cs-remote');
  const csLocal = document.getElementById('cs-local');
  const csRpath = document.getElementById('cs-rpath');
  const qsRemote = document.getElementById('qs-remote');

  function computeRemoteSubpath(remoteName, localRel) {{
    const rec = REMOTES.find(r => r.name === remoteName);
    const base = rec ? (rec.default_dir || '') : 'ai-toolkit';
    let rel = (localRel || '').trim().replace(/^\\/+|\\/+$/g, '');
    if (!rel) return base;
    if (base === 'ai-toolkit' || base.endsWith('/ai-toolkit')) {{
      if (rel === 'ai-toolkit') return base;
      if (rel.startsWith('ai-toolkit/')) rel = rel.slice('ai-toolkit/'.length);
    }}
    return base ? (base + '/' + rel) : rel;
  }}

  function syncDerivedPath() {{
    if (!rpathManual) {{
      csRpath.value = computeRemoteSubpath(csRemote.value, csLocal.value);
    }}
  }}
  csRpath.addEventListener('input', () => {{ rpathManual = true; }});
  csLocal.addEventListener('input', syncDerivedPath);
  csRemote.addEventListener('change', () => {{ rpathManual = false; syncDerivedPath(); }});

  window.setLocalPreset = function(p) {{
    csLocal.value = p;
    rpathManual = false;
    syncDerivedPath();
  }};

  window.runPresetSync = function(dir, localRel, btn, extra) {{
    const rem = qsRemote.value;
    if (!rem) {{ openRemotesModal(); return; }}
    window.quickSync(btn, Object.assign({{ csrf: CSRF, direction: dir, local: localRel, remote: rem }}, extra || {{}}));
  }};

  window.runBundleZipSync = function(btn) {{
    const rem = qsRemote.value;
    if (!rem) {{ openRemotesModal(); return; }}
    window.hubPost(btn, '/sync/datasets-bundle', {{ csrf: CSRF, remote: rem }});
  }};

  window.runPullDatasetZips = function(btn) {{
    const rem = qsRemote.value;
    if (!rem) {{ openRemotesModal(); return; }}
    window.hubPost(btn, '/datasets/pull-zips', {{ csrf: CSRF, remote: rem }});
  }};

  window.onRemotesUpdated = function(list) {{
    REMOTES = list || [];
    document.getElementById('rem-count').textContent = REMOTES.length;
    const opts = REMOTES.length
      ? REMOTES.map(r => '<option value="' + escH(r.name) + '">' + escH(r.name) + ' (' + escH(r.type) + ' · ' + escH(r.default_dir || '/') + ')</option>').join('')
      : '<option value="">— configure a remote first —</option>';
    qsRemote.innerHTML = opts;
    csRemote.innerHTML = opts;
    document.querySelectorAll('.toolbar button[onclick^="runPresetSync"], .toolbar button[onclick^="runBundleZipSync"], .toolbar button[onclick^="runPullDatasetZips"], #cs-submit').forEach(b => b.disabled = !REMOTES.length);
    rpathManual = false;
    syncDerivedPath();
  }};

  function escH(s) {{
    return String(s ?? '').replace(/[&<>"']/g, c => ({{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}}[c]));
  }}

  // Intercept Custom Transfer form to stay smooth on-page
  document.getElementById('custom-sync-form').addEventListener('submit', async (ev) => {{
    ev.preventDefault();
    const btn = document.getElementById('cs-submit');
    btn.disabled = true;
    try {{
      const body = new URLSearchParams(new FormData(ev.target));
      const r = await fetch((window.HUB_BASE || '') + '/sync/run', {{
        method: 'POST',
        headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
        body: body.toString(),
        credentials: 'same-origin'
      }});
      const data = await r.json();
      if (!r.ok || data.error) alert(data.error || 'Transfer failed to start');
      else {{
        window.notifyJobStarted(data.job);
        activeJobLog = data.job.id;
        await window.refreshJobsNow();
      }}
    }} finally {{ btn.disabled = !REMOTES.length; }}
  }});

  function renderJobs(jobs) {{
    const el = document.getElementById('jobs-container');
    if (!jobs || !jobs.length) {{
      el.innerHTML = '<p class="muted" style="margin:0">No sync, import, or export jobs in this session yet.</p>';
      return;
    }}
    let html = '<div class="table-wrap"><table class="dense"><thead><tr><th>Job</th><th>Type</th><th>Summary</th><th>Progress</th><th>Status</th><th>Started</th><th class="act">Actions</th></tr></thead><tbody>';
    jobs.forEach(j => {{
      const stCls = j.status === 'running' ? 'running' : (j.status === 'done' ? 'done' : 'failed');
      const pct = j.percent != null ? j.percent : (j.status === 'done' ? 100 : 0);
      const pbar = (j.status === 'running' || j.percent != null)
        ? '<div style="min-width:160px"><div class="pbar"><i style="width:' + pct + '%"></i></div><div class="muted" style="font-size:11px;margin-top:2px;max-width:240px;overflow:hidden;text-overflow:ellipsis">' + escH(j.progress_text || '') + '</div></div>'
        : '<span class="muted" style="font-size:11.5px">' + escH(j.progress_text || '') + '</span>';
      let acts = '<button type="button" class="sm" onclick="openJobDrawer(' + JSON.stringify(j.id) + ')">Logs</button>';
      if (j.result_dataset && j.status === 'done') {{
        const dsPath = '/datasets/' + encodeURIComponent(j.result_dataset);
        acts = '<a class="btn sm primary" href="/~' + dsPath + '" target="_top" onclick="return openInAitk(' + JSON.stringify(dsPath) + ', event)">Open in AI Toolkit ↗</a>' + acts;
      }}
      if (j.status === 'running') {{
        acts += '<button type="button" class="sm danger" onclick="stopJob(' + JSON.stringify(j.id) + ')">Stop</button>';
      }}
      html += '<tr>' +
        '<td class="mono">' + escH(j.id) + '</td>' +
        '<td><span class="badge">' + escH(j.kind) + '</span></td>' +
        '<td class="name-cell" title="' + escH(j.summary) + '">' + escH(j.summary) + '</td>' +
        '<td>' + pbar + '</td>' +
        '<td><span class="badge ' + stCls + '">' + escH(j.status) + '</span></td>' +
        '<td class="date">' + escH(j.started_str || '') + '</td>' +
        '<td class="act"><div class="act-row">' + acts + '</div></td></tr>';
    }});
    html += '</tbody></table></div>';
    el.innerHTML = html;
  }}

  window.openJobDrawer = async function(id) {{
    activeJobLog = id;
    document.getElementById('job-log-drawer').style.display = 'block';
    const r = await fetch((window.HUB_BASE || '') + '/api/job?id=' + encodeURIComponent(id), {{ credentials: 'same-origin' }});
    if (r.ok) {{
      const d = await r.json();
      document.getElementById('job-log-title').textContent = 'Job ' + d.job.id + ' — ' + d.job.summary + ' (' + d.job.status + ')';
      const pre = document.getElementById('job-log-pre');
      pre.textContent = d.job.tail || '(empty)';
      pre.scrollTop = pre.scrollHeight;
    }}
  }};

  window.closeJobDrawer = function() {{
    activeJobLog = '';
    document.getElementById('job-log-drawer').style.display = 'none';
  }};

  window.stopJob = async function(id) {{
    const body = new URLSearchParams({{ csrf: CSRF }});
    await fetch((window.HUB_BASE || '') + '/jobs/stop/' + encodeURIComponent(id), {{
      method: 'POST',
      headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
      body: body.toString(),
      credentials: 'same-origin'
    }});
    window.refreshJobsNow();
  }};

  window.refreshJobsNow = async function() {{
    try {{
      const r = await fetch((window.HUB_BASE || '') + '/api/status', {{ credentials: 'same-origin' }});
      if (!r.ok) return;
      const d = await r.json();
      renderJobs(d.jobs || []);
      if (activeJobLog) window.openJobDrawer(activeJobLog);
    }} catch (e) {{}}
  }};

  renderJobs({jobs_json});
  if (activeJobLog) window.openJobDrawer(activeJobLog);
  setInterval(window.refreshJobsNow, 3000);

  // Realtime supervisorctl terminal
  const termOut = document.getElementById('term-out');
  termOut.addEventListener('scroll', () => {{
    stickBottom = (termOut.scrollHeight - termOut.scrollTop - termOut.clientHeight) < 28;
  }});

  document.querySelectorAll('#term-tabs .term-tab').forEach(btn => {{
    btn.addEventListener('click', () => {{
      document.querySelectorAll('#term-tabs .term-tab').forEach(b => b.classList.toggle('active', b === btn));
      currentSvc = btn.dataset.svc;
      stickBottom = true;
      pollLogs();
    }});
  }});

  window.toggleTermPause = function() {{
    termPaused = !termPaused;
    document.getElementById('term-pause-btn').textContent = termPaused ? 'Resume' : 'Pause';
    if (!termPaused) pollLogs();
  }};

  window.restartSelectedSvc = async function() {{
    if (currentSvc === 'all') {{ alert('Select a specific service tab (e.g. aitk) to restart.'); return; }}
    if (!confirm('Restart service "' + currentSvc + '" via supervisorctl?')) return;
    const body = new URLSearchParams({{ csrf: CSRF, service: currentSvc }});
    const r = await fetch((window.HUB_BASE || '') + '/service/restart', {{
      method: 'POST',
      headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
      body: body.toString(),
      credentials: 'same-origin'
    }});
    const d = await r.json();
    if (!r.ok || d.error) alert(d.error || 'Restart failed');
    else setTimeout(pollLogs, 600);
  }};

  async function pollLogs() {{
    if (termPaused) return;
    const maxB = document.getElementById('term-bytes').value;
    try {{
      const r = await fetch((window.HUB_BASE || '') + '/api/logs?service=' + encodeURIComponent(currentSvc) + '&bytes=' + maxB, {{ credentials: 'same-origin' }});
      if (!r.ok) return;
      const d = await r.json();
      termOut.textContent = d.logs || '';
      if (stickBottom) termOut.scrollTop = termOut.scrollHeight;
      const badge = document.getElementById('svc-state-badge');
      const rec = (d.services || []).find(s => s.name === currentSvc);
      if (rec) {{
        badge.textContent = rec.state;
        badge.className = 'badge ' + rec.state;
      }} else {{
        badge.textContent = currentSvc === 'all' ? (d.services || []).length + ' services' : 'unknown';
        badge.className = 'badge';
      }}
    }} catch (e) {{}}
  }}

  pollLogs();
  setInterval(pollLogs, 2000);
  if ({json.dumps(open_remotes)}) window.openRemotesModal();
  if ({json.dumps(open_env)}) window.openEnvModal();
}})();
</script>
"""
        self.send_html(self.page("Sync & Status", body, session, active_nav="sync", embed=embed))

    def _launch_rclone_transfer(
        self,
        mode: str,
        direction: str,
        remote: str,
        remote_path: str,
        local_rel: str,
        skip_caches: bool = True,
        skip_run_bloat: bool = False,
        extra_excludes: str = "",
        include_configs: bool = False,
    ) -> tuple[dict | None, str | None]:
        if mode not in ("copy", "sync") or direction not in ("push", "pull"):
            return None, "Invalid mode or direction."
        if not REMOTE_NAME_RE.match(remote) or remote not in list_remotes():
            return None, f"Remote '{remote}' is not configured."
        local = resolve_rel(local_rel)
        if local is None:
            return None, "Workspace path is outside /workspace."
        if direction == "push" and not local.exists():
            return None, f"Workspace path '{local_rel}' does not exist yet."
        if direction == "pull":
            local.mkdir(parents=True, exist_ok=True)

        rbin = remotes.rclone_bin()
        remote_spec = f"{remote}:{remote_path}"
        src, dst = (str(local), remote_spec) if direction == "push" else (remote_spec, str(local))
        is_single_file = direction == "push" and local.is_file()
        if is_single_file:
            cmd = [rbin, "copyto", src, f"{remote}:{remote_path or local.name}"]
        else:
            cmd = [rbin, mode, src, dst]
        cmd += remotes.transfer_flags(remote)
        if not is_single_file:
            cmd += remotes.exclude_flags(
                skip_caches=skip_caches,
                skip_run_bloat=skip_run_bloat,
                extra_excludes=extra_excludes,
            )
        stats_flags = ["--stats", "2s", "--stats-one-line", "--stats-log-level", "NOTICE"]
        cmd += stats_flags

        if direction == "push" and include_configs and not is_single_file:
            def run_with_configs(ctx):
                ctx.run(cmd)
                # Also back up saved job configs (`ai-toolkit/config/`, skipping upstream `examples/`)
                # and sample control reference images (`ai-toolkit/data/images/`)
                cfg_dir = ROOT / "ai-toolkit" / "config"
                if cfg_dir.is_dir():
                    cfg_dst = f"{remote}:{remotes.remote_subpath(remote, 'ai-toolkit/config')}"
                    cfg_cmd = (
                        [rbin, "copy", str(cfg_dir), cfg_dst]
                        + remotes.transfer_flags(remote)
                        + remotes.exclude_flags(skip_caches=True, extra_excludes="examples")
                        + stats_flags
                    )
                    ctx.run(cfg_cmd)
                data_imgs = ROOT / "ai-toolkit" / "data" / "images"
                if data_imgs.is_dir():
                    data_dst = f"{remote}:{remotes.remote_subpath(remote, 'ai-toolkit/data/images')}"
                    data_cmd = (
                        [rbin, "copy", str(data_imgs), data_dst]
                        + remotes.transfer_flags(remote)
                        + remotes.exclude_flags(skip_caches=True)
                        + stats_flags
                    )
                    ctx.run(data_cmd)
                db_src = aitk_db_path()
                if db_src.is_file():
                    tmp_db = Path(f"/tmp/aitk_db_backup_{secrets.token_hex(4)}.db")
                    try:
                        with contextlib.closing(sqlite3.connect(f"file:{db_src.resolve()}?mode=ro", uri=True, timeout=5)) as sconn:
                            with contextlib.closing(sqlite3.connect(str(tmp_db))) as dconn:
                                sconn.backup(dconn)
                                # Redact HF_TOKEN from cloud-backed DB snapshot for safety
                                dconn.execute("DELETE FROM Settings WHERE key LIKE '%TOKEN%' OR key LIKE '%KEY%'")
                                dconn.commit()
                        db_dst = f"{remote}:{remotes.remote_subpath(remote, 'ai-toolkit/aitk_db_jobs.sqlite')}"
                        ctx.run([rbin, "copyto", str(tmp_db), db_dst] + stats_flags)
                    except sqlite3.Error as exc:
                        ctx.log(f"note: skipped sqlite job snapshot ({exc})")
                    finally:
                        tmp_db.unlink(missing_ok=True)

            job_id = start_job("sync", f"backup {local_rel} + configs -> {remote_spec}", run_with_configs)
            return serialize_job(JOBS[job_id]), None

        job_id = start_job("sync", f"{mode} {cmd[2]} -> {cmd[3]}", cmd)
        return serialize_job(JOBS[job_id]), None

    def start_transfer(self, form: dict[str, str], session: str):
        mode = form.get("mode", "copy")
        direction = form.get("direction", "push")
        remote = form.get("remote", "").strip().rstrip(":")
        local_rel = form.get("local", "").strip()
        remote_path = form.get("remote_path", "").strip().lstrip("/")
        skip_caches = form.get("skip_caches") == "1"
        skip_run_bloat = form.get("skip_run_bloat") == "1"
        extra_excludes = form.get("excludes", "").strip()
        if not remote_path and remote:
            remote_path = remotes.remote_subpath(remote, local_rel)
        job_dict, err = self._launch_rclone_transfer(
            mode,
            direction,
            remote,
            remote_path,
            local_rel,
            skip_caches=skip_caches,
            skip_run_bloat=skip_run_bloat,
            extra_excludes=extra_excludes,
        )
        if err:
            if self.wants_json():
                return self.send_json({"error": err}, 400)
            return self.sync_page(session, local_rel, f'<span class="err">{esc(err)}</span>')
        if self.wants_json():
            return self.send_json({"ok": True, "job": job_dict})
        self.redirect(f"/sync?job={job_dict['id']}")

    def quick_sync(self, form: dict[str, str], session: str):
        direction = form.get("direction", "push")
        local_rel = form.get("local", "ai-toolkit/output").strip()
        extra_excludes = form.get("excludes", "").strip()
        skip_caches = form.get("skip_caches", "1") != "0"
        is_output = local_rel == "ai-toolkit/output" or local_rel.startswith("ai-toolkit/output/")
        skip_run_bloat = form.get("skip_run_bloat", "1" if is_output else "0") == "1"
        include_configs = form.get("include_configs", "1" if local_rel == "ai-toolkit/output" else "0") == "1"
        rem_list = list_remotes()
        remote = form.get("remote", "").strip().rstrip(":") or (rem_list[0] if rem_list else "")
        if not remote:
            return self.send_json({"error": "No remotes configured yet — open Manage Remotes first."}, 400)
        remote_path = remotes.remote_subpath(remote, local_rel)
        if direction == "push":
            target = resolve_rel(local_rel)
            if target is not None and not target.exists():
                target.mkdir(parents=True, exist_ok=True)
        job_dict, err = self._launch_rclone_transfer(
            "copy",
            direction,
            remote,
            remote_path,
            local_rel,
            skip_caches=skip_caches,
            skip_run_bloat=skip_run_bloat,
            extra_excludes=extra_excludes,
            include_configs=include_configs,
        )
        if err:
            return self.send_json({"error": err}, 400)
        self.send_json({"ok": True, "job": job_dict})

    def _primary_datasets(self, root: Path) -> list[tuple[str, list[str], str | None]]:
        """Group sibling `<name>_control*` and `<name>_mask` folders under their primary dataset."""
        all_names = dataset_export.list_datasets(root)
        name_set = set(all_names)
        consumed: set[str] = set()
        for n in all_names:
            m = re.match(r"^(.+?)(?:_control(?:_\d+)?|_mask)$", n)
            if m and m.group(1) in name_set:
                consumed.add(n)
        groups: list[tuple[str, list[str], str | None]] = []
        for n in all_names:
            if n in consumed:
                continue
            ctrls, mask = dataset_export.companions(root, n)
            groups.append((n, ctrls, mask))
        return groups

    def dataset_zip_sync(self, form: dict[str, str], session: str):
        """Pack one dataset (+ any companion _control/_mask folders) into a portable zip and upload as a single stream."""
        name = form.get("name", "").strip()
        rem_list = list_remotes()
        remote = form.get("remote", "").strip().rstrip(":") or (rem_list[0] if rem_list else "")
        if not remote or not REMOTE_NAME_RE.match(remote) or remote not in rem_list:
            return self.send_json({"error": "Configure a cloud remote first."}, 400)
        root = datasets.datasets_root()
        avail = set(dataset_export.list_datasets(root))
        if name not in avail:
            return self.send_json({"error": f"Dataset '{name}' not found."}, 404)
        ctrls, mask = dataset_export.companions(root, name)
        tmp_dir = ROOT / ".exports"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        remote_dir = remotes.remote_subpath(remote, "ai-toolkit/datasets")
        target_spec = f"{remote}:{remote_dir + '/' if remote_dir else ''}{name}.zip"

        def work(ctx):
            ctx.log(f"scanning {name} (+ companions) on {root}…")
            plan = dataset_export.plan_export(root, name, ctrls, mask, compute_bytes=False)
            if plan.errors:
                raise RuntimeError("; ".join(plan.errors))
            tmp = tmp_dir / f"{secrets.token_hex(4)}-{name}.zip"
            try:
                comp_note = f" + {', '.join(ctrls + ([mask] if mask else []))}" if (ctrls or mask) else ""
                ctx.log(f"packing {name}{comp_note} ({len(plan.entries)} clean files, skipping caches) -> {tmp.name}")
                dataset_export.write_zip(plan, tmp, ctx.cancelled, ctx.log)
                ctx.run(
                    [remotes.rclone_bin(), "copyto", str(tmp), target_spec]
                    + remotes.transfer_flags(remote)
                    + ["--stats", "2s", "--stats-one-line", "--stats-log-level", "NOTICE"]
                )
            finally:
                tmp.unlink(missing_ok=True)
            ctx.log(f"uploaded {target_spec}")

        job_id = start_job("sync", f"zip & push {name}.zip -> {target_spec}", work)
        self.send_json({"ok": True, "job": serialize_job(JOBS[job_id])})

    def datasets_bundle_sync(self, form: dict[str, str], session: str):
        """Pack every primary dataset (+ companions) into clean portable `<name>.zip` archives and upload to remote."""
        rem_list = list_remotes()
        remote = form.get("remote", "").strip().rstrip(":") or (rem_list[0] if rem_list else "")
        if not remote or not REMOTE_NAME_RE.match(remote) or remote not in rem_list:
            return self.send_json({"error": "Configure a cloud remote first."}, 400)
        root = datasets.datasets_root()
        groups = self._primary_datasets(root)
        if not groups:
            return self.send_json({"error": f"No datasets found in {root}."}, 400)
        remote_dir = remotes.remote_subpath(remote, "ai-toolkit/datasets")
        tmp_dir = ROOT / ".exports"
        tmp_dir.mkdir(parents=True, exist_ok=True)

        def work(ctx):
            for idx, (name, ctrls, mask) in enumerate(groups, start=1):
                if ctx.cancelled():
                    raise datasets.ImportCancelled()
                plan = dataset_export.plan_export(root, name, ctrls, mask, compute_bytes=False)
                if plan.errors:
                    ctx.log(f"skipping {name}: {'; '.join(plan.errors)}")
                    continue
                target_spec = f"{remote}:{remote_dir + '/' if remote_dir else ''}{name}.zip"
                tmp = tmp_dir / f"{secrets.token_hex(4)}-{name}.zip"
                try:
                    ctx.log(f"[{idx}/{len(groups)}] packing {name}.zip ({len(plan.entries)} files)")
                    dataset_export.write_zip(plan, tmp, ctx.cancelled, ctx.log)
                    ctx.run(
                        [remotes.rclone_bin(), "copyto", str(tmp), target_spec]
                        + remotes.transfer_flags(remote)
                        + ["--stats", "2s", "--stats-one-line", "--stats-log-level", "NOTICE"]
                    )
                finally:
                    tmp.unlink(missing_ok=True)
            ctx.log(f"finished uploading {len(groups)} dataset archive(s) to {remote}:{remote_dir}")

        job_id = start_job("sync", f"zip & push {len(groups)} dataset(s) -> {remote}:{remote_dir}", work)
        self.send_json({"ok": True, "job": serialize_job(JOBS[job_id])})

    def datasets_pull_zips(self, form: dict[str, str], session: str):
        """Pull `*.zip` dataset archives from remote into `/workspace/.uploads` and auto-import any unambiguous datasets."""
        rem_list = list_remotes()
        remote = form.get("remote", "").strip().rstrip(":") or (rem_list[0] if rem_list else "")
        if not remote or not REMOTE_NAME_RE.match(remote) or remote not in rem_list:
            return self.send_json({"error": "Configure a cloud remote first."}, 400)
        remote_dir = form.get("remote_path", "").strip().strip("/") or remotes.remote_subpath(remote, "ai-toolkit/datasets")
        auto_extract = form.get("auto_import", "1") != "0"
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        root = datasets.datasets_root()

        def work(ctx):
            src = f"{remote}:{remote_dir}"
            ctx.run(
                [remotes.rclone_bin(), "copy", src, str(UPLOAD_DIR), "--include", "*.zip", "--max-depth", "1"]
                + remotes.transfer_flags(remote)
                + ["--stats", "2s", "--stats-one-line", "--stats-log-level", "NOTICE"]
            )
            pulled = sorted(p for p in UPLOAD_DIR.glob("*.zip") if not p.name.startswith(".part-"))
            if not pulled:
                ctx.log(f"no top-level *.zip archives found in {src} (use Pull Dataset Folders if stored unpacked)")
                return
            if not auto_extract:
                ctx.log(f"staged {len(pulled)} zip(s) in {UPLOAD_DIR}")
                return
            for zpath in pulled:
                if ctx.cancelled():
                    raise datasets.ImportCancelled()
                ds_name = re.sub(r"^[0-9a-f]{8}-", "", zpath.stem)
                plan = datasets.analyze(zpath, ds_name, mode="auto", merge=True, root=root)
                if plan.errors:
                    ctx.log(f"kept {zpath.name} in Staged Uploads for manual review: {'; '.join(plan.errors)}")
                    continue
                ctx.log(f"importing {zpath.name} -> {plan.name} ({plan.mode})")
                datasets.execute(plan, root, ctx.log, ctx.cancelled)
                zpath.unlink(missing_ok=True)
                ctx.job["result_dataset"] = plan.name
            ctx.log("done")

        job_id = start_job("dataset", f"pull & import dataset zips <- {remote}:{remote_dir}", work)
        self.send_json({"ok": True, "job": serialize_job(JOBS[job_id])})

    def service_restart(self, form: dict[str, str]):
        svc = form.get("service", "").strip()
        if svc not in ("aitk", "hub", "sshd"):
            return self.send_json({"error": f"Restarting '{svc}' from the UI is not permitted."}, 400)
        if svc == "hub":
            threading.Thread(
                target=lambda: (time.sleep(0.3), subprocess.run(["supervisorctl", "-c", SUPERVISOR_CONF, "restart", "hub"], check=False)),
                daemon=True,
            ).start()
            return self.send_json({"ok": True, "message": "Restarting hub…"})
        out = subprocess.run(["supervisorctl", "-c", SUPERVISOR_CONF, "restart", svc], capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return self.send_json({"error": (out.stderr or out.stdout).strip() or "supervisorctl restart failed"}, 500)
        self.send_json({"ok": True, "message": out.stdout.strip()})

    def jobs_table(self, jobs: list[dict], label: str, empty: str) -> str:
        rows = []
        for j in jobs:
            sj = serialize_job(j)
            st_cls = "running" if sj["status"] == "running" else ("done" if sj["status"] == "done" else "failed")
            open_btn = ""
            if sj["result_dataset"] and sj["status"] == "done":
                ds_url = f"/datasets/{quote(sj['result_dataset'])}"
                open_btn = (
                    f'<a class="btn sm primary" href="/~{ds_url}" target="_top" '
                    f'onclick="return openInAitk({esc(json.dumps(ds_url))}, event)">Open in AI Toolkit ↗</a>'
                )
            rows.append(
                f'<tr><td class="mono"><a href="/jobs/{sj["id"]}">{sj["id"]}</a></td>'
                f'<td class="name-cell">{esc(sj["summary"])}</td>'
                f'<td><span class="badge {st_cls}">{esc(sj["status"])}</span> <span class="muted" style="font-size:11.5px">{esc(sj["progress_text"])}</span></td>'
                f'<td class="date">{sj["started_str"]}</td>'
                f'<td class="act"><div class="act-row">{open_btn}<a class="btn sm" href="/jobs/{sj["id"]}">log</a></div></td></tr>'
            )
        if not rows:
            return f'<p class="muted" style="margin:0">{esc(empty)}</p>'
        return (
            f'<div class="table-wrap"><table class="dense"><thead><tr><th>Job</th><th>{esc(label)}</th>'
            f'<th>Status</th><th>Started</th><th class="act"></th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>'
        )

    def job_page(self, job_id: str, session: str, embed: bool = False):
        job = JOBS.get(job_id)
        if not job:
            return self.send_error(404)
        sj = serialize_job(job, include_tail=True)
        running = sj["status"] == "running"
        stop = (
            f'<form method="post" action="/jobs/stop/{job_id}" style="display:inline">'
            f'<input type="hidden" name="csrf" value="{csrf_for(session)}">'
            '<button class="danger sm">Stop Job</button></form>'
            if running
            else ""
        )
        aitk_cta = ""
        if sj["result_dataset"] and sj["status"] == "done":
            ds_url = f"/datasets/{quote(sj['result_dataset'])}"
            aitk_cta = (
                f'<div class="banner ok-b">'
                f'<span>Dataset <strong>{esc(sj["result_dataset"])}</strong> is ready in AI Toolkit.</span>'
                f'<div class="act-row">'
                f'<a class="btn sm primary" href="/~{ds_url}" target="_top" onclick="return openInAitk({esc(json.dumps(ds_url))}, event)">Open {esc(sj["result_dataset"])} in AI Toolkit ↗</a>'
                f'<a class="btn sm" href="/~/jobs/new" target="_top" onclick="return openInAitk(\'/jobs/new\', event)">New Training Job ↗</a>'
                f'</div></div>'
            )
        st_cls = "running" if running else ("done" if sj["status"] == "done" else "failed")
        back = '<a class="btn sm" href="/datasets">&larr; Datasets</a>' if job["kind"] == "dataset" else '<a class="btn sm" href="/sync">&larr; Sync &amp; Status</a>'
        pct = sj["percent"] if sj["percent"] is not None else (100 if sj["status"] == "done" else 0)
        body = (
            f'<div class="toolbar">{back}<strong style="color:#fff">{esc(sj["summary"])}</strong>'
            f'<span class="badge {st_cls}">{esc(sj["status"])}</span><div class="spacer"></div>{stop}</div>'
            f'{aitk_cta}'
            f'<div class="card">'
            f'<div class="pbar" style="margin-bottom:8px"><i style="width:{pct}%"></i></div>'
            f'<div class="muted" style="font-size:12px">{esc(sj["progress_text"])}</div>'
            f'<pre class="logbox">{esc(sj["tail"])}</pre></div>'
        )
        self.send_html(self.page(f"Job {job_id}", body, session, active_nav="datasets" if job["kind"] == "dataset" else "sync", refresh=3 if running else None, embed=embed))

    def stop_job(self, job_id: str):
        job = JOBS.get(job_id)
        if not job:
            return self.send_json({"error": "not found"}, 404) if self.wants_json() else self.send_error(404)
        job["cancel"].set()
        proc = job.get("proc")
        if proc and proc.poll() is None:
            proc.terminate()
        if self.wants_json():
            return self.send_json({"ok": True, "job": serialize_job(job)})
        self.redirect(f"/jobs/{job_id}")

    # ---------------------------------------------------------------- remotes API & actions

    def _remotes_reply(self, session: str, message: str = "", error: str = "", status: int = 200):
        if self.wants_json():
            payload = {
                "ok": not bool(error),
                "message": message,
                "error": error,
                "remotes": remotes.remote_details(),
                "oauth": OAUTH.state_dict(),
                "raw": remotes.read_raw(),
            }
            return self.send_json(payload, status if error else 200)
        banner = f'<span class="err">{esc(error)}</span>' if error else f'<span class="ok">{esc(message)}</span>'
        return self.sync_page(session, "", banner, open_remotes=True)

    def remotes_post(self, action: str, form: dict[str, str], session: str):
        name = form.get("name", "").strip()
        default_dir = form.get("default_dir", remotes.DEFAULT_SYNC_DIR)
        try:
            if action == "set-default-dir":
                remotes.set_default_dir(name, default_dir)
                return self._remotes_reply(session, message=f"Saved default sync dir for {name}: {remotes.default_dir_for(name) or '/'}")
            if action == "test":
                error = check_remote(name) if remotes.NAME_RE.match(name) else "invalid remote name"
                if error:
                    return self._remotes_reply(session, error=f"{name}: {error}", status=400)
                return self._remotes_reply(session, message=f"{name} is reachable.")
            if action == "delete":
                remotes.delete_remote(name)
                return self._remotes_reply(session, message=f"Deleted remote {name}.")
            if action == "oauth-start":
                OAUTH.start(
                    form.get("provider", ""),
                    name,
                    form.get("client_id", "").strip(),
                    form.get("client_secret", "").strip(),
                    default_dir=default_dir,
                )
                return self._remotes_reply(session, message=f"Sign-in ready for {name} — open the authorization link below.")
            if action == "oauth-finish":
                remote = OAUTH.name
                values = OAUTH.finish(form.get("callback", ""))
                error = check_remote(remote)
                if error:
                    return self._remotes_reply(session, error=f"Remote {remote} ({values['type']}) saved, but test failed: {error}", status=400)
                return self._remotes_reply(session, message=f"Remote {remote} ({values['type']}) connected and reachable.")
            if action == "oauth-cancel":
                OAUTH.cancel()
                return self._remotes_reply(session, message="Cancelled OAuth sign-in.")
            if action == "s3":
                provider = form.get("provider", "")
                if provider not in remotes.S3_PROVIDERS:
                    raise ValueError("unknown S3 provider")
                remotes.set_remote(name, {
                    "type": "s3",
                    "provider": provider,
                    "access_key_id": form.get("access_key_id", "").strip(),
                    "secret_access_key": form.get("secret_access_key", "").strip(),
                    "region": form.get("region", "").strip(),
                    "endpoint": form.get("endpoint", "").strip(),
                }, default_dir=default_dir)
            elif action == "b2":
                remotes.set_remote(
                    name,
                    {"type": "b2", "account": form.get("account", "").strip(), "key": form.get("key", "").strip()},
                    default_dir=default_dir,
                )
            elif action == "sftp":
                values = {
                    "type": "sftp",
                    "host": form.get("host", "").strip(),
                    "port": form.get("port", "22").strip() or "22",
                    "user": form.get("user", "").strip(),
                }
                if not values["host"] or not values["user"]:
                    raise ValueError("host and user are required")
                password, key_pem = form.get("password", ""), form.get("key_pem", "").strip()
                if not password and not key_pem:
                    raise ValueError("enter a password or a private key")
                if password:
                    values["pass"] = remotes.obscure(password)
                if key_pem:
                    values["key_pem"] = key_pem.replace("\r\n", "\n").replace("\n", "\\n")
                remotes.set_remote(name, values, default_dir=default_dir)
            elif action == "token":
                kind = form.get("type", "").strip()
                if not re.fullmatch(r"[a-z0-9]+", kind):
                    raise ValueError("type is an rclone backend name such as drive or dropbox")
                token = json.dumps(json.loads(form.get("token", "")), separators=(",", ":"))
                values = {"type": kind, "token": token}
                if kind == "drive":
                    values["scope"] = "drive"
                remotes.set_remote(name, values, default_dir=default_dir)
            elif action == "raw":
                remotes.write_raw(form.get("config", ""))
                return self._remotes_reply(session, message="rclone.conf saved.")
            else:
                return self.send_error(404)
        except json.JSONDecodeError:
            return self._remotes_reply(session, error="Token is not valid JSON.", status=400)
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            return self._remotes_reply(session, error=str(exc), status=400)
        error = check_remote(name)
        if error:
            return self._remotes_reply(session, error=f"Saved {name}, but reachability check failed: {error}", status=400)
        return self._remotes_reply(session, message=f"Saved {name} (default dir: {remotes.default_dir_for(name) or '/'}) — reachable.")

    def remotes_export(self):
        data = remotes.read_raw().encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Disposition", "attachment; filename=\"rclone.conf\"")
        self.send_header("Content-Length", str(len(data)))
        self.security_headers()
        self.end_headers()
        self.wfile.write(data)

    def env_save(self, session: str):
        lists = getattr(self, "form_lists", {})
        keys = lists.get("env_key", [])
        vals = lists.get("env_val", [])
        entries: dict[str, str] = {}
        for k, v in zip(keys, vals):
            if k.strip():
                entries[k.strip()] = v
        try:
            saved = write_env_overrides(entries)
        except (ValueError, OSError) as exc:
            return self.send_json({"error": str(exc)}, 400)
        payload = get_env_config_payload()
        payload["ok"] = True
        payload["csrf"] = csrf_for(session)
        payload["message"] = f"Saved {len(saved)} variable{'s' if len(saved) != 1 else ''} to {ENV_JSON_FILE}"
        return self.send_json(payload)

    # ---------------------------------------------------------------- pod

    def pod_page(self, session: str, message: str, embed: bool = False):
        info = pod.info()
        hidden = f'<input type="hidden" name="csrf" value="{csrf_for(session)}">'
        rows = [
            ("Pod ID", info["pod_id"] or "local / non-RunPod"),
            ("Datacenter", info["datacenter"] or "—"),
            ("Hostname", info["hostname"] or "—"),
            ("GPUs / CPUs", f'{info["gpu_count"] or "?"} / {info["cpu_count"] or "?"}'),
            ("CUDA / PyTorch", f'{info["cuda_version"] or "?"} / {info["pytorch_version"] or "?"}'),
            ("Public IP", info["public_ip"] or "none (proxy only)"),
            ("TCP ports", ", ".join(f"{k} → {v}" for k, v in info["tcp_ports"].items()) or "none"),
            ("Network volume", info["volume_id"] or "pod-local /workspace (deleted if pod is terminated)"),
            ("SSH keys", str(info["ssh_keys"])),
        ]
        table = "".join(f'<tr><th style="width:160px">{esc(k)}</th><td>{esc(v)}</td></tr>' for k, v in rows)
        commands = info["commands"]
        cmd_html = ""
        if commands:
            cmd_html = (
                f'<p class="muted" style="margin:0 0 4px">SSH</p><!--email_off--><pre class="logbox" style="margin:0 0 10px">{esc(commands["ssh"])}</pre><!--/email_off-->'
                f'<p class="muted" style="margin:0 0 4px">Pull training runs</p><!--email_off--><pre class="logbox" style="margin:0 0 10px">{esc(commands["pull_runs"])}</pre><!--/email_off-->'
                f'<p class="muted" style="margin:0 0 4px">Push dataset folder</p><!--email_off--><pre class="logbox" style="margin:0">{esc(commands["push_dataset"])}</pre><!--/email_off-->'
            )
        else:
            cmd_html = '<p class="muted">Expose TCP port 22 with a public IP on RunPod for direct SSH &amp; rsync commands.</p>'

        if info["can_control"]:
            controls = (
                f'<div class="act-row" style="justify-content:flex-start">'
                f'<form method="post" action="/pod/restart">{hidden}<button onclick="return confirm(\'Restart container? Running training stops; /workspace is preserved.\')">Restart Container</button></form>'
                f'<form method="post" action="/pod/stop">{hidden}<button class="danger" onclick="return confirm(\'Stop pod? Billing stops; container disk resets; /workspace is kept.\')">Stop Pod</button></form>'
                f'</div>'
            )
        else:
            controls = '<p class="muted" style="margin:0">RUNPOD_API_KEY not set in this environment.</p>'

        msg = f'<div class="banner">{message}</div>' if message else ""
        body = (
            f'{msg}<div class="card"><h3 class="card-title" style="margin-bottom:10px">Pod Environment</h3>'
            f'<div class="table-wrap"><table class="dense"><tbody>{table}</tbody></table></div></div>'
            f'<div class="card"><h3 class="card-title" style="margin-bottom:10px">SSH &amp; Rsync Commands</h3>{cmd_html}</div>'
            f'<div class="card"><h3 class="card-title" style="margin-bottom:10px">Power Controls</h3>{controls}</div>'
        )
        self.send_html(self.page("Pod", body, session, embed=embed))

    def pod_action(self, action: str, session: str):
        try:
            status = pod.action(action)
        except (ValueError, RuntimeError) as exc:
            if self.wants_json():
                return self.send_json({"error": str(exc)}, 400)
            return self.pod_page(session, f'<span class="err">{esc(exc)}</span>')
        if self.wants_json():
            return self.send_json({"ok": True, "action": action, "status": status})
        self.pod_page(session, f'<span class="ok">{esc(action)} requested: {esc(status)}.</span>')

    # ---------------------------------------------------------------- datasets

    def datasets_page(self, session: str, message: str, embed: bool = False):
        csrf = csrf_for(session)
        root = datasets.datasets_root()
        rem_details = remotes.remote_details()
        primary_remote = rem_details[0]["name"] if rem_details else ""

        pending = sorted(p for p in UPLOAD_DIR.glob("*.zip") if not p.name.startswith(".part-")) if UPLOAD_DIR.is_dir() else []
        pending_rows = "".join(
            f'<tr><td class="name-cell"><span class="ico">📦</span>{esc(p.name)}</td>'
            f'<td class="num">{human_size(p.stat().st_size)}</td>'
            f'<td class="act"><div class="act-row">'
            f'<a class="btn sm primary" href="/datasets/plan?path={quote(rel_of(p))}">Review &amp; Import</a>'
            f'<button type="button" class="sm danger" onclick="discardStaged(this, {esc(json.dumps(rel_of(p)))})">Discard</button>'
            f'</div></td></tr>'
            for p in pending
        )
        pending_card = ""
        if pending_rows:
            pending_card = (
                '<div class="card"><div class="card-head"><h3 class="card-title">Staged Uploads (Awaiting Import Confirmation)</h3></div>'
                f'<div class="table-wrap"><table class="dense"><tbody>{pending_rows}</tbody></table></div></div>'
            )

        inside = root == ROOT or root.is_relative_to(ROOT)
        primary_groups = self._primary_datasets(root) if root.is_dir() else []

        def _fast_count_dir(dpath: Path) -> tuple[int, list[str]]:
            f_cnt = 0
            caches: list[str] = []
            try:
                with os.scandir(dpath) as ds_it:
                    for entry in ds_it:
                        if entry.name in CACHE_DIR_NAMES and entry.is_dir(follow_symlinks=False):
                            caches.append(entry.name)
                        elif not entry.name.startswith(".") and entry.is_file(follow_symlinks=False):
                            f_cnt += 1
            except OSError:
                pass
            return f_cnt, sorted(caches)

        existing_rows = []
        for ds_name, comp_ctrls, comp_mask in primary_groups:
            d = root / ds_name
            file_count, found_caches = _fast_count_dir(d)
            companions = comp_ctrls + ([comp_mask] if comp_mask else [])
            comp_badges = []
            for cname in companions:
                c_cnt, c_caches = _fast_count_dir(root / cname)
                for cc in c_caches:
                    if cc not in found_caches:
                        found_caches.append(cc)
                c_href = f'/browse/{url_path(rel_of(root / cname))}/' if inside else "#"
                comp_badges.append(f'<a class="badge" href="{c_href}">+ {esc(cname)} ({c_cnt})</a>')
            comp_html = (" " + " ".join(comp_badges)) if comp_badges else ""
            ds_url = f"/datasets/{quote(ds_name)}"
            browse_link = (
                f'<a href="/browse/{url_path(rel_of(d))}/"><strong>{esc(ds_name)}</strong></a>{comp_html}'
                if inside
                else f"<strong>{esc(ds_name)}</strong>{comp_html}"
            )
            qsync_btn = ""
            if primary_remote and inside:
                qsync_btn = (
                    f'<button type="button" class="sm" '
                    f'onclick=\'hubPost(this, "/sync/dataset-zip", '
                    f'{esc(json.dumps({"csrf": csrf, "name": ds_name, "remote": primary_remote}))})\'>'
                    f'📦 Zip &rarr; {esc(primary_remote)}</button>'
                )
            existing_rows.append(
                f'<tr><td class="name-cell"><span class="ico">🗂️</span>{browse_link}</td>'
                f'<td class="num">{file_count} files</td>'
                f'<td class="act"><div class="act-row">'
                f'<a class="btn sm primary" href="/~{ds_url}" target="_top" onclick="return openInAitk({esc(json.dumps(ds_url))}, event)">Open in AI Toolkit ↗</a>'
                f'{qsync_btn}'
                + (f'<a class="btn sm" href="/browse/{url_path(rel_of(d))}/">Files</a>' if inside else "")
                + f'<a class="btn sm" href="/datasets/export?name={quote(ds_name)}">Export zip</a>'
                f'</div></td></tr>'
            )
        existing_html = (
            f'<div class="table-wrap"><table class="dense"><thead><tr><th>Dataset (+ Companions)</th><th style="text-align:right">Target Files</th><th class="act">Actions</th></tr></thead>'
            f'<tbody>{"".join(existing_rows)}</tbody></table></div>'
            if existing_rows
            else '<p class="muted" style="margin:0">No datasets in <code>' + esc(root) + '</code> yet — upload a zip above or pull from a cloud remote.</p>'
        )

        with JOBS_LOCK:
            ds_jobs = sorted((j for j in JOBS.values() if j["kind"] in ("dataset", "sync") and "dataset" in j["summary"].lower()), key=lambda j: j["started"], reverse=True)[:15]
        jobs_card = ""
        if ds_jobs:
            jobs_card = f'<div class="card"><h3 class="card-title" style="margin-bottom:10px">Recent Dataset Imports &amp; Cloud Archives</h3>{self.jobs_table(ds_jobs, "Operation", "None yet.")}</div>'

        pull_btn = ""
        push_all_btn = ""
        if primary_remote:
            push_all_btn = (
                f'<button type="button" class="sm primary" onclick=\'hubPost(this, "/sync/datasets-bundle", '
                f'{esc(json.dumps({"csrf": csrf, "remote": primary_remote}))})\'>'
                f'📦 Zip &amp; Push All &rarr; {esc(primary_remote)}</button>'
            )
            pull_btn = (
                f'<button type="button" class="sm" onclick=\'hubPost(this, "/datasets/pull-zips", '
                f'{esc(json.dumps({"csrf": csrf, "remote": primary_remote}))})\'>'
                f'⬇ Pull &amp; Import Zips ({esc(primary_remote)})</button>'
            )

        msg = f'<div class="banner">{message}</div>' if message else ""
        body = f"""{msg}
<div class="card">
  <div class="card-head">
    <h3 class="card-title">Upload &amp; Analyze Dataset Zip</h3>
    <div class="act-row">
      {push_all_btn}
      {pull_btn}
      <a class="btn sm" href="/~/datasets" target="_top" onclick="return openInAitk('/datasets', event)">All Datasets in AI Toolkit ↗</a>
    </div>
  </div>
  <form method="post" action="/datasets/upload" enctype="multipart/form-data" id="ds-upload-form">
    <input type="hidden" name="csrf" value="{csrf}">
    <div class="upload-drop" id="ds-dropzone">
      <div class="form-grid">
        <div class="field"><span class="lbl">Archive (<code>.zip</code> — standard, edit pairs, or shared-reference layout)</span>
          <input type="file" name="file" id="ds-file" accept=".zip,application/zip" required>
        </div>
        <div class="field"><span class="lbl">Target dataset name (auto-filled from zip)</span>
          <input name="name" id="ds-name" placeholder="my_dataset">
        </div>
        <div class="field" style="max-width:200px"><span class="lbl">&nbsp;</span>
          <button class="primary" type="submit" id="ds-submit">Upload &amp; Preview Plan</button>
        </div>
      </div>
      <div id="ds-prog-wrap" style="display:none;margin-top:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:5px;font-size:12px">
          <span id="ds-prog-stage">Uploading…</span>
          <div style="display:flex;gap:10px;align-items:center">
            <span class="mono muted" id="ds-prog-stats">0%</span>
            <button type="button" class="sm danger" id="ds-cancel-btn">Cancel</button>
          </div>
        </div>
        <div class="pbar" style="height:9px"><i id="ds-prog-bar"></i></div>
      </div>
    </div>
  </form>
  <p class="muted" style="margin:8px 0 0;font-size:12px">Nothing is extracted until you review and confirm the import plan. Zips already in <code>/workspace</code> can also be imported directly from the <a href="/browse/">Files</a> tab.</p>
</div>

{pending_card}

<div class="card">
  <div class="card-head">
    <h3 class="card-title">Datasets in <code>{esc(root)}</code></h3>
    <span class="muted" style="font-size:12px">{len(primary_groups)} dataset(s)</span>
  </div>
  {existing_html}
</div>

{jobs_card}

<script>
(function(){{
  const fileIn = document.getElementById('ds-file');
  const nameIn = document.getElementById('ds-name');
  const drop = document.getElementById('ds-dropzone');
  const form = document.getElementById('ds-upload-form');
  let nameEdited = false;

  nameIn.addEventListener('input', () => {{ nameEdited = nameIn.value.trim().length > 0; }});
  fileIn.addEventListener('change', () => {{
    if (fileIn.files && fileIn.files[0] && !nameEdited) {{
      const stem = fileIn.files[0].name.replace(/\\.zip$/i, '').replace(/[^A-Za-z0-9_\\-]+/g, '_').replace(/^_+|_+$/g, '');
      if (stem) nameIn.value = stem;
    }}
  }});

  ['dragenter','dragover'].forEach(ev => drop.addEventListener(ev, e => {{ e.preventDefault(); drop.classList.add('drag'); }}));
  ['dragleave','drop'].forEach(ev => drop.addEventListener(ev, e => {{ e.preventDefault(); drop.classList.remove('drag'); }}));
  drop.addEventListener('drop', e => {{
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {{
      fileIn.files = e.dataTransfer.files;
      fileIn.dispatchEvent(new Event('change'));
    }}
  }});

  function fmtBytes(b) {{
    const u = ['B','KB','MB','GB']; let i = 0;
    while (b >= 1024 && i < u.length - 1) {{ b /= 1024; i++; }}
    return b.toFixed(i ? 1 : 0) + ' ' + u[i];
  }}

  form.addEventListener('submit', async function(ev) {{
    if (!window.XMLHttpRequest || !fileIn.files || !fileIn.files.length) return;
    ev.preventDefault();
    const wrap = document.getElementById('ds-prog-wrap');
    const bar = document.getElementById('ds-prog-bar');
    const stage = document.getElementById('ds-prog-stage');
    const stats = document.getElementById('ds-prog-stats');
    const submitBtn = document.getElementById('ds-submit');
    const cancelBtn = document.getElementById('ds-cancel-btn');

    const file = fileIn.files[0];
    const CHUNK_SIZE = 40 * 1024 * 1024;
    const totalChunks = Math.max(1, Math.ceil(file.size / CHUNK_SIZE));
    const uploadId = Array.from(crypto.getRandomValues(new Uint8Array(6))).map(b => b.toString(16).padStart(2, '0')).join('');
    const csrfVal = form.querySelector('input[name="csrf"]').value;
    const dsName = nameIn.value.trim();
    const startedAt = Date.now();
    let aborted = false;
    let activeXhr = null;

    wrap.style.display = 'block';
    submitBtn.disabled = true;
    bar.style.width = '0%';
    stage.textContent = 'Uploading ' + file.name + '…';

    function reportParent(pct, text, done) {{
      if (window.self !== window.top) {{
        try {{
          window.parent.postMessage({{
            type: 'hub-upload-progress',
            filename: file.name,
            percent: pct,
            text: text,
            done: !!done
          }}, location.origin);
        }} catch (e) {{}}
      }}
    }}

    cancelBtn.onclick = function() {{
      aborted = true;
      if (activeXhr) activeXhr.abort();
      fetch((window.HUB_BASE || '') + '/datasets/upload-chunk?id=' + uploadId + '&abort=1', {{
        method: 'POST',
        headers: {{ 'X-CSRF-Token': csrfVal }},
        credentials: 'same-origin'
      }}).catch(() => {{}});
      reportParent(0, 'Cancelled', true);
      wrap.style.display = 'none';
      submitBtn.disabled = false;
    }};

    function sendChunk(idx) {{
      return new Promise((resolve, reject) => {{
        const start = idx * CHUNK_SIZE;
        const end = Math.min(file.size, start + CHUNK_SIZE);
        const blob = file.slice(start, end);
        const qs = new URLSearchParams({{
          id: uploadId,
          index: String(idx),
          total: String(totalChunks),
          filename: file.name,
          name: dsName
        }});
        const xhr = new XMLHttpRequest();
        activeXhr = xhr;
        xhr.upload.onprogress = function(e) {{
          const loadedTotal = start + (e.lengthComputable ? e.loaded : 0);
          const pct = file.size > 0 ? Math.min(100, Math.round((loadedTotal / file.size) * 100)) : 100;
          const elapsed = Math.max(0.2, (Date.now() - startedAt) / 1000);
          const speed = loadedTotal / elapsed;
          const eta = speed > 0 ? Math.max(0, Math.round((file.size - loadedTotal) / speed)) : 0;
          bar.style.width = pct + '%';
          const detail = pct + '% · ' + fmtBytes(loadedTotal) + ' / ' + fmtBytes(file.size) + ' · ' + fmtBytes(speed) + '/s' + (pct < 100 ? ' · ETA ' + eta + 's' : '');
          stats.textContent = detail;
          if (pct >= 100 && idx + 1 === totalChunks) stage.textContent = 'Analyzing zip structure…';
          reportParent(pct, detail, false);
        }};
        xhr.onload = function() {{
          if (xhr.status >= 200 && xhr.status < 300) {{
            try {{
              const d = JSON.parse(xhr.responseText);
              if (d.error) return reject(new Error(d.error));
              return resolve(d);
            }} catch (e) {{
              return reject(new Error('Invalid server response'));
            }}
          }}
          reject(new Error('HTTP ' + xhr.status));
        }};
        xhr.onerror = function() {{ reject(new Error('Network error')); }};
        xhr.onabort = function() {{ reject(new Error('Cancelled')); }};
        xhr.open('POST', (window.HUB_BASE || '') + '/datasets/upload-chunk?' + qs.toString(), true);
        xhr.setRequestHeader('Accept', 'application/json');
        xhr.setRequestHeader('X-Requested-With', 'XMLHttpRequest');
        xhr.setRequestHeader('X-CSRF-Token', csrfVal);
        xhr.setRequestHeader('Content-Type', 'application/octet-stream');
        xhr.send(blob);
      }});
    }}

    try {{
      let lastResp = null;
      for (let i = 0; i < totalChunks; i++) {{
        if (aborted) return;
        let attempt = 0;
        while (true) {{
          try {{
            lastResp = await sendChunk(i);
            break;
          }} catch (err) {{
            if (aborted || attempt >= 2) throw err;
            attempt++;
            await new Promise(r => setTimeout(r, 800 * attempt));
          }}
        }}
      }}
      reportParent(100, 'Complete', true);
      if (lastResp && lastResp.redirect) {{
        location.href = lastResp.redirect;
        return;
      }}
      location.reload();
    }} catch (err) {{
      if (aborted) return;
      reportParent(0, 'Failed', true);
      stage.textContent = 'Upload failed: ' + (err.message || err);
      submitBtn.disabled = false;
    }}
  }});

  window.discardStaged = async function(btn, relPath) {{
    if (!confirm('Discard staged upload "' + relPath + '"?')) return;
    btn.disabled = true;
    const body = new URLSearchParams({{ csrf: {json.dumps(csrf)}, path: relPath }});
    const r = await fetch((window.HUB_BASE || '') + '/files/delete', {{
      method: 'POST',
      headers: {{ 'Accept': 'application/json', 'Content-Type': 'application/x-www-form-urlencoded' }},
      body: body.toString(),
      credentials: 'same-origin'
    }});
    const d = await r.json();
    if (r.ok && !d.error) {{
      const tr = btn.closest('tr');
      if (tr) tr.remove();
    }} else {{
      alert(d.error || 'Discard failed');
      btn.disabled = false;
    }}
  }};
}})();
</script>
"""
        self.send_html(self.page("Datasets", body, session, active_nav="datasets", embed=embed))

    def dataset_upload(self, session: str):
        match = re.search(r'boundary="?([^";]+)"?', self.headers.get("Content-Type", ""))
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            length = -1
        if not match or length < 0:
            if self.wants_json():
                return self.send_json({"error": "expected multipart upload with Content-Length"}, 400)
            return self.send_error(400, "expected a multipart upload with Content-Length")
        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        if length > shutil.disk_usage(UPLOAD_DIR).free:
            if self.wants_json():
                return self.send_json({"error": "Not enough free disk space on /workspace"}, 507)
            return self.send_error(507, "not enough disk space for this upload")

        token = secrets.token_hex(4)
        partial = UPLOAD_DIR / f".part-{token}"
        try:
            fields, filename = parse_multipart(self.rfile, length, match.group(1).encode(), partial)
        except ValueError as exc:
            partial.unlink(missing_ok=True)
            self.close_connection = True
            if self.wants_json():
                return self.send_json({"error": str(exc)}, 400)
            return self.send_error(400, str(exc))
        if not hmac.compare_digest(fields.get("csrf", ""), csrf_for(session)):
            partial.unlink(missing_ok=True)
            if self.wants_json():
                return self.send_json({"error": "bad csrf token"}, 403)
            return self.send_error(403, "bad csrf token")
        if not filename or not filename.lower().endswith(".zip") or not partial.exists():
            partial.unlink(missing_ok=True)
            if self.wants_json():
                return self.send_json({"error": "Please select a .zip archive."}, 400)
            return self.datasets_page(session, '<span class="err">Choose a .zip file.</span>')

        stem = datasets.sanitize_stem(Path(filename.replace("\\", "/")).stem)
        final = UPLOAD_DIR / f"{token}-{stem}.zip"
        partial.rename(final)
        name = fields.get("name", "").strip() or stem
        plan_loc = f"/datasets/plan?path={quote(rel_of(final))}&name={quote(name)}"
        if self.wants_json():
            return self.send_json({"ok": True, "redirect": with_base(plan_loc)})
        self.redirect(plan_loc)

    def _read_raw_chunk_body(self, max_bytes: int = 96 * 1024 * 1024) -> tuple[bytes | None, str | None]:
        try:
            length = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            length = -1
        if length < 0 or length > max_bytes:
            return None, "invalid chunk Content-Length"
        buf = bytearray()
        rem = length
        while rem > 0:
            piece = self.rfile.read(min(CHUNK, rem))
            if not piece:
                return None, "unexpected end of upload stream"
            buf.extend(piece)
            rem -= len(piece)
        return bytes(buf), None

    def dataset_upload_chunk(self, session: str):
        query = parse_qs(urlsplit(self.path).query)
        csrf_tok = self.headers.get("X-CSRF-Token") or query.get("csrf", [""])[0]
        if not hmac.compare_digest(csrf_tok, csrf_for(session)):
            return self.send_json({"error": "bad csrf token"}, 403)
        upload_id = query.get("id", [""])[0]
        if not re.fullmatch(r"[0-9a-f]{8,24}", upload_id):
            return self.send_json({"error": "invalid upload id"}, 400)
        if query.get("abort", [""])[0] == "1":
            (UPLOAD_DIR / f".chunk-{upload_id}.part").unlink(missing_ok=True)
            return self.send_json({"ok": True, "aborted": True})
        try:
            idx = int(query.get("index", ["0"])[0])
            total = int(query.get("total", ["1"])[0])
        except ValueError:
            return self.send_json({"error": "invalid chunk index"}, 400)
        filename = Path(query.get("filename", [""])[0].replace("\\", "/")).name
        if not filename.lower().endswith(".zip"):
            return self.send_json({"error": "Please select a .zip archive."}, 400)

        data, err = self._read_raw_chunk_body()
        if err is not None or data is None:
            self.close_connection = True
            return self.send_json({"error": err or "upload read error"}, 400)

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        if len(data) > shutil.disk_usage(UPLOAD_DIR).free:
            return self.send_json({"error": "Not enough free disk space on /workspace"}, 507)

        partial = UPLOAD_DIR / f".chunk-{upload_id}.part"
        try:
            mode = "wb" if idx == 0 else "ab"
            with partial.open(mode) as fh:
                fh.write(data)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            return self.send_json({"error": str(exc)}, 500)

        if idx + 1 < total:
            return self.send_json({"ok": True, "index": idx})

        stem = datasets.sanitize_stem(Path(filename).stem)
        final = UPLOAD_DIR / f"{upload_id[:8]}-{stem}.zip"
        partial.replace(final)
        name = query.get("name", [""])[0].strip() or stem
        plan_loc = f"/datasets/plan?path={quote(rel_of(final))}&name={quote(name)}"
        return self.send_json({"ok": True, "done": True, "redirect": with_base(plan_loc)})

    def files_upload_chunk(self, session: str):
        query = parse_qs(urlsplit(self.path).query)
        csrf_tok = self.headers.get("X-CSRF-Token") or query.get("csrf", [""])[0]
        if not hmac.compare_digest(csrf_tok, csrf_for(session)):
            return self.send_json({"error": "bad csrf token"}, 403)
        upload_id = query.get("id", [""])[0]
        if not re.fullmatch(r"[0-9a-f]{8,24}", upload_id):
            return self.send_json({"error": "invalid upload id"}, 400)
        if query.get("abort", [""])[0] == "1":
            (UPLOAD_DIR / f".fchunk-{upload_id}.part").unlink(missing_ok=True)
            return self.send_json({"ok": True, "aborted": True})
        try:
            idx = int(query.get("index", ["0"])[0])
            total = int(query.get("total", ["1"])[0])
        except ValueError:
            return self.send_json({"error": "invalid chunk index"}, 400)
        dir_rel = query.get("dir", [""])[0]
        dest_dir = resolve_rel(dir_rel)
        if dest_dir is None or not dest_dir.is_dir():
            return self.send_json({"error": "destination folder not found"}, 404)
        raw_name = Path(query.get("filename", [""])[0].replace("\\", "/")).name
        safe_name = re.sub(r"[\x00-\x1f/\\]+", "_", raw_name).strip()
        if not safe_name or safe_name in (".", ".."):
            return self.send_json({"error": "invalid filename"}, 400)

        data, err = self._read_raw_chunk_body()
        if err is not None or data is None:
            self.close_connection = True
            return self.send_json({"error": err or "upload read error"}, 400)
        if len(data) > shutil.disk_usage(dest_dir).free:
            return self.send_json({"error": "Not enough free disk space on /workspace"}, 507)

        UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
        partial = UPLOAD_DIR / f".fchunk-{upload_id}.part"
        try:
            mode = "wb" if idx == 0 else "ab"
            with partial.open(mode) as fh:
                fh.write(data)
        except OSError as exc:
            partial.unlink(missing_ok=True)
            return self.send_json({"error": str(exc)}, 500)

        if idx + 1 < total:
            return self.send_json({"ok": True, "index": idx})

        final = dest_dir / safe_name
        shutil.move(str(partial), str(final))
        return self.send_json({"ok": True, "done": True, "path": rel_of(final)})

    def dataset_options(self, params: dict[str, str]) -> dict:
        rel = params.get("path", "")
        default_name = Path(rel).stem
        if rel.startswith(UPLOAD_DIR.name + "/"):
            default_name = re.sub(r"^[0-9a-f]{8}-", "", default_name)
        return {
            "path": rel,
            "name": params.get("name", "").strip() or default_name,
            "mode": params.get("mode", "auto"),
            "swap": params.get("swap") == "1",
            "keep_unpaired": params.get("keep_unpaired") == "1",
            "merge": params.get("merge") == "1",
            "captions": params.get("captions", "auto"),
        }

    def options_error(self, options: dict) -> str | None:
        if options["mode"] not in ("auto", "standard", "edit"):
            return "mode must be auto, standard or edit"
        if options["captions"] not in ("auto", "plain", "edit"):
            return "captions must be auto, plain or edit"
        return None

    def dataset_source(self, rel: str) -> Path | None:
        source = resolve_rel(rel)
        if source is None or not source.is_file() or source.suffix.lower() != ".zip":
            return None
        return source

    def analyze_dataset(self, options: dict, source: Path, root: Path) -> datasets.Plan:
        return datasets.analyze(
            source,
            options["name"],
            mode=options["mode"],
            swap=options["swap"],
            keep_unpaired=options["keep_unpaired"],
            merge=options["merge"],
            captions=options["captions"],
            root=root,
        )

    def dataset_plan_page(self, session: str, params: dict[str, str], message: str = "", embed: bool = False):
        options = self.dataset_options(params)
        error = self.options_error(options)
        if error:
            return self.send_error(400, error)
        source = self.dataset_source(options["path"])
        if source is None:
            return self.send_error(404, "zip not found in the workspace")
        root = datasets.datasets_root()
        plan = self.analyze_dataset(options, source, root)
        self.send_html(self.page("Import Dataset", self.render_plan(session, options, source, root, plan, message), session, active_nav="datasets", embed=embed))

    def render_plan(self, session: str, options: dict, source: Path, root: Path, plan: datasets.Plan, message: str) -> str:
        def checked(key):
            return " checked" if options[key] else ""

        def selected(value, key="mode"):
            return " selected" if options[key] == value else ""

        hidden = "".join(
            f'<input type="hidden" name="{k}" value="{esc(v)}">'
            for k, v in (
                ("path", options["path"]),
                ("name", options["name"]),
                ("mode", options["mode"]),
                ("swap", "1" if options["swap"] else ""),
                ("keep_unpaired", "1" if options["keep_unpaired"] else ""),
                ("merge", "1" if options["merge"] else ""),
                ("captions", options["captions"]),
            )
            if v
        )

        folder_rows = "".join(
            f'<tr><td class="name-cell"><code>{esc(root / folder)}</code></td><td class="num">{len(entries)} files</td>'
            f'<td class="date">{"exists (merging)" if (root / folder).exists() else "new folder"}</td></tr>'
            for folder, entries in plan.folders.items()
        )
        sample_rows = "".join(
            f'<tr><td class="mono">{esc(s["stem"])}</td><td class="name-cell">{esc(s["target"])}</td>'
            f'<td class="name-cell">{"<br>".join(esc(c) for c in s["controls"]) or "—"}</td>'
            f'<td class="name-cell muted">{esc(s["caption"]) or "—"}</td></tr>'
            for s in plan.samples
        )
        notes = "".join(f"<li>{esc(n)}</li>" for n in plan.notes)
        errors = "".join(f'<li class="err">{esc(e)}</li>' for e in plan.errors)

        usage = ""
        caption_hint = ""
        if not plan.errors and plan.alt_caption_variant:
            caption_hint = (
                f" Caption Extension <code>txt</code> trains on {esc(plan.caption_variant)} captions, "
                f"<code>{esc(plan.alt_caption_variant)}.txt</code> trains on {esc(plan.alt_caption_variant)} captions."
            )
        if not plan.errors and plan.mode == "edit":
            controls = ", ".join(plan.control_folders)
            usage = (
                f"<p>In AI Toolkit job setup: <strong>Target Dataset</strong> = <code>{esc(plan.name)}</code>, "
                f"<strong>Control Dataset{'s 1-' + str(len(plan.control_folders)) if len(plan.control_folders) > 1 else ''}</strong> = "
                f"<code>{esc(controls)}</code>"
                + (f", mask_path = <code>{esc(root / plan.mask_folder)}</code>" if plan.mask_folder else "")
                + f".{caption_hint}</p>"
            )
        elif not plan.errors:
            usage = f"<p>In AI Toolkit job setup: <strong>Target Dataset</strong> = <code>{esc(plan.name)}</code>.{caption_hint}</p>"

        disabled = " disabled" if plan.errors else ""
        msg = f'<div class="banner err-b">{message}</div>' if message else ""
        return f"""{msg}
<div class="toolbar">
  <a class="btn sm" href="/datasets">&larr; Datasets</a>
  <strong style="color:#fff">Import Plan: {esc(source.name)}</strong>
  <span class="badge">{esc(plan.mode)}</span>
  <span class="muted" style="font-size:12px">{human_size(plan.total_bytes)} to extract</span>
</div>

<div class="card">
  <h3 class="card-title" style="margin-bottom:10px">Import Options</h3>
  <form method="get" action="/datasets/plan">
    <input type="hidden" name="path" value="{esc(options["path"])}">
    <div class="form-grid">
      <div class="field"><span class="lbl">Dataset name</span><input name="name" value="{esc(options["name"])}"></div>
      <div class="field"><span class="lbl">Dataset type</span>
        <select name="mode">
          <option value="auto"{selected("auto")}>auto-detect</option>
          <option value="standard"{selected("standard")}>standard (targets + captions)</option>
          <option value="edit"{selected("edit")}>edit (targets + stem-paired controls)</option>
        </select>
      </div>
      <div class="field"><span class="lbl">Primary <code>&lt;stem&gt;.txt</code> caption</span>
        <select name="captions">
          <option value="auto"{selected("auto", "captions")}>auto (edit instructions for edit, plain otherwise)</option>
          <option value="plain"{selected("plain", "captions")}>plain captions (&lt;stem&gt;.txt)</option>
          <option value="edit"{selected("edit", "captions")}>edit instructions (&lt;stem&gt;_edit.txt)</option>
        </select>
      </div>
    </div>
    <div style="margin:10px 0">
      <label class="inline"><input type="checkbox" name="swap" value="1"{checked("swap")}> Swap target &amp; control</label>
      <label class="inline"><input type="checkbox" name="keep_unpaired" value="1"{checked("keep_unpaired")}> Keep unpaired targets</label>
      <label class="inline"><input type="checkbox" name="merge" value="1"{checked("merge")}> Merge into existing folders</label>
    </div>
    <button type="submit">Re-analyze Archive</button>
  </form>
</div>

<div class="card">
  <div class="card-head">
    <h3 class="card-title">Extraction Summary ({esc(plan.layout)})</h3>
    <form method="post" action="/datasets/import" style="margin:0">
      <input type="hidden" name="csrf" value="{csrf_for(session)}">{hidden}
      <button class="primary" type="submit"{disabled}>Confirm &amp; Import Dataset</button>
    </form>
  </div>
  {f'<ul>{errors}</ul>' if errors else ''}
  <div class="table-wrap"><table class="dense"><thead><tr><th>Destination Folder</th><th style="text-align:right">Files</th><th>State</th></tr></thead><tbody>{folder_rows}</tbody></table></div>
  {f'<ul style="margin:10px 0 0;padding-left:18px">{notes}</ul>' if notes else ''}
  {usage}
</div>

<div class="card">
  <h3 class="card-title" style="margin-bottom:10px">Sample Pairing Preview</h3>
  <div class="table-wrap"><table class="dense"><thead><tr><th>Stem</th><th>Target</th><th>Control(s)</th><th>Caption</th></tr></thead><tbody>{sample_rows}</tbody></table></div>
</div>"""

    def dataset_import(self, form: dict[str, str], session: str):
        options = self.dataset_options(form)
        error = self.options_error(options)
        if error:
            return self.send_error(400, error)
        source = self.dataset_source(options["path"])
        if source is None:
            return self.send_error(404, "zip not found in the workspace")
        root = datasets.datasets_root()
        plan = self.analyze_dataset(options, source, root)
        if plan.errors:
            body = self.render_plan(session, options, source, root, plan, "Fix the errors below before importing.")
            return self.send_html(self.page("Import Dataset", body, session, active_nav="datasets"), 409)

        def work(ctx):
            ctx.log(f"importing {source.name} as {plan.mode} dataset '{plan.name}' into {root}")
            for note in plan.notes:
                ctx.log(f"  {note}")
            datasets.execute(plan, root, ctx.log, ctx.cancelled)
            if source.parent == UPLOAD_DIR:
                source.unlink(missing_ok=True)
                ctx.log(f"removed uploaded {source.name}")
            ctx.log("done")

        job_id = start_job(
            "dataset",
            f"import {source.name} -> {plan.name} ({plan.mode})",
            work,
            meta={"result_dataset": plan.name},
        )
        self.redirect(f"/jobs/{job_id}")

    # ---------------------------------------------------------------- dataset export

    def export_options(self, params: dict[str, list[str]], root: Path) -> dict:
        name = params.get("name", [""])[0]
        if params.get("configured", [""])[0] == "1":
            controls = [c for c in params.get("control", []) if c]
            mask = params.get("mask", [""])[0] or None
        else:
            controls, mask = dataset_export.companions(root, name)
        return {"name": name, "controls": controls, "mask": mask}

    def export_query(self, options: dict) -> str:
        parts = [("name", options["name"]), ("configured", "1")]
        parts += [("control", c) for c in options["controls"]]
        if options["mask"]:
            parts.append(("mask", options["mask"]))
        return "&".join(f"{k}={quote(v)}" for k, v in parts)

    def dataset_export_page(self, session: str, params: dict[str, list[str]], message: str = "", embed: bool = False):
        root = datasets.datasets_root()
        options = self.export_options(params, root)
        names = dataset_export.list_datasets(root)
        if options["name"] not in names:
            return self.send_error(404, "dataset not found")
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        csrf = csrf_for(session)
        companion_controls, companion_mask = dataset_export.companions(root, options["name"])
        others = [n for n in names if n != options["name"]]
        ordered = options["controls"] + [n for n in companion_controls if n not in options["controls"]]
        ordered += [n for n in others if n not in ordered]
        control_boxes = "".join(
            f'<label class="inline"><input type="checkbox" name="control" value="{esc(n)}"'
            f'{" checked" if n in options["controls"] else ""}> {esc(n)}</label>'
            for n in ordered
        ) or '<p class="muted" style="margin:0">No companion dataset folders found.</p>'
        mask_options = '<option value="">none</option>' + "".join(
            f'<option value="{esc(n)}"{" selected" if n == options["mask"] else ""}>{esc(n)}</option>' for n in others
        )
        hidden = f'<input type="hidden" name="name" value="{esc(options["name"])}"><input type="hidden" name="configured" value="1">'
        hidden += "".join(f'<input type="hidden" name="control" value="{esc(c)}">' for c in options["controls"])
        if options["mask"]:
            hidden += f'<input type="hidden" name="mask" value="{esc(options["mask"])}">'

        rem_details = remotes.remote_details()
        has_remotes = bool(rem_details)
        ws_checked = "" if has_remotes else " checked"
        rem_checked = " checked" if has_remotes else ""
        default_rpath = remotes.remote_subpath(rem_details[0]["name"], "ai-toolkit/datasets") if has_remotes else "ai-toolkit/datasets"
        remote_options = "".join(f'<option value="{esc(r["name"])}">{esc(r["name"])} ({esc(r["type"])})</option>' for r in rem_details)
        rem_json = json.dumps(rem_details)

        remote_html = (
            f'<div style="margin-top:8px;padding:10px;border:1px solid var(--border);border-radius:8px;background:#0f0f0f">'
            f'<label class="inline"><input type="radio" name="dest" value="remote"{rem_checked}> Upload directly to cloud remote</label>'
            f'<div class="form-grid" style="margin-top:8px">'
            f'<div class="field"><span class="lbl">Remote</span><select name="remote" id="exp-remote">{remote_options}</select></div>'
            f'<div class="field"><span class="lbl">Remote folder</span><input name="remote_path" id="exp-rpath" value="{esc(default_rpath)}"></div>'
            f'</div></div>'
            f'<script>(function(){{const R={rem_json};const s=document.getElementById("exp-remote"),p=document.getElementById("exp-rpath");let m=false;p.addEventListener("input",()=>m=true);s.addEventListener("change",()=>{{if(m)return;const rec=R.find(x=>x.name===s.value);const b=rec?(rec.default_dir||""):"ai-toolkit";p.value=b?(b.endsWith("/datasets")?b:b+"/datasets"):"datasets";}});}})();</script>'
            if has_remotes
            else '<p class="muted" style="margin:8px 0 0">No cloud remotes configured yet — <a href="/sync?remotes=1">configure a remote</a> to export straight to Google Drive, Dropbox, R2, or S3.</p>'
        )
        notes = "".join(f"<li>{esc(n)}</li>" for n in plan.notes)
        errors = "".join(f'<li class="err">{esc(e)}</li>' for e in plan.errors)
        disabled = " disabled" if plan.errors else ""
        download = (
            f'<a class="btn" href="/datasets/export.zip?{self.export_query(options)}">⬇ Direct Browser Download (.zip)</a>'
            if not plan.errors
            else ""
        )
        ds_url = f"/datasets/{quote(options['name'])}"
        msg = f'<div class="banner">{message}</div>' if message else ""
        body = f"""{msg}
<div class="toolbar">
  <a class="btn sm" href="/datasets">&larr; Datasets</a>
  <strong style="color:#fff">Export Dataset: {esc(options["name"])}</strong>
  <div class="spacer"></div>
  <a class="btn sm primary" href="/~{ds_url}" target="_top" onclick="return openInAitk({esc(json.dumps(ds_url))}, event)">Open in AI Toolkit ↗</a>
</div>

<div class="card">
  <h3 class="card-title" style="margin-bottom:8px">Companion Control &amp; Mask Folders</h3>
  <form method="get" action="/datasets/export">
    <input type="hidden" name="name" value="{esc(options["name"])}"><input type="hidden" name="configured" value="1">
    <p class="muted" style="margin:0 0 8px">Control slots in order (auto-detected: {esc(", ".join(companion_controls) or "none")}):</p>
    <div style="margin-bottom:10px">{control_boxes}</div>
    <div class="form-grid" style="max-width:420px">
      <div class="field"><span class="lbl">Mask folder (auto: {esc(companion_mask or "none")})</span><select name="mask">{mask_options}</select></div>
      <div class="field"><span class="lbl">&nbsp;</span><button type="submit">Update Archive Plan</button></div>
    </div>
  </form>
</div>

<div class="card">
  <div class="card-head">
    <h3 class="card-title">Portable Archive Destination</h3>
    <span class="muted">{len(plan.entries)} files · {human_size(plan.total_bytes)}</span>
  </div>
  {f'<ul>{errors}</ul>' if errors else ''}
  <p class="muted" style="margin:0 0 8px">Round-trip layout: targets + <code>&lt;stem&gt;.txt</code> + <code>&lt;stem&gt;_edit.txt</code>{" + deduplicated shared reference" if plan.shared else ""}.</p>
  {f'<ul style="margin:0 0 12px;padding-left:18px">{notes}</ul>' if notes else ''}
  <form method="post" action="/datasets/export">
    <input type="hidden" name="csrf" value="{csrf}">{hidden}
    <div style="padding:10px;border:1px solid var(--border);border-radius:8px;background:#0f0f0f">
      <label class="inline"><input type="radio" name="dest" value="workspace"{ws_checked}> Save to pod volume (<code>{esc(ROOT / "exports" / (options["name"] + ".zip"))}</code>)</label>
    </div>
    {remote_html}
    <div class="act-row" style="justify-content:flex-start;margin-top:12px">
      <button class="primary" type="submit"{disabled}>Start Background Export</button>
      {download}
    </div>
  </form>
</div>"""
        self.send_html(self.page(f"Export {options['name']}", body, session, active_nav="datasets", embed=embed))

    def dataset_export_download(self, params: dict[str, list[str]]):
        root = datasets.datasets_root()
        options = self.export_options(params, root)
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        if plan.errors:
            return self.send_error(400, "; ".join(plan.errors))
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(options['name'])}.zip")
        self.send_header("Connection", "close")
        self.security_headers()
        self.end_headers()
        self.close_connection = True
        dataset_export.write_zip(plan, StreamWriter(self.wfile))

    def dataset_export_start(self, form: dict[str, str], session: str):
        root = datasets.datasets_root()
        options = self.export_options(self.form_lists, root)
        query = {k: v for k, v in self.form_lists.items() if k in ("name", "configured", "control", "mask")}
        plan = dataset_export.plan_export(root, options["name"], options["controls"], options["mask"])
        if plan.errors:
            return self.dataset_export_page(session, query, '<span class="err">Fix the errors below first.</span>')
        dest = form.get("dest", "")
        name = options["name"]

        if dest == "workspace":
            out_dir = ROOT / "exports"
            out_dir.mkdir(parents=True, exist_ok=True)
            if plan.total_bytes > shutil.disk_usage(out_dir).free:
                return self.dataset_export_page(session, query, '<span class="err">Not enough disk space for the zip.</span>')

            def work(ctx):
                out = out_dir / f"{name}.zip"
                if out.exists():
                    out = out_dir / f"{name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.zip"
                partial = out.with_name(f".{out.name}.part")
                try:
                    dataset_export.write_zip(plan, partial, ctx.cancelled, ctx.log)
                    partial.rename(out)
                finally:
                    partial.unlink(missing_ok=True)
                ctx.log(f"saved {out}")

            job_id = start_job("dataset", f"export {name} -> {ROOT / 'exports'}", work)
            return self.redirect(f"/jobs/{job_id}")

        if dest == "remote":
            remote = form.get("remote", "").strip().rstrip(":")
            remote_path = form.get("remote_path", "").strip().strip("/")
            if not REMOTE_NAME_RE.match(remote) or remote not in list_remotes():
                return self.dataset_export_page(session, query, '<span class="err">Choose a configured remote.</span>')
            tmp_dir = ROOT / ".exports"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            if plan.total_bytes > shutil.disk_usage(tmp_dir).free:
                return self.dataset_export_page(session, query, '<span class="err">Not enough disk space to stage the zip.</span>')
            target = f"{remote}:{remote_path + '/' if remote_path else ''}{name}.zip"

            def work(ctx):
                ctx.log(f"checking {remote}:")
                error = check_remote(remote)
                if error:
                    raise RuntimeError(f"{remote} is not reachable: {error}")
                tmp = tmp_dir / f"{secrets.token_hex(4)}-{name}.zip"
                try:
                    dataset_export.write_zip(plan, tmp, ctx.cancelled, ctx.log)
                    ctx.run(
                        [remotes.rclone_bin(), "copyto", str(tmp), target]
                        + remotes.transfer_flags(remote)
                        + ["--stats", "2s", "--stats-one-line", "--stats-log-level", "NOTICE"]
                    )
                finally:
                    tmp.unlink(missing_ok=True)
                ctx.log(f"uploaded {target}")

            job_id = start_job("dataset", f"export {name} -> {target}", work)
            return self.redirect(f"/jobs/{job_id}")

        self.dataset_export_page(session, query, '<span class="err">Choose a destination.</span>')


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    bar = "=" * 64
    lines = [bar, f" {BRAND} on {HOST}:{PORT}{BASE_PATH or ''}, serving {ROOT}", f" rclone binary: {remotes.rclone_bin()}"]
    if PASSWORD_GENERATED:
        lines.append(f" Password (AI-Toolkit Workspace & AI Toolkit): {PASSWORD}")
        lines.append(" (generated for this container; set ACCESS_PASSWORD to choose one)")
    else:
        lines.append(" Password: from ACCESS_PASSWORD")
    dashboard = pod.proxy_url(pod.DASHBOARD_PORT)
    if dashboard:
        lines.append(f" Workspace URL: {dashboard}")
    ssh = pod.ssh_target()
    if ssh:
        lines.append(f" SSH: ssh -l root -p {ssh[1]} {ssh[0]}")
    lines.append(bar)
    print("\n".join(lines), flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
