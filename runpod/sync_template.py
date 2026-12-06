#!/usr/bin/env python3
"""Create or update the RunPod pod template from runpod/template.json.

  RUNPOD_API_KEY=... python3 runpod/sync_template.py [--image IMAGE] [--name NAME] [--dry-run]

The API key needs the templates:write scope, plus catalog:read when minCudaVersion is set.
The template is matched by name: an existing template with that name is updated, otherwise one
is created. minCudaVersion expands to every CUDA version >= it that RunPod currently offers for
pods, because a template can only carry an exact allowedCudaVersions list.
"""

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

API = "https://api.runpod.io/v2"
CONFIG = Path(__file__).resolve().parent / "template.json"
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"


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


def version_key(version: str) -> tuple[int, ...]:
    return tuple(int(p) for p in version.split("."))


def cuda_versions(key: str, minimum: str) -> list[str] | None:
    url = API + "/catalog/gpus?" + urllib.parse.urlencode(
        {"include": "AVAILABILITY", "product": "POD", "minCudaVersion": minimum}
    )
    req = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {key}",
            "Accept": "application/json",
        },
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
    parser.add_argument("--dry-run", action="store_true", help="print the request body without calling the API")
    args = parser.parse_args()

    config = json.loads(args.config.read_text())
    body = dict(config["template"])
    if args.image:
        body["image"] = args.image
    if args.name:
        body["name"] = args.name
    minimum = config.get("minCudaVersion")

    load_dotenv(ENV_FILE)
    key = (os.environ.get("RUNPOD_API_KEY") or os.environ.get("RUNPOD_KEY") or "").strip()
    if args.dry_run:
        if minimum:
            body["allowedCudaVersions"] = f"<every RunPod pod CUDA version >= {minimum}>"
        print(json.dumps(body, indent=2))
        return
    if not key:
        sys.exit("RUNPOD_API_KEY is not set.")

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
