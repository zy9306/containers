#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11"
# dependencies = ["PyYAML>=6.0"]
# ///
"""Discover and sync upstream container images to a mirror registry."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
from pathlib import Path
from typing import Any

try:
    import yaml
except ModuleNotFoundError as exc:
    raise SystemExit(
        "PyYAML is required. Run with `uv run scripts/mirror.py ...` or `pip install pyyaml`."
    ) from exc

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import bake  # noqa: E402

REPO_ROOT = bake.REPO_ROOT
DEFAULT_MIRRORS_FILE = REPO_ROOT / "mirrors.yml"
DEFAULT_PLATFORMS = ["linux/amd64", "linux/arm64"]
GLOBAL_TRIGGER_FILES = {
    ".github/workflows/mirror.yml",
    "scripts/mirror.py",
    "scripts/bake.py",
}


def _fail(message: str) -> None:
    raise SystemExit(f"error: {message}")


def _cli_registry(registry: str) -> str:
    return "docker.io" if registry == "registry-1.docker.io" else registry


def _normalize_platform(platform: str) -> str:
    parts = [p.strip().lower() for p in platform.strip().split("/") if p.strip()]
    if len(parts) == 3 and parts[0] == "linux" and parts[1] == "arm64" and parts[2] == "v8":
        return "linux/arm64"
    return "/".join(parts)


def _format_platform(platform_obj: dict[str, Any]) -> str:
    os_name = str(platform_obj.get("os") or "").strip().lower()
    arch = str(platform_obj.get("architecture") or "").strip().lower()
    variant = str(platform_obj.get("variant") or "").strip().lower()
    if not os_name or not arch:
        return ""
    raw = f"{os_name}/{arch}/{variant}" if variant else f"{os_name}/{arch}"
    return _normalize_platform(raw)


def _self_built_image_names() -> set[str]:
    return {item["name"].split("/")[0] for item in bake._scan_images()}


def _derive_target(source: str, explicit_target: str | None) -> str:
    if explicit_target is not None:
        target = explicit_target.strip()
        if not target or "/" in target or ":" not in target:
            _fail(f"target '{target}' must be '<repo>:<tag>' without '/'")
        repo_part, tag_part = target.split(":", 1)
        if not repo_part or not tag_part:
            _fail(f"target '{target}' must have non-empty repo and tag")
        return target

    if "@" in source:
        _fail(f"source '{source}' uses a digest; please specify an explicit 'target: <repo>:<tag>'")
    _, repo_path, tag = bake._parse_image_ref(source)
    last_slash = source.rfind("/")
    colon_idx = source.rfind(":")
    if colon_idx <= last_slash:
        _fail(f"source '{source}' must specify an explicit tag (e.g. '{source}:<tag>')")
    repo_name = repo_path.rsplit("/", 1)[-1]
    return f"{repo_name}:{tag}"


def _normalize_entry(
    raw: Any,
    default_platforms: list[str],
    self_built: set[str],
    source_name: str,
) -> dict[str, str]:
    if isinstance(raw, str):
        source = raw.strip()
        explicit_target = None
        platforms = list(default_platforms)
    elif isinstance(raw, dict):
        src_val = raw.get("source")
        if not isinstance(src_val, str) or not src_val.strip():
            _fail(f"{source_name}: mapping entry requires non-empty 'source'")
        source = src_val.strip()
        tgt_val = raw.get("target")
        explicit_target = str(tgt_val).strip() if tgt_val is not None else None
        raw_platforms = bake._as_str_list(raw.get("platforms"), "platforms", source_name)
        platforms = raw_platforms or list(default_platforms)
    else:
        _fail(f"{source_name}: each entry in 'images' must be a string or mapping")

    if not source:
        _fail(f"{source_name}: empty image source")

    target = _derive_target(source, explicit_target)
    target_repo = target.split(":", 1)[0]
    if target_repo in self_built:
        _fail(
            f"{source_name}: mirror target '{target_repo}' collides with self-built image in images/; "
            "use an explicit 'target' name"
        )

    norm_platforms = []
    for p in platforms:
        norm = _normalize_platform(p)
        if norm and norm not in norm_platforms:
            norm_platforms.append(norm)
    if not norm_platforms:
        _fail(f"{source_name}: empty platforms for '{source}'")

    return {
        "source": source,
        "target": target,
        "name": target,
        "platforms": ",".join(norm_platforms),
    }


def _parse_mirrors(text: str, source_name: str, self_built: set[str]) -> list[dict[str, str]]:
    data = yaml.safe_load(text)
    if data is None:
        return []
    if not isinstance(data, dict):
        _fail(f"{source_name}: root must be a mapping")

    default_platforms = (
        bake._as_str_list(data.get("platforms"), "platforms", source_name) or list(DEFAULT_PLATFORMS)
    )
    raw_images = data.get("images")
    if raw_images is None:
        return []
    if not isinstance(raw_images, list):
        _fail(f"{source_name}: 'images' must be a list")

    entries: list[dict[str, str]] = []
    seen_targets: set[str] = set()
    for raw in raw_images:
        entry = _normalize_entry(raw, default_platforms, self_built, source_name)
        if entry["target"] in seen_targets:
            _fail(f"{source_name}: duplicate target '{entry['target']}'")
        seen_targets.add(entry["target"])
        entries.append(entry)
    return entries


def _load_mirrors(path: Path, self_built: set[str]) -> list[dict[str, str]]:
    if not path.is_file():
        _fail(f"mirrors manifest not found: {path}")
    return _parse_mirrors(path.read_text(encoding="utf-8"), str(path), self_built)


def cmd_discover(args: argparse.Namespace) -> int:
    self_built = _self_built_image_names()
    mirrors_path = Path(args.file)
    if not mirrors_path.is_absolute():
        mirrors_path = (REPO_ROOT / mirrors_path).resolve()

    if args.validate:
        _load_mirrors(mirrors_path, self_built)
        return 0

    if args.source:
        platforms = [p.strip() for p in args.platforms.split(",") if p.strip()] or list(DEFAULT_PLATFORMS)
        raw: dict[str, Any] = {"source": args.source, "platforms": platforms}
        if args.target:
            raw["target"] = args.target
        selected = [_normalize_entry(raw, DEFAULT_PLATFORMS, self_built, "--source")]
    else:
        entries = _load_mirrors(mirrors_path, self_built)
        if args.all or args.git_diff is None:
            selected = entries
        else:
            base_rev, head_rev = args.git_diff
            changed = bake._git_changed_files(base_rev, head_rev)
            if changed is None:
                selected = entries
            else:
                normalized = {f.lstrip("./") for f in changed}
                rel_mirrors = mirrors_path.resolve().relative_to(REPO_ROOT.resolve()).as_posix()
                if normalized & GLOBAL_TRIGGER_FILES:
                    selected = entries
                elif rel_mirrors in normalized:
                    old_text = bake._git_show_file(base_rev, rel_mirrors)
                    if old_text is None:
                        selected = entries
                    else:
                        try:
                            old_entries = _parse_mirrors(old_text, f"{base_rev}:{rel_mirrors}", self_built)
                        except SystemExit:
                            selected = entries
                        else:
                            old_by_target = {e["target"]: e for e in old_entries}
                            selected = [
                                e for e in entries if e["target"] not in old_by_target or old_by_target[e["target"]] != e
                            ]
                else:
                    selected = []

    print(json.dumps(selected, separators=(",", ":")))
    return 0


def _index_platform_digests(manifest: dict[str, Any]) -> dict[str, str]:
    result: dict[str, str] = {}
    for item in manifest.get("manifests", []):
        platform = item.get("platform") or {}
        arch = str(platform.get("architecture") or "").strip().lower()
        annotations = item.get("annotations") or {}
        if arch in {"", "unknown"} or annotations.get("vnd.docker.reference.type") == "attestation-manifest":
            continue
        norm = _format_platform(platform)
        digest = item.get("digest")
        if norm and digest and norm not in result:
            result[norm] = str(digest)
    return result


def _fetch_manifest(image_ref: str) -> tuple[dict[str, Any], str]:
    registry, repo, reference = bake._parse_image_ref(image_ref)
    url = f"https://{registry}/v2/{repo}/manifests/{reference}"
    _, hdrs, raw_body, _ = bake._registry_request(
        registry, url, accept=bake.ACCEPT_MANIFESTS, method="GET"
    )
    digest = hdrs.get("Docker-Content-Digest") or hdrs.get("docker-content-digest") or ""
    return json.loads(raw_body.decode("utf-8")), digest


def _fetch_destination_state(dst_ref: str) -> tuple[bool, dict[str, str] | str | None]:
    """Return (is_index, {platform: digest} | single_digest | None)."""
    try:
        manifest, digest = _fetch_manifest(dst_ref)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False, None
        raise
    if "manifests" in manifest:
        return True, _index_platform_digests(manifest)
    return False, digest


def _run_regctl(cmd: list[str]) -> None:
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        _fail(f"command failed ({result.returncode}): {' '.join(cmd)}")


def cmd_sync(args: argparse.Namespace) -> int:
    registry = args.registry.strip().rstrip("/").lower()
    namespace = args.namespace.strip().strip("/").lower()
    if not registry or not namespace:
        _fail("--registry / ACR_REGISTRY and --namespace / ACR_NAMESPACE are required")

    self_built = _self_built_image_names()
    requested_platforms = [
        _normalize_platform(p) for p in args.platforms.split(",") if p.strip()
    ] or list(DEFAULT_PLATFORMS)
    entry = _normalize_entry(
        {"source": args.source, "target": args.target or None, "platforms": requested_platforms},
        DEFAULT_PLATFORMS,
        self_built,
        "sync",
    )

    src_ref = entry["source"]
    dst_ref = f"{registry}/{namespace}/{entry['target']}"
    src_reg, src_repo, _ = bake._parse_image_ref(src_ref)
    src_base = f"{_cli_registry(src_reg)}/{src_repo}"
    dst_base = f"{registry}/{namespace}/{entry['target'].split(':', 1)[0]}"

    src_manifest, src_digest = _fetch_manifest(src_ref)

    if "manifests" in src_manifest:
        available = _index_platform_digests(src_manifest)
        wanted: dict[str, str] = {}
        for plat in requested_platforms:
            if plat in available:
                wanted[plat] = available[plat]
        if not wanted:
            avail_list = ", ".join(sorted(available)) or "(none)"
            _fail(
                f"{src_ref}: none of requested platforms [{', '.join(requested_platforms)}] "
                f"found; available: {avail_list}"
            )

        if not args.force and not args.dry_run:
            try:
                is_idx, dst_state = _fetch_destination_state(dst_ref)
                if len(wanted) > 1 and is_idx and dst_state == wanted:
                    print(f"[skip] {dst_ref}: already up to date ({', '.join(wanted)})")
                    return 0
                if len(wanted) == 1 and not is_idx and dst_state == next(iter(wanted.values())):
                    print(f"[skip] {dst_ref}: already up to date ({next(iter(wanted))})")
                    return 0
            except (urllib.error.URLError, TimeoutError, bake.RegistryError) as exc:
                print(f"warning: destination check failed for {dst_ref}: {exc}", file=sys.stderr)

        if args.dry_run:
            print(f"[dry-run] {src_ref} -> {dst_ref} (platforms={','.join(wanted)})")
            return 0

        dst_digests: list[str] = []
        for plat, digest in wanted.items():
            src_plat_ref = f"{src_base}@{digest}"
            if len(wanted) == 1:
                print(f"[copy] {src_plat_ref} -> {dst_ref} ({plat})")
                _run_regctl(["regctl", "image", "copy", src_plat_ref, dst_ref])
                return 0
            dst_plat_ref = f"{dst_base}@{digest}"
            print(f"[copy] {src_plat_ref} -> {dst_plat_ref} ({plat})")
            _run_regctl(["regctl", "image", "copy", src_plat_ref, dst_plat_ref])
            dst_digests.append(dst_plat_ref)

        print(f"[index] {dst_ref} ({', '.join(wanted)})")
        cmd = ["regctl", "index", "create", dst_ref]
        for ref in dst_digests:
            cmd.extend(["--ref", ref])
        _run_regctl(cmd)
        return 0

    # Single-arch manifest
    if not args.force and not args.dry_run:
        try:
            is_idx, dst_state = _fetch_destination_state(dst_ref)
            if not is_idx and dst_state and src_digest and dst_state == src_digest:
                print(f"[skip] {dst_ref}: already up to date ({src_digest[:19]})")
                return 0
        except (urllib.error.URLError, TimeoutError, bake.RegistryError) as exc:
            print(f"warning: destination check failed for {dst_ref}: {exc}", file=sys.stderr)

    if args.dry_run:
        print(f"[dry-run] {src_ref} -> {dst_ref} (single-arch)")
        return 0

    print(f"[copy] {src_ref} -> {dst_ref}")
    _run_regctl(["regctl", "image", "copy", src_ref, dst_ref])
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Upstream container image mirror helper")
    sub = parser.add_subparsers(dest="command", required=True)

    discover_p = sub.add_parser("discover", help="Discover images to mirror")
    discover_p.add_argument("--file", default=str(DEFAULT_MIRRORS_FILE), help="Path to mirrors.yml")
    group = discover_p.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="Return all images in mirrors.yml")
    group.add_argument("--validate", action="store_true", help="Validate mirrors.yml")
    group.add_argument("--source", help="Ad-hoc source image")
    group.add_argument("--git-diff", nargs=2, metavar=("BASE", "HEAD"), help="Filter by git diff")
    discover_p.add_argument("--target", default="", help="Optional <repo>:<tag> for --source")
    discover_p.add_argument("--platforms", default="", help="Comma-separated platforms for --source")

    sync_p = sub.add_parser("sync", help="Sync one upstream image to target registry")
    sync_p.add_argument("--source", required=True, help="Upstream image reference")
    sync_p.add_argument("--target", default="", help="Target <repo>:<tag>")
    sync_p.add_argument("--platforms", default=",".join(DEFAULT_PLATFORMS), help="Platforms to mirror")
    sync_p.add_argument("--registry", default=os.environ.get("ACR_REGISTRY", ""))
    sync_p.add_argument("--namespace", default=os.environ.get("ACR_NAMESPACE", ""))
    sync_p.add_argument("--force", action="store_true", help="Copy even if destination matches")
    sync_p.add_argument("--dry-run", action="store_true", help="Inspect upstream without copying")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.command == "discover":
        return cmd_discover(args)
    if args.command == "sync":
        return cmd_sync(args)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
