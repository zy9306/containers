#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6.0"]
# ///
"""Discover container image manifests and render Docker Buildx Bake JSON."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    import yaml
except ModuleNotFoundError as exc:
    raise SystemExit(
        "PyYAML is required. Run with `uv run scripts/bake.py ...` or `pip install pyyaml`."
    ) from exc

REPO_ROOT = Path(__file__).resolve().parent.parent
IMAGES_ROOT = REPO_ROOT / "images"
GLOBAL_TRIGGER_FILES = {".github/workflows/build.yml", "scripts/bake.py"}
DEFAULT_REGISTRY = "ghcr.io"
DEFAULT_OWNER = "zy9306"
DEFAULT_REPO = "containers"
DEFAULT_SOURCE_URL = "https://github.com/zy9306/containers"
DEFAULT_PLATFORMS = ["linux/amd64", "linux/arm64"]
FINGERPRINT_LABEL = "io.containers.build-fingerprint"

ACCEPT_MANIFESTS = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)


class RegistryError(Exception):
    """Raised when querying an OCI registry fails."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirect)


def _fail(message: str) -> None:
    raise SystemExit(f"error: {message}")


def _warn(message: str) -> None:
    print(f"warning: {message}", file=sys.stderr)


def _as_str_dict(value: Any, field: str, source: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        _fail(f"{source}: '{field}' must be a mapping")
    return {str(k): str(v) for k, v in value.items()}


def _as_str_list(value: Any, field: str, source: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, (str, int, float)) for v in value):
        _fail(f"{source}: '{field}' must be a list of strings")
    return [str(v).strip() for v in value if str(v).strip()]


def _parse_manifest(text: str, source: str) -> dict[str, Any]:
    data = yaml.safe_load(text)
    if not isinstance(data, dict):
        _fail(f"{source}: root must be a mapping")
    image = data.get("image")
    if not isinstance(image, str) or not image.strip():
        _fail(f"{source}: 'image' must be a non-empty string")
    return data


def _load_manifest(path: Path) -> dict[str, Any]:
    if not path.is_file():
        _fail(f"manifest not found: {path}")
    return _parse_manifest(path.read_text(encoding="utf-8"), str(path))


def _normalize_rel_path(path: str) -> str:
    return Path(path).as_posix().lstrip("./")


def _build_static_targets(
    data: dict[str, Any],
    image_dir: Path,
    source_name: str,
    *,
    registry: str,
    owner: str,
    repo: str,
    source_url: str,
    check_dockerfile: bool = True,
) -> list[tuple[str, dict[str, Any], list[str]]]:
    """Validate manifest and return deterministic (name, static_spec, raw_tags) tuples."""
    image = data["image"].strip()
    try:
        context = image_dir.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
    except ValueError:
        context = str(image_dir)

    raw_targets = data.get("targets")
    if not isinstance(raw_targets, list) or not raw_targets:
        _fail(f"{source_name}: 'targets' must be a non-empty list")

    top_dockerfile = str(data.get("dockerfile") or "Dockerfile").strip()
    top_platforms = _as_str_list(data.get("platforms"), "platforms", source_name) or list(DEFAULT_PLATFORMS)
    top_args = _as_str_dict(data.get("args"), "args", source_name)
    top_labels = _as_str_dict(data.get("labels"), "labels", source_name)
    description = str(data.get("description") or "").strip()

    base_labels = {"org.opencontainers.image.source": source_url}
    if description:
        base_labels["org.opencontainers.image.description"] = description

    image_ref = f"{registry}/{owner}/{repo}/{image}"
    seen: set[str] = set()
    built: list[tuple[str, dict[str, Any], list[str]]] = []

    for entry in raw_targets:
        if not isinstance(entry, dict):
            _fail(f"{source_name}: each target must be a mapping")
        name = entry.get("name")
        if not isinstance(name, str) or not name.strip():
            _fail(f"{source_name}: target missing non-empty 'name'")
        name = name.strip()
        if name in seen:
            _fail(f"{source_name}: duplicate target '{name}'")
        seen.add(name)

        raw_tags = _as_str_list(entry.get("tags"), f"targets[{name}].tags", source_name)
        if not raw_tags:
            _fail(f"{source_name}: target '{name}' must define non-empty 'tags'")

        dockerfile = _normalize_rel_path(str(entry.get("dockerfile") or top_dockerfile).strip())
        if check_dockerfile and not (image_dir / dockerfile).is_file():
            _fail(f"{source_name}: dockerfile not found: {image_dir / dockerfile}")

        platforms = (
            _as_str_list(entry.get("platforms"), f"targets[{name}].platforms", source_name)
            or list(top_platforms)
        )
        merged_args = {**top_args, **_as_str_dict(entry.get("args"), f"targets[{name}].args", source_name)}
        merged_labels = {
            **base_labels,
            **top_labels,
            **_as_str_dict(entry.get("labels"), f"targets[{name}].labels", source_name),
        }

        spec: dict[str, Any] = {
            "context": context,
            "dockerfile": dockerfile,
            "platforms": platforms,
            "tags": [f"{image_ref}:{tag}" for tag in raw_tags],
            "labels": merged_labels,
        }
        stage_target = entry.get("target")
        if isinstance(stage_target, str) and stage_target.strip():
            spec["target"] = stage_target.strip()
        if merged_args:
            spec["args"] = merged_args
        built.append((name, spec, raw_tags))

    return built


