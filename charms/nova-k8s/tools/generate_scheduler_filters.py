#!/usr/bin/env python3
# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Generate available Nova scheduler filters from the charm's rock image.

The rock image referenced by charmcraft.yaml is inspected at build time so the
filter list matches the Nova payload shipped by this charm branch.
"""

from __future__ import (
    annotations,
)

import argparse
import ast
import json
import os
import pathlib
import re
import subprocess
import tarfile
import tempfile

SCHEDULER_CONTAINER = "nova-scheduler"
FILTERS_MARKER = "/nova/scheduler/filters/"
DEFAULT_OUTPUT = (
    pathlib.Path(__file__).resolve().parents[1]
    / "src"
    / "nova_scheduler_filters.json"
)


def _charmcraft_entries(
    content: str, section: str
) -> dict[str, dict[str, str]]:
    """Parse simple two-level entries under a top-level section."""
    entries: dict[str, dict[str, str]] = {}
    in_section = False
    current = None
    for line in content.splitlines():
        if line.rstrip() == f"{section}:":
            in_section = True
            continue
        if not in_section:
            continue
        if line and not line.startswith(" "):
            break
        key_match = re.match(r"^  ([A-Za-z0-9_-]+):\s*$", line)
        if key_match:
            current = key_match.group(1)
            entries[current] = {}
            continue
        field_match = re.match(r"^    ([A-Za-z0-9_-]+):\s*(.*)$", line)
        if current and field_match:
            entries[current][field_match.group(1)] = field_match.group(
                2
            ).strip()
    return entries


def _rock_image() -> str:
    """Resolve the nova-scheduler rock image from charmcraft.yaml."""
    default_dir = pathlib.Path(__file__).resolve().parents[1]
    project_dir = pathlib.Path(
        os.environ.get("CRAFT_PROJECT_DIR", default_dir)
    )
    charmcraft = project_dir / "charmcraft.yaml"
    content = charmcraft.read_text()
    containers = _charmcraft_entries(content, "containers")
    resources = _charmcraft_entries(content, "resources")

    resource = containers.get(SCHEDULER_CONTAINER, {}).get("resource")
    image = (
        resources.get(resource, {}).get("upstream-source")
        if resource
        else None
    )
    if not image:
        images = {
            entry.get("upstream-source")
            for entry in resources.values()
            if entry.get("upstream-source")
        }
        if len(images) == 1:
            image = images.pop()
    if not image:
        raise RuntimeError(
            f"Could not resolve {SCHEDULER_CONTAINER} rock image from "
            f"resources in {charmcraft}"
        )
    return image


def _blob_path(root: pathlib.Path, digest: str) -> pathlib.Path:
    """Return the path of an OCI layout blob."""
    algorithm, value = digest.split(":", 1)
    return root / "blobs" / algorithm / value


def _oci_manifest(root: pathlib.Path) -> dict:
    """Read the single manifest from an OCI layout."""
    index = json.loads((root / "index.json").read_text())
    manifests = index.get("manifests", [])
    if len(manifests) != 1:
        raise RuntimeError(
            f"Expected one manifest in OCI layout, found {len(manifests)}"
        )
    manifest_path = _blob_path(root, manifests[0]["digest"])
    return json.loads(manifest_path.read_text())


def _normalise_member(name: str) -> str:
    """Normalise a tar member name."""
    while name.startswith("./"):
        name = name[2:]
    return name.lstrip("/")


def _apply_whiteout(files: dict[str, str], parent: str, filename: str) -> bool:
    """Apply an OCI whiteout member and return whether it was handled."""
    if filename == ".wh..wh..opq":
        for key in list(files):
            if key.startswith(parent + "/"):
                del files[key]
        return True
    if filename.startswith(".wh."):
        files.pop(f"{parent}/{filename[4:]}", None)
        return True
    return False


def _record_member(
    files: dict[str, str], archive: tarfile.TarFile, member: tarfile.TarInfo
) -> None:
    """Record a filter source file or apply its whiteout."""
    name = _normalise_member(member.name)
    if FILTERS_MARKER not in name:
        return
    parent, _, filename = name.rpartition("/")
    if _apply_whiteout(files, parent, filename):
        return
    if not member.isfile():
        return
    relative = name.split(FILTERS_MARKER, 1)[1]
    if "/" in relative or not filename.endswith(".py"):
        return
    extracted = archive.extractfile(member)
    if extracted is not None:
        files[name] = extracted.read().decode()


def _extract_filter_sources(root: pathlib.Path) -> list[str]:
    """Extract Nova scheduler filter Python sources from OCI layers."""
    manifest = _oci_manifest(root)
    files: dict[str, str] = {}
    for layer in manifest.get("layers", []):
        layer_path = _blob_path(root, layer["digest"])
        with tarfile.open(layer_path, "r:*") as archive:
            for member in archive:
                _record_member(files, archive, member)

    if not files:
        raise RuntimeError(
            f"No Nova scheduler filters found in {FILTERS_MARKER}"
        )
    directories = {name.rsplit("/", 1)[0] for name in files}
    if len(directories) != 1:
        raise RuntimeError(
            f"Found filters in multiple directories: " f"{sorted(directories)}"
        )
    return [files[name] for name in sorted(files)]


def _filter_sources_from_rock(image: str) -> list[str]:
    """Pull the rock image and extract filter sources from it."""
    with tempfile.TemporaryDirectory(prefix="nova-rock-") as tmp:
        oci_dir = pathlib.Path(tmp) / "oci"
        oci_dir.mkdir()
        subprocess.run(
            [
                "skopeo",
                "copy",
                "--quiet",
                f"docker://{image}",
                f"oci:{oci_dir}",
            ],
            check=True,
        )
        return _extract_filter_sources(oci_dir)


def _base_name(node: ast.expr) -> str:
    """Return the class name from a class base expression."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ast.unparse(node)


