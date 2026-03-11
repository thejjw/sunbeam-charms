# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the Nova scheduler filter generator."""

import hashlib
import io
import json
import subprocess
import sys
import tarfile
from pathlib import (
    Path,
)

FILTERS_DIR = "usr/lib/python3/dist-packages/nova/scheduler/filters/"
GENERATOR = (
    Path(__file__).parents[2] / "tools" / "generate_scheduler_filters.py"
)


def _write_blob(root: Path, content: bytes) -> str:
    """Write a blob into an OCI layout and return its digest."""
    digest = hashlib.sha256(content).hexdigest()
    blob_dir = root / "blobs" / "sha256"
    blob_dir.mkdir(parents=True, exist_ok=True)
    (blob_dir / digest).write_bytes(content)
    return f"sha256:{digest}"


def _layer(files: dict[str, bytes]) -> bytes:
    """Create a gzipped tar layer from file contents."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for name, content in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _write_oci_layout(root: Path, files: dict[str, bytes]) -> None:
    """Build a minimal OCI layout with one layer of filter files."""
    layer = _layer(files)
    layer_digest = _write_blob(root, layer)
    config = _write_blob(root, b"{}")
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "config": {
                "mediaType": "application/vnd.oci.image.config.v1+json",
                "digest": config,
                "size": 2,
            },
            "layers": [
                {
                    "mediaType": "application/vnd.oci.image.layer.v1.tar+gzip",
                    "digest": layer_digest,
                    "size": len(layer),
                }
            ],
        }
    ).encode()
    manifest_digest = _write_blob(root, manifest)
    index = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.index.v1+json",
        "manifests": [
            {
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "digest": manifest_digest,
                "size": len(manifest),
            }
        ],
    }
    (root / "index.json").write_text(json.dumps(index))
    (root / "oci-layout").write_text(
        json.dumps({"imageLayoutVersion": "1.0.0"})
    )


def test_generator_uses_filters_from_oci_layout(tmp_path):
    """Filters are extracted from the OCI layout, including whiteouts."""
    files = {
        f"{FILTERS_DIR}__init__.py": (b"class BaseHostFilter:\n    pass\n"),
        f"{FILTERS_DIR}compute_filter.py": (
            b"class ComputeFilter(BaseHostFilter):\n    pass\n"
        ),
        f"{FILTERS_DIR}legacy_filter.py": (
            b"class LegacyFilter(BaseHostFilter):\n    pass\n"
        ),
        f"{FILTERS_DIR}.wh.legacy_filter.py": b"",
        f"{FILTERS_DIR}new_filter.py": (
            b"class NewFilter(BaseHostFilter):\n    pass\n\n"
            b"class _BaseCustom(BaseHostFilter):\n    pass\n\n"
            b"class CustomFilter(_BaseCustom):\n    pass\n"
        ),
        f"{FILTERS_DIR}helper.py": b"class Helper:\n    pass\n",
    }
    oci_dir = tmp_path / "oci"
    _write_oci_layout(oci_dir, files)
    output = tmp_path / "filters.json"

    subprocess.run(
        [
            sys.executable,
            str(GENERATOR),
            "--oci-dir",
            str(oci_dir),
            "--image",
            "test-rock:latest",
            "--output",
            str(output),
        ],
        check=True,
    )

    generated = json.loads(output.read_text())
    assert generated == {
        "source": "test-rock:latest",
        "filters": ["ComputeFilter", "CustomFilter", "NewFilter"],
    }
