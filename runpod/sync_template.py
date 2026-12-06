#!/usr/bin/env python3
"""Create or update the RunPod pod template from runpod/template.json.

  python3 runpod/sync_template.py [--id ID] [--image IMAGE] [--name NAME] [--dry-run]

Reads RUNPOD_API_KEY / RUNPOD_KEY (scoped REST v2 key) from the environment or .env, and only uses
GraphQL when RUNPOD_GRAPHQL_KEY is explicitly set (and --rest-only is not passed). Without
RUNPOD_GRAPHQL_KEY (for example in CI or with a scoped REST-only key), it strictly updates REST v2
fields via POST/PATCH /v2/templates and skips GraphQL fields (`portLabels` / `readme`) cleanly.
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
GRAPHQL_URL = "https://api.runpod.io/graphql"
CONFIG = Path(__file__).resolve().parent / "template.json"
ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
LEGACY_NAMES = ("AI Toolkit with Sync Hub", "AI Toolkit + Hub", "AI Toolkit (aitk-runpod)")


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
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"{method} {path} failed: HTTP {exc.code}: {detail}")


def graphql(key: str, query: str, variables: dict | None = None) -> dict:
    payload = json.dumps({"query": query, "variables": variables or {}}).encode()
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "runpodctl/aitk-runpod",
        },
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read() or b"{}")
    if data.get("errors"):
        raise RuntimeError(data["errors"][0].get("message") or str(data["errors"]))
    return data.get("data") or {}


def apply_graphql_fields(gql_key: str, template_id: str, rest_body: dict, port_labels: list[dict], readme: str):
    state_data = graphql(
        gql_key,
        """
        query GetTemplateForPortLabels {
          myself {
            podTemplates {
              id
              name
              imageName
              dockerArgs
              env { key value }
              ports
              volumeMountPath
              volumeInGb
              containerDiskInGb
              containerRegistryAuthId
              startJupyter
              startSsh
              startScript
              isServerless
              isPublic
              readme
              advancedStart
              category
              portsConfig { port name }
            }
          }
        }
        """,
    )
    templates = (state_data.get("myself") or {}).get("podTemplates") or []
    state = next((t for t in templates if t.get("id") == template_id), None)
    if state is None:
        raise RuntimeError(f"template {template_id} not found via GraphQL")

    env_map = rest_body.get("env") or {}
    env_pairs = [{"key": k, "value": env_map[k]} for k in sorted(env_map)]
    mounts = (rest_body.get("mounts") or {}).get("persistent") or {}
    ports_list = rest_body.get("ports") or []
    normalized_labels = [
        {"port": str(item["port"]).split("/")[0].strip(), "name": item["name"].strip()}
        for item in port_labels
    ]

    save_input = {
        "id": template_id,
        "name": rest_body["name"],
        "imageName": rest_body["image"],
        "containerDiskInGb": rest_body.get("disk", state.get("containerDiskInGb") or 80),
        "containerRegistryAuthId": "" if rest_body.get("public") else (rest_body.get("registry") or state.get("containerRegistryAuthId") or ""),
        "dockerArgs": state.get("dockerArgs") or "",
        "env": env_pairs,
        "ports": ",".join(ports_list),
        "portsConfig": normalized_labels,
        "volumeInGb": mounts.get("size", state.get("volumeInGb") or 0),
        "isPublic": bool(rest_body.get("public", False)),
        "isServerless": bool(rest_body.get("serverless", False)),
        "startJupyter": bool(rest_body.get("startJupyter", True)),
        "startSsh": bool(rest_body.get("startSsh", True)),
        "advancedStart": bool(state.get("advancedStart", False)),
        "readme": readme if readme != "" else (state.get("readme") or ""),
    }
    vol_path = mounts.get("path") or state.get("volumeMountPath") or ""
    if vol_path:
        save_input["volumeMountPath"] = vol_path
    if state.get("startScript"):
        save_input["startScript"] = state["startScript"]
    category = rest_body.get("category") or state.get("category") or ""
    if category:
        save_input["category"] = category

    graphql(
        gql_key,
        """
        mutation UpdateTemplatePortLabels($input: SaveTemplateInput) {
          saveTemplate(input: $input) {
            id
          }
        }
        """,
        {"input": save_input},
    )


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


def resolve_registry_id(key: str, name_or_id: str) -> str | None:
    req = urllib.request.Request(
        API + "/registries",
        headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            print("note: API key lacks registries:read; skipping registry credential lookup")
            return None
        detail = exc.read().decode("utf-8", errors="replace")
        sys.exit(f"GET /registries failed: HTTP {exc.code}: {detail}")
    regs = data.get("registries") or []
    for candidate in (name_or_id, name_or_id.split(".")[0]):
        found = next((r for r in regs if r.get("id") == candidate or r.get("name") == candidate), None)
        if found:
            return found["id"]
    return None


def find_template(key: str, names: tuple[str, ...], explicit_id: str | None = None) -> dict | None:
    cursor = None
    all_templates: list[dict] = []
    while True:
        query = {"limit": 1000}
        if cursor:
            query["cursor"] = cursor
        page = request("GET", "/templates", key, query=query)
        all_templates.extend(page.get("templates", []))
        pagination = page.get("pagination") or {}
        if not pagination.get("hasNextPage"):
            break
        cursor = pagination.get("nextCursor")
    if explicit_id:
        return next((t for t in all_templates if t.get("id") == explicit_id), None)
    for candidate_name in names:
        found = next((t for t in all_templates if t.get("name") == candidate_name), None)
        if found:
            return found
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--id", help="explicit template ID to update")
    parser.add_argument("--image", help="override the template image")
    parser.add_argument("--name", help="override the template name")
    parser.add_argument("--registry", help="registry credential name or ID (overrides registryAuthName)")
    parser.add_argument("--rest-only", action="store_true", help="update REST v2 fields only; skip GraphQL portLabels and readme")
    parser.add_argument("--config", type=Path, default=CONFIG)
    parser.add_argument("--dry-run", action="store_true", help="print the request body without calling the API")
    args = parser.parse_args()

    config = json.loads(args.config.read_text())
    body = dict(config["template"])
    target_id = (args.id or os.environ.get("RUNPOD_TEMPLATE_ID") or config.get("templateId") or "").strip() or None
    port_labels = config.get("portLabels") or []
    readme = config.get("readme") or ""
    readme_file = config.get("readmeFile") or ""
    if readme_file:
        readme_path = (args.config.resolve().parent / readme_file).resolve()
        if not readme_path.is_file():
            sys.exit(f"readmeFile not found: {readme_path}")
        readme = readme_path.read_text(encoding="utf-8")
    registry_pref = (args.registry if args.registry is not None else config.get("registryAuthName") or "").strip()
    if args.image:
        body["image"] = args.image
    if args.name:
        body["name"] = args.name
    minimum = config.get("minCudaVersion")

    load_dotenv(ENV_FILE)
    rest_key = (os.environ.get("RUNPOD_API_KEY") or os.environ.get("RUNPOD_KEY") or "").strip()
    # Never fall back to rest_key for GraphQL: GraphQL requires an unscoped/legacy key, whereas
    # automated runners should only carry a scoped REST v2 key and stick to the normal PATCH path.
    gql_key = "" if args.rest_only else os.environ.get("RUNPOD_GRAPHQL_KEY", "").strip()

    if args.dry_run:
        preview = dict(body)
        if minimum:
            preview["allowedCudaVersions"] = f"<every RunPod pod CUDA version >= {minimum}>"
        if gql_key:
            if port_labels:
                preview["portsConfig (GraphQL)"] = port_labels
            if readme:
                preview["readme (GraphQL)"] = f"<{len(readme)} chars from {readme_file or 'inline'}>"
        print(json.dumps(preview, indent=2))
        return
    if not rest_key:
        sys.exit("RUNPOD_API_KEY (or RUNPOD_KEY) is not set.")

    if minimum:
        versions = cuda_versions(rest_key, minimum)
        if versions:
            body["allowedCudaVersions"] = versions
            print(f"allowedCudaVersions: {', '.join(versions)}")

    if body.get("public"):
        body.pop("registry", None)
    elif registry_pref and not body.get("registry"):
        reg_id = resolve_registry_id(rest_key, registry_pref)
        if reg_id:
            body["registry"] = reg_id
            print(f"registry: {registry_pref} -> {reg_id}")
        else:
            print(f"note: no container registry credential matching {registry_pref!r} found; leaving public pull")

    existing = find_template(rest_key, (body["name"],) + LEGACY_NAMES, target_id)
    if existing:
        if body.get("public") and existing.get("registry") and gql_key:
            apply_graphql_fields(gql_key, existing["id"], body, port_labels, readme)
        result = request("PATCH", f"/templates/{existing['id']}", rest_key, body)
        action = "updated"
    else:
        result = request("POST", "/templates", rest_key, body)
        action = "created"

    if port_labels or readme:
        if gql_key:
            try:
                apply_graphql_fields(gql_key, result["id"], body, port_labels, readme)
                if port_labels:
                    label_summary = ", ".join(f"{p['port']}={p['name']}" for p in port_labels)
                    print(f"portLabels: {label_summary}")
                if readme:
                    print(f"readme: {len(readme)} chars ({readme_file or 'inline'})")
                # Re-apply REST v2 fields in case GraphQL saveTemplate cleared v2-only fields (allowedCudaVersions)
                if "allowedCudaVersions" in body:
                    result = request(
                        "PATCH",
                        f"/templates/{result['id']}",
                        rest_key,
                        {"allowedCudaVersions": body["allowedCudaVersions"]},
                    )
            except (urllib.error.HTTPError, RuntimeError) as exc:
                print(f"warning: could not set GraphQL port labels / readme: {exc}", file=sys.stderr)
        else:
            print("note: RUNPOD_GRAPHQL_KEY not set; updated REST v2 fields only (existing port labels and readme preserved)")

    print(f"{action} template {result['id']} ({result['name']}) -> {result['image']}")


if __name__ == "__main__":
    main()
