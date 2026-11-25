#!/usr/bin/env python3

# Copyright 2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Manage the host mount for encrypted Nova instance storage."""

import logging
import os
import stat
import subprocess
import tempfile
from pathlib import (
    Path,
)

logger = logging.getLogger(__name__)

INSTANCES_PATH = Path(
    "/var/snap/openstack-hypervisor/common/lib/nova/instances"
)
FSTAB_PATH = Path("/etc/fstab")
FSTAB_MARKER = "# managed-by-openstack-hypervisor"
BLKID_TIMEOUT_SECONDS = 30
MOUNT_TIMEOUT_SECONDS = 60
NOVA_COMPUTE_UNIT = "snap.openstack-hypervisor.nova-compute.service"
# Vault can take a bit of time to unlock the device after a reboot.
SYSTEMD_MOUNT_OPTIONS = (
    f"x-systemd.required-by={NOVA_COMPUTE_UNIT}",
    f"x-systemd.before={NOVA_COMPUTE_UNIT}",
    "x-systemd.device-timeout=600s",
)


class EncryptedStorageError(Exception):
    """An encrypted storage mount cannot be configured or verified."""

    def __init__(self, message: str, status_message: str | None = None):
        """Keep the full error for logs and a short reason for status."""
        super().__init__(message)
        self.status_message = (
            status_message or "Encrypted storage operation failed"
        )


def validate_target(target: str) -> None:
    """Check that a device path exists and refers to a block device."""
    if (
        not isinstance(target, str)
        or not target.startswith("/")
        or "\x00" in target
    ):
        raise EncryptedStorageError(
            "target must be an absolute device path",
            "Target is not an absolute device path",
        )
    if not os.path.exists(target):
        raise EncryptedStorageError(
            f"target {target} does not exist",
            "Selected storage device does not exist",
        )
    try:
        mode = os.stat(target).st_mode
    except OSError as exc:
        raise EncryptedStorageError(
            f"unable to inspect target {target}: {exc}",
            "Selected storage device cannot be inspected",
        ) from exc
    if not stat.S_ISBLK(mode):
        raise EncryptedStorageError(
            f"target {target} is not a block device",
            "Target is not a block device",
        )