def _manifest_mirror_enabled(data: dict[str, Any], source: str) -> bool:
    mirror = data.get("mirror", True)
    if not isinstance(mirror, bool):
        _fail(f"{source}: 'mirror' must be a boolean")
    return mirror


def _scan_images() -> list[dict[str, Any]]:
    if not IMAGES_ROOT.is_dir():
        return []
    entries: list[dict[str, Any]] = []
    repo_root = REPO_ROOT.resolve()
    for manifest_path in sorted(IMAGES_ROOT.rglob("image.yml")):
        data = _load_manifest(manifest_path)
        image_dir = manifest_path.parent.resolve()
        rel_dir = image_dir.relative_to(repo_root).as_posix()
        rel_file = manifest_path.resolve().relative_to(repo_root).as_posix()
        name = data["image"].strip()
        static_targets = _build_static_targets(
            data,
            image_dir,
            str(manifest_path),
            registry=DEFAULT_REGISTRY,
            owner=DEFAULT_OWNER,
            repo=DEFAULT_REPO,
            source_url=DEFAULT_SOURCE_URL,
            check_dockerfile=False,
        )
        entries.append(
            {
                "dir": rel_dir,
                "file": rel_file,
                "name": name,
                "cache_scope": name.replace("/", "-"),
                "targets": ",".join(t_name for t_name, _, _ in static_targets),
                "mirror": "true" if _manifest_mirror_enabled(data, str(manifest_path)) else "false",
                "_data": data,
                "_static": static_targets,
            }
        )
    return entries


def _public_entry(item: dict[str, Any], targets: list[str] | None = None) -> dict[str, str]:
    return {
        "dir": item["dir"],
        "file": item["file"],
        "name": item["name"],
        "cache_scope": item["cache_scope"],
        "targets": ",".join(targets) if targets is not None else item["targets"],
        "mirror": item["mirror"],
    }


def _git_show_file(rev: str, rel_path: str) -> str | None:
    if not rev or set(rev) == {"0"}:
        return None
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{rev}:{rel_path}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def _diff_manifest_targets(item: dict[str, Any], base_rev: str | None) -> list[str]:
    new_names = [t_name for t_name, _, _ in item["_static"]]
    if not base_rev:
        return new_names

    old_text = _git_show_file(base_rev, item["file"])
    if old_text is None:
        return new_names
    try:
        old_data = _parse_manifest(old_text, f"{base_rev}:{item['file']}")
        old_static = _build_static_targets(
            old_data,
            REPO_ROOT / item["dir"],
            f"{base_rev}:{item['file']}",
            registry=DEFAULT_REGISTRY,
            owner=DEFAULT_OWNER,
            repo=DEFAULT_REPO,
            source_url=DEFAULT_SOURCE_URL,
            check_dockerfile=False,
        )
    except SystemExit:
        return new_names

    if _manifest_mirror_enabled(old_data, f"{base_rev}:{item['file']}") != _manifest_mirror_enabled(
        item["_data"], item["file"]
    ):
        return new_names

    old_by_name = {t_name: spec for t_name, spec, _ in old_static}
    return [
        t_name
        for t_name, new_spec, _ in item["_static"]
        if t_name not in old_by_name or old_by_name[t_name] != new_spec
    ]


