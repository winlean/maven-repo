#!/usr/bin/env python3
"""Helper for maintaining the shared static Maven repository (merge, delete, index)."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import html
import re
import shutil
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

CHECKSUM_ALGOS = ("md5", "sha1", "sha256", "sha512")


def version_sort_key(ver: str) -> tuple:
    """Order Maven versions so prereleases and SNAPSHOT sort before final releases."""
    is_snapshot = ver.endswith("-SNAPSHOT")
    core_and_qual = ver[:-9] if is_snapshot else ver
    parts = core_and_qual.split("-", 1)
    core_nums = tuple(int(x) if x.isdigit() else 0 for x in re.split(r"[._]", parts[0]))
    if len(parts) == 1:
        qual_rank = (2 if not is_snapshot else 0, ())
    else:
        qual = parts[1].lower()
        qual_tokens = tuple((0, int(t)) if t.isdigit() else (1, t) for t in re.split(r"([0-9]+)", qual) if t)
        qual_rank = (1 if not is_snapshot else 0, qual_tokens)
    return (core_nums, qual_rank, ver)


def artifact_dir(repo_dir: Path, group_id: str, artifact_id: str) -> Path:
    return repo_dir.joinpath(*group_id.split("."), artifact_id)


def write_checksums(file_path: Path) -> None:
    data = file_path.read_bytes()
    for algo in CHECKSUM_ALGOS:
        digest = getattr(hashlib, algo)(data).hexdigest()
        file_path.with_name(f"{file_path.name}.{algo}").write_text(digest, encoding="utf-8")


def remove_with_checksums(file_path: Path) -> None:
    if file_path.exists():
        file_path.unlink()
    for algo in CHECKSUM_ALGOS:
        cs = file_path.with_name(f"{file_path.name}.{algo}")
        if cs.exists():
            cs.unlink()


def prune_empty_parents(path: Path, stop_at: Path) -> None:
    current = path
    while current != stop_at and current.exists():
        if any(current.iterdir()):
            break
        current.rmdir()
        current = current.parent


def ensure_checksums_in_dir(target_dir: Path) -> None:
    for item in target_dir.rglob("*"):
        if not item.is_file():
            continue
        if any(item.name.endswith(f".{algo}") for algo in CHECKSUM_ALGOS):
            continue
        for algo in CHECKSUM_ALGOS:
            cs = item.with_name(f"{item.name}.{algo}")
            if not cs.exists():
                digest = getattr(hashlib, algo)(item.read_bytes()).hexdigest()
                cs.write_text(digest, encoding="utf-8")


def rebuild_artifact_metadata(art_dir: Path, group_id: str, artifact_id: str) -> None:
    metadata_path = art_dir / "maven-metadata.xml"
    remaining_versions = sorted(
        (p.name for p in art_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
        key=version_sort_key,
    )

    if not remaining_versions:
        remove_with_checksums(metadata_path)
        return

    root = ET.Element("metadata")
    ET.SubElement(root, "groupId").text = group_id
    ET.SubElement(root, "artifactId").text = artifact_id
    versioning = ET.SubElement(root, "versioning")
    ET.SubElement(versioning, "latest").text = remaining_versions[-1]
    non_snapshots = [v for v in remaining_versions if not v.endswith("-SNAPSHOT")]
    if non_snapshots:
        ET.SubElement(versioning, "release").text = non_snapshots[-1]
    versions_el = ET.SubElement(versioning, "versions")
    for ver in remaining_versions:
        ET.SubElement(versions_el, "version").text = ver
    ET.SubElement(versioning, "lastUpdated").text = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    ET.indent(root, space="  ")
    metadata_path.write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode") + "\n",
        encoding="utf-8",
    )
    write_checksums(metadata_path)


def discover_coordinates(repo_dir: Path) -> list[tuple[str, str]]:
    if not repo_dir.exists():
        return []
    found: set[tuple[str, str]] = set()
    for pom_or_module in list(repo_dir.rglob("*.pom")) + list(repo_dir.rglob("*.module")):
        # Layout: <repo>/<group/path>/<artifact>/<version>/<file>
        ver_dir = pom_or_module.parent
        art_dir = ver_dir.parent
        if art_dir == repo_dir or art_dir.parent == repo_dir:
            continue
        rel = art_dir.relative_to(repo_dir)
        parts = rel.parts
        if len(parts) < 2:
            continue
        group_id = ".".join(parts[:-1])
        artifact_id = parts[-1]
        found.add((group_id, artifact_id))
    return sorted(found)


def resolve_targets(repo_dir: Path, artifact_arg: str) -> list[tuple[str, str]]:
    all_coords = discover_coordinates(repo_dir)
    if artifact_arg == "all":
        return all_coords
    if ":" not in artifact_arg:
        raise ValueError(f"Expected 'all' or 'groupId:artifactPattern', got: {artifact_arg}")
    group_pattern, art_pattern = artifact_arg.split(":", 1)
    group_pattern = group_pattern.strip()
    art_pattern = art_pattern.strip()
    matched = [
        (g, a)
        for g, a in all_coords
        if fnmatch.fnmatchcase(g, group_pattern) and fnmatch.fnmatchcase(a, art_pattern)
    ]
    if matched:
        return matched
    if "*" not in group_pattern and "?" not in group_pattern and "*" not in art_pattern and "?" not in art_pattern:
        return [(group_pattern, art_pattern)]
    return []


def cmd_merge(staging_dir: Path, repo_dir: Path, clean_snapshot: bool, overwrite_release: bool) -> None:
    if not staging_dir.exists():
        raise FileNotFoundError(f"Staging directory does not exist: {staging_dir}")
    coords = discover_coordinates(staging_dir)
    if not coords:
        raise RuntimeError(f"No Maven artifacts found in staging directory: {staging_dir}")

    repo_dir.mkdir(parents=True, exist_ok=True)
    merged_count = 0
    for group_id, artifact_id in coords:
        src_art_dir = artifact_dir(staging_dir, group_id, artifact_id)
        dst_art_dir = artifact_dir(repo_dir, group_id, artifact_id)
        dst_art_dir.mkdir(parents=True, exist_ok=True)

        for ver_dir in sorted(p for p in src_art_dir.iterdir() if p.is_dir() and not p.name.startswith(".")):
            version = ver_dir.name
            dst_ver_dir = dst_art_dir / version
            if dst_ver_dir.exists():
                if version.endswith("-SNAPSHOT"):
                    if clean_snapshot:
                        shutil.rmtree(dst_ver_dir)
                elif not overwrite_release:
                    raise RuntimeError(
                        f"Refusing to overwrite existing release {group_id}:{artifact_id}:{version}"
                    )
                else:
                    shutil.rmtree(dst_ver_dir)

            shutil.copytree(ver_dir, dst_ver_dir, dirs_exist_ok=True)
            ensure_checksums_in_dir(dst_ver_dir)
            merged_count += 1
            print(f"Merged {group_id}:{artifact_id}:{version}")

        rebuild_artifact_metadata(dst_art_dir, group_id, artifact_id)

    print(f"Merged {merged_count} version directories across {len(coords)} coordinates.")


def cmd_delete_version(repo_dir: Path, version: str, artifact_arg: str) -> None:
    deleted_any = False
    for group_id, artifact_id in resolve_targets(repo_dir, artifact_arg):
        art_dir = artifact_dir(repo_dir, group_id, artifact_id)
        ver_dir = art_dir / version
        if ver_dir.exists():
            shutil.rmtree(ver_dir)
            print(f"Deleted {group_id}:{artifact_id}:{version}")
            deleted_any = True
            rebuild_artifact_metadata(art_dir, group_id, artifact_id)
            prune_empty_parents(art_dir, repo_dir)
    if not deleted_any:
        print(f"No matching version directory found for '{version}' ({artifact_arg}).")


def cmd_generate_index(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / ".nojekyll").write_text("", encoding="utf-8")

    rows: list[str] = []
    for group_id, artifact_id in discover_coordinates(repo_dir):
        art_dir = artifact_dir(repo_dir, group_id, artifact_id)
        if not art_dir.exists():
            continue
        versions = sorted(
            (p.name for p in art_dir.iterdir() if p.is_dir() and not p.name.startswith(".")),
            key=version_sort_key,
        )
        if not versions:
            continue
        ver_links = ", ".join(
            f'<a href="{html.escape(group_id.replace(".", "/"))}/{html.escape(artifact_id)}/{html.escape(v)}/">{html.escape(v)}</a>'
            for v in versions
        )
        rows.append(f"<li><code>{html.escape(group_id)}:{html.escape(artifact_id)}</code>: {ver_links}</li>")

    body = "\n      ".join(rows) if rows else "<li>No artifacts published yet.</li>"
    index_html = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <title>winlean Maven Repository</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; max-width: 960px; margin: 40px auto; padding: 0 16px; line-height: 1.6; }}
    code {{ background: #f4f4f5; padding: 2px 6px; border-radius: 4px; }}
  </style>
</head>
<body>
  <h1>winlean Static Maven Repository</h1>
  <p>URL: <code>https://winlean.github.io/maven-repo</code></p>
  <ul>
      {body}
  </ul>
</body>
</html>
"""
    (repo_dir / "index.html").write_text(index_html, encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Manage static Maven repository")
    sub = parser.add_subparsers(dest="command", required=True)

    p_merge = sub.add_parser("merge", help="Merge staged Maven artifacts into repo-dir")
    p_merge.add_argument("--staging", type=Path, required=True)
    p_merge.add_argument("--repo-dir", type=Path, required=True)
    p_merge.add_argument("--clean-snapshot", action="store_true", default=False)
    p_merge.add_argument("--overwrite-release", action="store_true", default=False)

    p_del = sub.add_parser("delete", help="Delete a specific version and update maven-metadata.xml")
    p_del.add_argument("--repo-dir", type=Path, required=True)
    p_del.add_argument("--version", required=True)
    p_del.add_argument("--artifact", default="all", help="'all', 'groupId:artifactId', or 'groupId:prefix*'")

    p_idx = sub.add_parser("index", help="Generate .nojekyll and index.html")
    p_idx.add_argument("--repo-dir", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "merge":
        cmd_merge(args.staging, args.repo_dir, args.clean_snapshot, args.overwrite_release)
    elif args.command == "delete":
        cmd_delete_version(args.repo_dir, args.version, args.artifact)
    elif args.command == "index":
        cmd_generate_index(args.repo_dir)


if __name__ == "__main__":
    main()