def _filter_names(sources: list[str]) -> tuple[str, ...]:
    """Extract scheduler filter class names from Nova filter modules."""
    classes: dict[str, list[str]] = {}
    for source in sources:
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                classes[node.name] = [_base_name(base) for base in node.bases]

    filter_classes = {"BaseHostFilter"}
    changed = True
    while changed:
        changed = False
        for name, bases in classes.items():
            if name in filter_classes:
                continue
            if any(base in filter_classes for base in bases):
                filter_classes.add(name)
                changed = True

    names = sorted(
        name
        for name in filter_classes
        if name != "BaseHostFilter" and not name.startswith("_")
    )
    if not names:
        raise RuntimeError("No Nova scheduler filters found")
    return tuple(names)


def _render(image: str, filters: tuple[str, ...]) -> str:
    """Render the generated JSON data file."""
    payload = {
        "source": image,
        "filters": list(filters),
    }
    return json.dumps(payload, indent=2) + "\n"


def main() -> int:
    """Generate the Nova scheduler filter module."""
    parser = argparse.ArgumentParser(
        description="Generate Nova scheduler filters from the rock image."
    )
    parser.add_argument(
        "--image",
        help="Rock image reference (defaults to charmcraft.yaml)",
    )
    parser.add_argument(
        "--oci-dir",
        type=pathlib.Path,
        help="Use an existing OCI layout instead of pulling the image",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=DEFAULT_OUTPUT,
        help="Output data path",
    )
    args = parser.parse_args()

    if args.oci_dir:
        image = args.image or str(args.oci_dir)
        sources = _extract_filter_sources(args.oci_dir)
    else:
        image = args.image or _rock_image()
        sources = _filter_sources_from_rock(image)
    filters = _filter_names(sources)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(_render(image, filters))
    print(
        f"Generated {len(filters)} scheduler filters from {image} "
        f"-> {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