def _select_image_targets(
    item: dict[str, Any], rel_changes: set[str], base_rev: str | None
) -> list[str]:
    static_targets = item["_static"]
    all_names = [t_name for t_name, _, _ in static_targets]
    declared_dockerfiles = {spec["dockerfile"] for _, spec, _ in static_targets}

    # Any non-manifest, non-Dockerfile change inside the image dir could be COPYed by any target.
    if any(p != "image.yml" and p not in declared_dockerfiles for p in rel_changes):
        return all_names

    selected: set[str] = {
        t_name
        for t_name, spec, _ in static_targets
        if spec["dockerfile"] in rel_changes
    }
    if "image.yml" in rel_changes:
        selected.update(_diff_manifest_targets(item, base_rev))

    return [t_name for t_name in all_names if t_name in selected]


def _match_changed_files(
    changed_files: list[str],
    images: list[dict[str, Any]],
    *,
    base_rev: str | None = None,
) -> list[dict[str, str]]:
    normalized = [f.lstrip("./") for f in changed_files if f.strip()]
    if any(f in GLOBAL_TRIGGER_FILES for f in normalized):
        return [_public_entry(item) for item in images]

    # Prefer the longest matching <image_dir>/ prefix so nested images stay isolated.
    ordered = sorted(images, key=lambda item: len(item["dir"]), reverse=True)
    changes_by_dir: dict[str, set[str]] = {}
    for path in normalized:
        for item in ordered:
            prefix = f"{item['dir']}/"
            if path == item["dir"]:
                changes_by_dir.setdefault(item["dir"], set()).add(".")
                break
            if path.startswith(prefix):
                changes_by_dir.setdefault(item["dir"], set()).add(path[len(prefix) :])
                break

    results: list[dict[str, str]] = []
    for item in images:
        rel_changes = changes_by_dir.get(item["dir"])
        if not rel_changes:
            continue
        if "." in rel_changes:
            results.append(_public_entry(item))
            continue
        targets = _select_image_targets(item, rel_changes, base_rev)
        if targets:
            results.append(_public_entry(item, targets))
    return results


def _git_changed_files(base: str, head: str) -> list[str] | None:
    if not base or set(base) == {"0"}:
        return None
    result = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "diff", "--name-only", base, head],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return None
    return [line for line in result.stdout.splitlines() if line.strip()]


def cmd_discover(args: argparse.Namespace) -> int:
    images = _scan_images()
    if args.image:
        requested = args.image.strip().strip("/")
        if requested.startswith("./"):
            requested = requested[2:]
        candidates = [
            item
            for item in images
            if item["name"] == requested
            or item["dir"] == requested
            or item["dir"] == f"images/{requested}"
        ]
        if not candidates:
            _fail(f"image not found: {args.image}")
        selected = [_public_entry(candidates[0])]
    elif args.all:
        selected = [_public_entry(item) for item in images]
    elif args.git_diff is not None:
        base_rev, head_rev = args.git_diff
        changed = _git_changed_files(base_rev, head_rev)
        if changed is None:
            selected = [_public_entry(item) for item in images]
        else:
            selected = _match_changed_files(changed, images, base_rev=base_rev)
    elif args.changed_files is not None:
        selected = _match_changed_files(args.changed_files, images)
    else:
        selected = [_public_entry(item) for item in images]

    print(json.dumps(selected, separators=(",", ":")))
    return 0


def _iter_dockerfile_instructions(text: str) -> list[str]:
    instructions: list[str] = []
    buf: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        if not buf and not stripped:
            continue
        if line.endswith("\\"):
            buf.append(line[:-1])
            continue
        buf.append(line)
        joined = " ".join(part.strip() for part in buf if part.strip())
        if joined:
            instructions.append(joined)
        buf.clear()
    if buf:
        joined = " ".join(part.strip() for part in buf if part.strip())
        if joined:
            instructions.append(joined)
    return instructions