def validate_device_result(
    target: str, mapper_path: str, luks_uuid: str
) -> None:
    """Verify that the mapper belongs to the enrolled LUKS device."""
    validate_target(target)
    validate_target(mapper_path)

    try:
        process = subprocess.run(
            ["blkid", "--probe", "--output", "export", target],
            capture_output=True,
            text=True,
            check=True,
            timeout=BLKID_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise EncryptedStorageError(
            f"unable to inspect LUKS device {target}: {exc}",
            "Selected LUKS device cannot be inspected",
        ) from exc
    properties = dict(
        line.split("=", 1)
        for line in process.stdout.splitlines()
        if "=" in line
    )
    if properties.get("TYPE") != "crypto_LUKS":
        raise EncryptedStorageError(
            f"target {target} is not LUKS-encrypted",
            "Target is not LUKS-encrypted",
        )
    if properties.get("UUID") != luks_uuid:
        raise EncryptedStorageError(
            f"target {target} does not match the enrolled LUKS UUID",
            "Target LUKS UUID differs from enrollment",
        )

    # Device-mapper exposes its backing devices in sysfs. Comparing device
    # numbers also supports stable symlinks, partitions and LVs.
    try:
        target_device = os.stat(target).st_rdev
        mapper_device = os.stat(mapper_path).st_rdev
        slaves_path = (
            f"/sys/dev/block/{os.major(mapper_device)}:"
            f"{os.minor(mapper_device)}/slaves"
        )
        backing_devices = []
        for name in os.listdir(slaves_path):
            with open(os.path.join(slaves_path, name, "dev")) as device:
                backing_devices.append(device.read().strip())
    except OSError as exc:
        raise EncryptedStorageError(
            f"unable to inspect mapper {mapper_path}: {exc}",
            "Vaultlocker mapper cannot be inspected",
        ) from exc
    expected_device = f"{os.major(target_device)}:{os.minor(target_device)}"
    if backing_devices != [expected_device]:
        raise EncryptedStorageError(
            f"mapper {mapper_path} does not map target {target}",
            "Vaultlocker mapper does not match target",
        )


def _mapper_device(mapper_path: Path) -> int:
    """Validate the unlocked mapper and return its device number."""
    try:
        info = mapper_path.stat()
    except OSError as exc:
        raise EncryptedStorageError(
            f"cannot inspect mapper {mapper_path}: {exc}",
            "Vaultlocker mapper cannot be inspected",
        ) from exc
    if not stat.S_ISBLK(info.st_mode):
        raise EncryptedStorageError(
            f"mapper {mapper_path} is not a block device",
            "Vaultlocker mapper is not a block device",
        )

    try:
        result = subprocess.run(
            ["blkid", "-o", "value", "-s", "TYPE", str(mapper_path)],
            capture_output=True,
            text=True,
            check=False,
            timeout=BLKID_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise EncryptedStorageError(
            f"cannot inspect filesystem on {mapper_path}: {exc}",
            "Unlocked filesystem cannot be inspected",
        ) from exc
    if result.returncode != 0 or result.stdout.strip() != "xfs":
        raise EncryptedStorageError(
            f"mapper {mapper_path} must contain an XFS filesystem",
            "Unlocked device does not contain XFS",
        )
    return info.st_rdev


def _matching_fstab_entry(
    mapper_path: Path, instances_path: Path, fstab_path: Path
) -> tuple[bool, str]:
    """Read fstab for the expected mount rule; raise on a conflicting rule."""
    try:
        content = fstab_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise EncryptedStorageError(
            f"cannot read {fstab_path}: {exc}",
            "/etc/fstab cannot be read",
        ) from exc

    for line in content.splitlines():
        fields = line.strip().split()
        if not fields or fields[0].startswith("#") or len(fields) < 2:
            continue
        if Path(fields[1]) != instances_path:
            continue
        if (
            len(fields) < 3
            or Path(fields[0]) != mapper_path
            or fields[2] != "xfs"
        ):
            raise EncryptedStorageError(
                f"{instances_path} already has a different fstab entry",
                "Nova instances fstab entry conflicts",
            )
        return True, content

    return False, content


def _ensure_fstab_entry(
    mapper_path: Path, instances_path: Path, fstab_path: Path
) -> None:
    """Add the Nova mount rule if missing, then reload systemd."""
    exists, content = _matching_fstab_entry(
        mapper_path, instances_path, fstab_path
    )
    try:
        if not exists:
            options = ",".join(("defaults", "nofail", *SYSTEMD_MOUNT_OPTIONS))
            entry = f"{mapper_path} {instances_path} xfs {options} 0 2 {FSTAB_MARKER}\n"
            with fstab_path.open("a", encoding="utf-8") as fstab:
                if content and not content.endswith("\n"):
                    fstab.write("\n")
                fstab.write(entry)
        # Always reload: an earlier run may have written the entry and failed here.
        subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as exc:
        raise EncryptedStorageError(
            f"cannot activate {fstab_path} mount configuration: {exc}",
            "Nova instances mount configuration cannot be activated",
        ) from exc


def _verify_mount(instances_path: Path, mapper_device: int) -> None:
    """Check that the instances path uses the mapper and is writable."""
    if not os.path.ismount(instances_path):
        raise EncryptedStorageError(
            f"{instances_path} is not mounted",
            "Nova instances path is not mounted",
        )
    try:
        mounted_device = instances_path.stat().st_dev
        if mounted_device != mapper_device:
            raise EncryptedStorageError(
                f"{instances_path} is mounted from a different device",
                "Nova instances path is mounted from another device",
            )
        with tempfile.TemporaryFile(dir=instances_path):
            pass
    except OSError as exc:
        raise EncryptedStorageError(
            f"{instances_path} is not writable: {exc}",
            "Nova instances mount is not writable",
        ) from exc


def _ensure_instances_path(instances_path: Path) -> None:
    """Reject unexpected entries and ensure the instances directory exists."""
    try:
        if instances_path.exists():
            for entry in instances_path.iterdir():
                # Nova creates a storage registry and lock files even
                # on unused compute nodes. These can be regenerated.
                if not entry.is_symlink():
                    if entry.name == "compute_nodes" and entry.is_file():
                        continue

                    if entry.name == "locks" and entry.is_dir():
                        continue

                    # Nova can regenerate its image cache. Existing
                    # cached images are not migrated to encrypted storage.
                    if entry.name == "_base" and entry.is_dir():
                        if any(entry.iterdir()):
                            logger.warning(
                                "Existing cached images in %s will be "
                                "hidden by the encrypted storage mount "
                                "and remain unencrypted",
                                entry,
                            )
                        continue

                raise EncryptedStorageError(
                    f"Existing data present at {entry}; "
                    "mounting encrypted storage would hide it",
                    "Nova instances path contains existing data",
                )

        instances_path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise EncryptedStorageError(
            f"cannot prepare {instances_path}: {exc}",
            "Nova instances directory cannot be prepared",
        ) from exc


def prepare_encrypted_storage(
    mapper_path: str,
    instances_path: Path = INSTANCES_PATH,
    fstab_path: Path = FSTAB_PATH,
) -> bool:
    """Check the mapper and instances path before Nova stops.

    If already mounted, verify it and ensure its fstab rule. Return whether a
    new mount is needed.
    """
    mapper = Path(mapper_path)
    mapper_device = _mapper_device(mapper)

    mount_needed = not os.path.ismount(instances_path)
    if mount_needed:
        _ensure_instances_path(instances_path)
        # Reject conflicting mount rules without activating one before Nova stops.
        _matching_fstab_entry(mapper, instances_path, fstab_path)
    else:
        _verify_mount(instances_path, mapper_device)
        _ensure_fstab_entry(mapper, instances_path, fstab_path)

    return mount_needed


def mount_encrypted_storage(
    mapper_path: str,
    instances_path: Path = INSTANCES_PATH,
    fstab_path: Path = FSTAB_PATH,
) -> None:
    """Mount if needed, verify the mapper, then configure fstab for Nova."""
    mapper = Path(mapper_path)
    mapper_device = _mapper_device(mapper)
    # Catch fstab conflicts added since preparation before mounting.
    exists, _ = _matching_fstab_entry(mapper, instances_path, fstab_path)
    if not os.path.ismount(instances_path):
        _ensure_instances_path(instances_path)
        try:
            # Mount by target when fstab has a rule, so its options apply.
            mount_cmd = (
                ["mount", str(instances_path)]
                if exists
                else ["mount", "-t", "xfs", str(mapper), str(instances_path)]
            )
            result = subprocess.run(
                mount_cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=MOUNT_TIMEOUT_SECONDS,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise EncryptedStorageError(
                f"cannot mount {instances_path}: {exc}",
                "Nova instances mount failed",
            ) from exc
        if result.returncode != 0:
            raise EncryptedStorageError(
                f"cannot mount {instances_path}: {result.stderr.strip()}",
                "Nova instances mount failed",
            )

    _verify_mount(instances_path, mapper_device)
    _ensure_fstab_entry(mapper, instances_path, fstab_path)
