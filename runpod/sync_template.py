#!/usr/bin/env python3
"""Create or update the RunPod pod template from runpod/template.json.

  python3 runpod/sync_template.py [--image IMAGE] [--name NAME] [--keep-missing-secrets] [--dry-run]

Reads RUNPOD_API_KEY (or RUNPOD_KEY) from the environment or .env.
RunPod's account-wide secret syntax is `{{ RUNPOD_SECRET_name }}` (no `$`). Because RunPod fails pod
deployment if a template references a secret name that does not exist in the account, sync_template.py
checks GET /v2/account/secrets (when permitted) and maps each env var to the first matching secret in
`secretFallbacks`, or falls back to a safe preset (`auto` / `none`) that the container treats as blank.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.runpod.io/v2"
CONFIG = Path(__file__).resolve().parent / "template.json"
ENV_FILE = Path(__file__).resolve().parent / ".." / ".env"
SECRET_REF_RE = re.compile(r"^\$?\{\{\s*RUNPOD_SECRET_([A-Za-z0-9_.\-]+)\s*\}\}$")
SAFE_BLANKS = {
    "ACCESS_PASSWORD": "auto",
    "HF_TOKEN": "none",
    "AITK_GIT_TOKEN": "none",
    "WANDB_API_KEY": "none",
    "CIVITAI_API_TOKEN": "none",
}


def load_dotenv(path: Path):
    if not path.is_file():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip().removeprefix("export ").strip()
        v = v.strip().strip("'\"")
        if k and k not in os.environ:
            os.environ[k] = v


def request(method: str, path: str, key: str, body: dict | None = None, query: dict | None = None):
    url = API + path
    if query:
        url += "?" + urllib.parse.urlencode(query, doseq=True)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {key}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"{method} {path} failed: HTTP {exc.code}: {detail}")


def account_secrets(key: str) -> set[str] | None:
    req = urllib.request.Request(
        API + "/account/secrets",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            print("note: API key lacks account secrets read permission; keeping template secret refs verbatim")
            return None
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"GET /account/secrets failed: HTTP {exc.code}: {detail}")
    return {s["name"] for s in data.get("secrets", []) if isinstance(s, dict) and s.get("name")}


def resolve_secret_envs(env: dict[str, str], fallbacks: dict[str, list[str]], existing: set[str] | None, keep_missing: bool) -> dict[str, str]:
    resolved = dict(env)
    for var, val in list(resolved.items()):
        match = SECRET_REF_RE.match(val.strip())
        if not match:
            continue
        primary = match.group(1)
        # normalize accidental ${{ RUNPOD_SECRET_foo }} to RunPod's {{ RUNPOD_SECRET_foo }}
        resolved[var] = f"{{{{ RUNPOD_SECRET_{primary} }}}}"
        if existing is None or keep_missing:
            continue
        candidates = fallbacks.get(var) or [primary]
        if primary not in candidates:
            candidates = [primary] + list(candidates)
        chosen = next((c for c in candidates if c in existing), None)
        if chosen:
            resolved[var] = f"{{{{ RUNPOD_SECRET_{chosen} }}}}"
            print(f"env {var} -> {{{{ RUNPOD_SECRET_{chosen} }}}}")
        else:
            fallback_val = SAFE_BLANKS.get(var, "none")
            resolved[var] = fallback_val
            print(f"env {var} -> {fallback_val!r} (secret {primary!r} not in RunPod account; prevents pod deploy failure)")
    return resolved


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def cuda_versions(key: str, minimum: str) -> list[str] | None:
    url = API + "/catalog/gpus?" + urllib.parse.urlencode(
        {"include": "AVAILABILITY", "product": "POD", "minCudaVersion": minimum}
    )
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            catalog = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            print("note: API key lacks catalog:read; omitting allowedCudaVersions filter on template")
            return None
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"GET /catalog/gpus failed: HTTP {exc.code}: {detail}")
    found = set()
    for gpu in catalog.get("gpus", []):
        for entry in gpu.get("cudaVersions") or []:
            if version_key(entry["version"]) >= version_key(minimum):
                found.add(entry["version"])
    if not found:
        sys.exit(f"RunPod offers no pod CUDA version >= {minimum}; cannot build allowedCudaVersions.")
    return sorted(found, key=version_key)


def find_template(key: str, name: str) -> dict | None:
    cursor = None
    while True:
        query = {"limit": 1000}
        if cursor:
            query["cursor"] = cursor
        page = request("GET", "/templates", key, query=query)
        for template in page.get("templates", []):
            if template.get("name") == name:
                return template
        pagination = page.get("pagination") or {}
        if not pagination.get("hasNextPage"):
            return None
        cursor = pagination.get("nextCursor")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--image", help="override the template image")
    parser.add_argument("--name", help="override the template name")
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--keep-missing-secrets", action="store_true", help="keep {{ RUNPOD_SECRET_... }} even if the secret is not in the account")
    parser.add_argument("--dry-run", action="store_true", help="print the request body without calling the API")
    args = parser.parse_args()

    config = json.loads(args.config.read_text())
    body = dict(config["template"])
    fallbacks = config.get("secretFallbacks") or {}
    if args.image:
        body["image"] = args.image
    if args.name:
        body["name"] = args.name
    minimum = config.get("minCudaVersion")

    load_dotenv(ENV_FILE.resolve())
    key = (os.environ.get("RUNPOD_API_KEY") or os.environ.get("RUNPOD_KEY") or "").strip()
    if args.dry_run:
        body["env"] = resolve_secret_envs(body.get("env") or {}, fallbacks, None, True)
        if minimum:
            body["allowedCudaVersions"] = f"<every RunPod pod CUDA version >= {minimum}>"
        print(json.dumps(body, indent=2))
        return
    if not key:
        sys.exit("RUNPOD_API_KEY is not set.")

    secrets_in_account = account_secrets(key)
    body["env"] = resolve_secret_envs(body.get("env") or {}, fallbacks, secrets_in_account, args.keep_missing_secrets)

    if minimum:
        versions = cuda_versions(key, minimum)
        if versions:
            body["allowedCudaVersions"] = versions
            print(f"allowedCudaVersions: {', '.join(versions)}")

    existing = find_template(key, body["name"])
    if existing:
        result = request("PATCH", f"/templates/{existing['id']}", key, body)
        print(f"updated template {result['id']} ({result['name']}) -> {result['image']}")
    else:
        result = request("POST", "/templates", key, body)
        print(f"created template {result['id']} ({result['name']}) -> {result['image']}")


if __name__ == "__main__":
    main()