def _expand_build_vars(value: str, variables: dict[str, str]) -> str:
    def replace_braced(match: re.Match[str]) -> str:
        name = match.group(1)
        op = match.group(2)
        default = match.group(3) or ""
        val = variables.get(name)
        if op == ":-":
            return val if val else default
        if op == "-":
            return val if val is not None else default
        return val if val is not None else ""

    expanded = re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)([^}]*))?\}", replace_braced, value)
    return re.sub(
        r"\$([A-Za-z_][A-Za-z0-9_]*)",
        lambda m: variables.get(m.group(1), ""),
        expanded,
    )


def _extract_external_images(dockerfile_path: Path, build_args: dict[str, str]) -> list[str]:
    instructions = _iter_dockerfile_instructions(dockerfile_path.read_text(encoding="utf-8"))
    global_args: dict[str, str] = {}
    seen_from = False
    stages: set[str] = set()
    external: set[str] = set()

    for inst in instructions:
        upper = inst.upper()
        if not seen_from and upper.startswith("ARG "):
            spec = inst[4:].strip()
            if "=" in spec:
                key, val = spec.split("=", 1)
                val = val.strip().strip('"').strip("'")
                global_args[key.strip()] = val
            else:
                global_args.setdefault(spec.strip(), "")
            continue

        if upper.startswith("FROM "):
            seen_from = True
            env_vars = {**global_args, **build_args}
            tokens = inst.split()[1:]
            idx = 0
            while idx < len(tokens) and tokens[idx].startswith("--"):
                idx += 1
            if idx >= len(tokens):
                continue
            ref = _expand_build_vars(tokens[idx], env_vars).strip()
            if ref and ref.lower() != "scratch" and ref.lower() not in stages:
                external.add(ref)
            if idx + 2 < len(tokens) and tokens[idx + 1].upper() == "AS":
                stages.add(tokens[idx + 2].lower())
            continue

        if upper.startswith("COPY "):
            match = re.search(r"--from=([^\s]+)", inst, re.IGNORECASE)
            if match:
                ref = _expand_build_vars(match.group(1), {**global_args, **build_args}).strip()
                if (
                    ref
                    and not ref.isdigit()
                    and ref.lower() != "scratch"
                    and ref.lower() not in stages
                ):
                    external.add(ref)

    return sorted(external)


def _parse_image_ref(ref: str) -> tuple[str, str, str]:
    digest = ""
    name = ref
    if "@" in name:
        name, digest = name.split("@", 1)
    parts = name.split("/")
    if len(parts) == 1 or ("." not in parts[0] and ":" not in parts[0] and parts[0] != "localhost"):
        registry = "registry-1.docker.io"
        repo_path = "/".join(parts) if len(parts) > 1 else f"library/{parts[0]}"
    else:
        registry = "registry-1.docker.io" if parts[0] in {"docker.io", "index.docker.io"} else parts[0]
        repo_path = "/".join(parts[1:])

    last_slash = repo_path.rfind("/")
    colon_idx = repo_path.rfind(":")
    if colon_idx > last_slash:
        repo = repo_path[:colon_idx]
        tag = repo_path[colon_idx + 1 :]
    else:
        repo = repo_path
        tag = "latest"
    return registry, repo, digest or tag


def _fetch_registry_token(auth_header: str, registry: str) -> str:
    params = dict(re.findall(r'(\w+)="([^"]*)"', auth_header))
    realm = params.pop("realm", "")
    if not realm:
        raise RegistryError("missing Bearer realm in WWW-Authenticate header")
    query = urllib.parse.urlencode(params)
    token_url = f"{realm}?{query}" if query else realm

    headers: dict[str, str] = {}
    ghcr_token = os.environ.get("GHCR_TOKEN", "")
    acr_registry = os.environ.get("ACR_REGISTRY", "").strip().lower()
    acr_user = os.environ.get("ACR_USERNAME", "")
    acr_pass = os.environ.get("ACR_PASSWORD", "")
    if registry == "ghcr.io" and ghcr_token:
        creds = base64.b64encode(f"x:{ghcr_token}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {creds}"
    elif acr_registry and registry == acr_registry and acr_user and acr_pass:
        creds = base64.b64encode(f"{acr_user}:{acr_pass}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {creds}"

    req = urllib.request.Request(token_url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RegistryError(f"token exchange failed for {registry}: {exc}") from exc

    token = payload.get("token") or payload.get("access_token")
    if not token:
        raise RegistryError(f"empty token returned for {registry}")
    return str(token)


def _registry_request(
    registry: str,
    url: str,
    *,
    accept: str,
    method: str = "GET",
    token: str | None = None,
    follow_redirects_without_auth: bool = False,
) -> tuple[int, dict[str, str], bytes, str | None]:
    headers = {"Accept": accept}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    def _open(target_url: str, req_headers: dict[str, str], req_method: str) -> tuple[int, dict[str, str], bytes]:
        req = urllib.request.Request(target_url, headers=req_headers, method=req_method)
        try:
            opener = _NO_REDIRECT_OPENER if follow_redirects_without_auth else urllib.request.build_opener()
            with opener.open(req, timeout=15) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            if follow_redirects_without_auth and exc.code in {301, 302, 303, 307, 308}:
                location = exc.headers.get("Location")
                if location:
                    with urllib.request.urlopen(location, timeout=15) as redirected:
                        return redirected.status, dict(redirected.headers), redirected.read()
            raise

    try:
        status, hdrs, body = _open(url, headers, method)
        return status, hdrs, body, token
    except urllib.error.HTTPError as exc:
        if exc.code != 401:
            raise
        auth_header = exc.headers.get("WWW-Authenticate", "")
        if not auth_header:
            raise
        new_token = _fetch_registry_token(auth_header, registry)
        headers["Authorization"] = f"Bearer {new_token}"
        status, hdrs, body = _open(url, headers, method)
        return status, hdrs, body, new_token


def _resolve_upstream_digest(ref: str, cache: dict[str, str]) -> str:
    if ref in cache:
        return cache[ref]
    registry, repo, reference = _parse_image_ref(ref)
    if reference.startswith("sha256:"):
        cache[ref] = reference
        return reference

    url = f"https://{registry}/v2/{repo}/manifests/{reference}"
    try:
        _, hdrs, _, _ = _registry_request(registry, url, accept=ACCEPT_MANIFESTS, method="HEAD")
    except (urllib.error.URLError, TimeoutError, RegistryError) as exc:
        raise RegistryError(f"failed to resolve digest for {ref}: {exc}") from exc

    digest = hdrs.get("Docker-Content-Digest") or hdrs.get("docker-content-digest")
    if not digest:
        raise RegistryError(f"missing Docker-Content-Digest header for {ref}")
    cache[ref] = digest
    return digest


def _fetch_live_fingerprint(image_tag: str, cache: dict[str, str | None]) -> tuple[str | None, str]:
    """Return (fingerprint_or_None, reason) for a published floating image tag."""
    if image_tag in cache:
        cached = cache[image_tag]
        return cached, "cached" if cached else "not found or unlabeled"

    registry, repo, reference = _parse_image_ref(image_tag)
    manifest_url = f"https://{registry}/v2/{repo}/manifests/{reference}"
    try:
        _, _, raw_manifest, token = _registry_request(
            registry, manifest_url, accept=ACCEPT_MANIFESTS, method="GET"
        )
        manifest = json.loads(raw_manifest.decode("utf-8"))
        if "manifests" in manifest:
            child = next(
                (
                    m
                    for m in manifest["manifests"]
                    if m.get("platform", {}).get("architecture") not in {None, "", "unknown"}
                ),
                None,
            )
            if not child:
                cache[image_tag] = None
                return None, "no runnable manifest in index"
            child_url = f"https://{registry}/v2/{repo}/manifests/{child['digest']}"
            _, _, raw_child, token = _registry_request(
                registry, child_url, accept=ACCEPT_MANIFESTS, method="GET", token=token
            )
            manifest = json.loads(raw_child.decode("utf-8"))

        cfg_digest = manifest.get("config", {}).get("digest")
        if not cfg_digest:
            cache[image_tag] = None
            return None, "missing config digest"
        blob_url = f"https://{registry}/v2/{repo}/blobs/{cfg_digest}"
        _, _, raw_cfg, _ = _registry_request(
            registry,
            blob_url,
            accept="application/octet-stream",
            method="GET",
            token=token,
            follow_redirects_without_auth=True,
        )
        labels = json.loads(raw_cfg.decode("utf-8")).get("config", {}).get("Labels") or {}
        fp = labels.get(FINGERPRINT_LABEL)
        cache[image_tag] = fp
        return (fp, "matched") if fp else (None, f"missing {FINGERPRINT_LABEL} label")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            cache[image_tag] = None
            return None, "tag not published yet (404)"
        return None, f"registry HTTP {exc.code}"
    except (urllib.error.URLError, TimeoutError, RegistryError, json.JSONDecodeError) as exc:
        return None, f"registry lookup error: {exc}"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _compute_context_hashes(image_dir: Path, excluded_files: set[str]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for file_path in sorted(image_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(image_dir).as_posix()
        if rel in excluded_files:
            continue
        hashes[rel] = _sha256_file(file_path)
    return hashes


def _compute_target_fingerprint(
    static_spec: dict[str, Any],
    image_dir: Path,
    context_hashes: dict[str, str],
    digest_cache: dict[str, str],
) -> str:
    dockerfile_path = image_dir / static_spec["dockerfile"]
    external_refs = _extract_external_images(dockerfile_path, static_spec.get("args", {}))
    base_digests = {ref: _resolve_upstream_digest(ref, digest_cache) for ref in external_refs}
    payload = {
        "version": 1,
        "spec": static_spec,
        "dockerfile_sha256": _sha256_file(dockerfile_path),
        "context_files_sha256": context_hashes,
        "base_digests": base_digests,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def cmd_render(args: argparse.Namespace) -> int:
    manifest_path = Path(args.image_yml)
    if not manifest_path.is_absolute():
        manifest_path = (REPO_ROOT / manifest_path).resolve()
    data = _load_manifest(manifest_path)

    image = data["image"].strip()
    image_dir = manifest_path.parent
    registry = args.registry.strip()
    owner = args.owner.strip().lower()
    repo = args.repo.strip().lower()
    tag_suffix = args.tag_suffix.strip()
    source_url = args.source_url.strip()
    cache_scope = image.replace("/", "-")
    mirror_enabled = _manifest_mirror_enabled(data, str(manifest_path))
    extra_refs = (
        [
            f"{p.strip().rstrip('/').lower()}/{image.replace('/', '-')}"
            for p in args.extra_prefix
            if p.strip().rstrip("/")
        ]
        if mirror_enabled
        else []
    )

    static_targets = _build_static_targets(
        data,
        image_dir,
        str(manifest_path),
        registry=registry,
        owner=owner,
        repo=repo,
        source_url=source_url,
        check_dockerfile=True,
    )

    if args.targets:
        requested = [t.strip() for t in args.targets.split(",") if t.strip()]
        available = {name for name, _, _ in static_targets}
        missing = [t for t in requested if t not in available]
        if missing:
            _fail(f"{manifest_path}: unknown target(s): {', '.join(missing)}")
        requested_set = set(requested)
        selected_targets = [entry for entry in static_targets if entry[0] in requested_set]
    else:
        selected_targets = static_targets

    use_fingerprint = args.fingerprint or args.skip_unchanged
    context_hashes: dict[str, str] = {}
    if use_fingerprint:
        excluded = {"image.yml"} | {spec["dockerfile"] for _, spec, _ in static_targets}
        context_hashes = _compute_context_hashes(image_dir, excluded)

    digest_cache: dict[str, str] = {}
    live_fp_cache: dict[str, str | None] = {}
    bake_targets: dict[str, dict[str, Any]] = {}
    target_names: list[str] = []

    for name, static_spec, raw_tags in selected_targets:
        fingerprint: str | None = None
        if use_fingerprint:
            try:
                fingerprint = _compute_target_fingerprint(
                    static_spec, image_dir, context_hashes, digest_cache
                )
            except RegistryError as exc:
                _warn(f"{name}: {exc}; keeping target in build")

        if args.skip_unchanged and fingerprint is not None:
            floating_tags = list(static_spec["tags"])
            for extra_ref in extra_refs:
                floating_tags.extend(f"{extra_ref}:{tag}" for tag in raw_tags)
            all_unchanged = True
            reason = ""
            for f_tag in floating_tags:
                live_fp, tag_reason = _fetch_live_fingerprint(f_tag, live_fp_cache)
                if live_fp != fingerprint:
                    all_unchanged = False
                    reason = (
                        f"fingerprint changed for {f_tag}"
                        if live_fp is not None
                        else f"{f_tag}: {tag_reason}"
                    )
                    break
            if all_unchanged:
                print(f"[skip] {name}: unchanged ({fingerprint[:12]})", file=sys.stderr)
                continue
            print(f"[build] {name}: {reason}", file=sys.stderr)

        labels = dict(static_spec["labels"])
        if args.revision.strip():
            labels["org.opencontainers.image.revision"] = args.revision.strip()
        if args.created.strip():
            labels["org.opencontainers.image.created"] = args.created.strip()
        if fingerprint is not None:
            labels[FINGERPRINT_LABEL] = fingerprint

        image_refs = [f"{registry}/{owner}/{repo}/{image}", *extra_refs]
        tags: list[str] = []
        for ref in image_refs:
            for tag in raw_tags:
                tags.append(f"{ref}:{tag}")
                if tag_suffix:
                    tags.append(f"{ref}:{tag}-{tag_suffix}")

        spec: dict[str, Any] = {
            "context": static_spec["context"],
            "dockerfile": static_spec["dockerfile"],
            "platforms": static_spec["platforms"],
            "tags": tags,
            "labels": labels,
        }
        if "target" in static_spec:
            spec["target"] = static_spec["target"]
        if "args" in static_spec:
            spec["args"] = static_spec["args"]
        if args.gha_cache_from:
            spec["cache-from"] = [f"type=gha,scope={cache_scope}-{name}"]
        if args.gha_cache_to:
            spec["cache-to"] = [f"type=gha,mode=max,scope={cache_scope}-{name}"]

        bake_targets[name] = spec
        target_names.append(name)

    payload = {
        "group": {"default": {"targets": target_names}},
        "target": bake_targets,
    }
    rendered = json.dumps(payload, indent=2) + "\n"
    if args.output == "-":
        sys.stdout.write(rendered)
    else:
        Path(args.output).write_text(rendered, encoding="utf-8")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Container Bake manifest helper")
    sub = parser.add_subparsers(dest="command", required=True)

    discover_p = sub.add_parser("discover", help="Discover image manifests")
    group = discover_p.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="Return all images")
    group.add_argument("--image", help="Select a single image by name or directory")
    group.add_argument("--changed-files", nargs="*", help="Filter images by changed paths")
    group.add_argument("--git-diff", nargs=2, metavar=("BASE", "HEAD"), help="Filter images by git diff")

    render_p = sub.add_parser("render", help="Render an image.yml to Buildx Bake JSON")
    render_p.add_argument("image_yml", help="Path to image.yml")
    render_p.add_argument("-o", "--output", default="-", help="Output path ('-' for stdout)")
    render_p.add_argument("--targets", default="", help="Comma-separated target names to render")
    render_p.add_argument("--registry", default=os.environ.get("REGISTRY", DEFAULT_REGISTRY))
    render_p.add_argument("--owner", default=os.environ.get("OWNER", DEFAULT_OWNER))
    render_p.add_argument("--repo", default=os.environ.get("REPO", DEFAULT_REPO))
    render_p.add_argument("--tag-suffix", default=os.environ.get("TAG_SUFFIX", ""))
    render_p.add_argument(
        "--source-url",
        default=os.environ.get("SOURCE_URL", DEFAULT_SOURCE_URL),
    )
    render_p.add_argument("--revision", default=os.environ.get("REVISION", ""))
    render_p.add_argument("--created", default=os.environ.get("CREATED", ""))
    render_p.add_argument("--gha-cache-from", action="store_true")
    render_p.add_argument("--gha-cache-to", action="store_true")
    render_p.add_argument(
        "--extra-prefix",
        action="append",
        default=[],
        help="Additional <registry>/<namespace> prefix to push the same image tags",
    )
    render_p.add_argument("--fingerprint", action="store_true", help="Compute and attach build fingerprint")
    render_p.add_argument(
        "--skip-unchanged",
        action="store_true",
        help="Omit targets whose live floating tags already match the computed build fingerprint",
    )
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "discover":
        return cmd_discover(args)
    if args.command == "render":
        return cmd_render(args)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
