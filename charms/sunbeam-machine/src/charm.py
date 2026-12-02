#!/usr/bin/env python3

# Copyright 2024 Canonical Ltd.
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


"""Sunbeam Machine Charm.

This charm provide a place to add machine configuration and relate
subordinates that configure machine services.
"""

import logging
import platform
import shlex
import socket
import subprocess
import textwrap
from pathlib import (
    Path,
)

import ops
import ops.framework
import ops_sunbeam.charm as sunbeam_charm
import ops_sunbeam.guard as sunbeam_guard
import ops_sunbeam.tracing as sunbeam_tracing
from charmlibs import (
    apt,
    snap,
)
from charms.operator_libs_linux.v0 import (
    sysctl,
)

ETC_ENVIRONMENT = "/etc/environment"
ISCSI_INITIATORNAME_FILE = "/etc/iscsi/initiatorname.iscsi"
logger = logging.getLogger(__name__)

PACKAGES = [
    "open-iscsi",
    "linux-modules-extra-{kernel}",  # Provides nvme-tcp module
]
NVME_TCP_MODULE_PATTERN = (
    "/lib/modules/{kernel}/kernel/drivers/nvme/**/nvme-tcp.ko*"
)


@sunbeam_tracing.trace_sunbeam_charm
class SunbeamMachineCharm(sunbeam_charm.OSBaseOperatorCharm):
    """Charm the service."""

    _state = ops.framework.StoredState()
    service_name = "sunbeam-machine"
    proxy_configs = ["http_proxy", "https_proxy", "no_proxy"]

    def __init__(self, framework: ops.Framework) -> None:
        super().__init__(framework)
        self.framework.observe(self.on.remove, self._on_remove)
        self.sysctl = sysctl.Config(self.meta.name)

    def configure_unit(self, event: ops.EventBase):
        """Run configuration on this unit."""
        super().configure_unit(event)
        self._snapd_configure()
        self._sysctl_configure()
        self._ensure_package_installed()
        self._configure_iscsi_initiator()

    def _snapd_configure(self):
        """Enable snapd experimental parallel instances feature.

        Toggling this setting restarts snapd and can break snap
        interface connections of already installed snaps (LP#2147411).
        Enabling it here ensures snapd is configured before parallel
        snap instances (e.g. consul for instance recovery) are
        installed on the machine.
        """
        try:
            if snap.get_one("system", "experimental.parallel-instances") in (
                True,
                "true",
            ):
                return
        except snap.OptionNotFoundError:
            pass
        logger.info("Enabling snapd experimental parallel instances")
        try:
            snap.set("system", {"experimental.parallel-instances": True})
        except snap.Error as e:
            logger.error(
                "Error setting snapd parallel instances", exc_info=True
            )
            raise sunbeam_guard.BlockedExceptionError(
                "snapd parallel instances config failed"
            ) from e
        self._reconnect_snap_content_connections()

    def _reconnect_snap_content_connections(self):
        """Reconnect snap content interface connections.

        The snapd restart triggered by toggling
        experimental.parallel-instances can silently drop the mount
        entries of connected content interfaces, leaving the plug
        "connected" but its bind mounts missing in the consumer snap's
        sandbox (LP#2147411). Affected connections include (observed on
        sunbeam deployments):

        - openstack (snap-openstack) -> juju (juju-bin)
        - ovn-exporter -> microovn (ovn-chassis, ovn-central-data)
        - openstack-network-agents -> microovn (ovn-chassis)
        - openstack-hypervisor -> microovn (ovn-chassis, ovn-env)
        - openstack-hypervisor -> epa-orchestrator (epa-info)
        - consul-client instances -> openstack-hypervisor
          (consul-socket)

        snapd treats ``snap connect`` as a no-op for an already
        connected plug, so disconnect first to force snapd to rebuild
        the connection and its mounts. Connections whose mounts are
        healthy are left untouched (LP#2147411).
        """
        for plug, slot in self._connected_snap_content_connections():
            plug_snap, plug_name = plug.split(":", 1)
            slot_snap, slot_name = slot.split(":", 1)
            if not self._snap_content_mounts_missing(plug_snap):
                logger.debug(
                    "Snap content mounts of %s are healthy, skipping"
                    " reconnect of %s",
                    plug_snap,
                    plug,
                )
                continue
            logger.info("Reconnecting snap plug %s to slot %s", plug, slot)
            # disconnect may fail if the connection is already gone
            # (fine, we are about to reconnect)
            try:
                snap.disconnect(
                    plug=(plug_snap, plug_name),
                    slot=(slot_snap, slot_name),
                )
            except snap.Error:
                logger.debug(
                    "Disconnect of %s from %s failed; reconnecting anyway",
                    plug,
                    slot,
                )
            try:
                snap.connect(
                    plug=(plug_snap, plug_name),
                    slot=(slot_snap, slot_name),
                )
            except snap.Error:
                logger.error(
                    "Failed to reconnect snap plug %s to slot %s",
                    plug,
                    slot,
                    exc_info=True,
                )
                raise sunbeam_guard.BlockedExceptionError(
                    f"snap content connection {plug} -> {slot} could not be"
                    " re-established"
                )

    def _snap_content_mounts_missing(self, plug_snap: str) -> bool:
        """Check whether a snap's content interface mounts are missing.

        The snapd restart triggered by toggling
        experimental.parallel-instances can leave connected content
        plugs with their bind mounts missing from the plug snap's
        mount namespace (LP#2147411): ``snap connections`` still
        reports the plug connected, but paths shared by the slot snap
        are absent inside the plug snap's sandbox. Content binds are
        listed in snapd's ``mount/snap.<plug-snap>.fstab`` as plain
        ``bind`` entries (no ``x-snapd.*`` option).

        Returns True if any content bind target of ``plug_snap`` is
        missing entries that its source (slot snap) directory holds,
        i.e. the connection needs to be rebuilt.
        """
        fstab = Path(f"/var/lib/snapd/mount/snap.{plug_snap}.fstab")
        if not fstab.exists():
            return False
        binds = []
        for line in fstab.read_text().splitlines():
            fields = line.split()
            if len(fields) < 4 or "bind" not in fields[3]:
                continue
            # Content interface binds are plain bind mounts without a
            # x-snapd.* origin marker (layout/overname mounts carry
            # one and mount from the snap's own directories).
            if any(opt.startswith("x-snapd.") for opt in fields[3].split(",")):
                continue
            binds.append((fields[0], fields[1]))
        for source, target in binds:
            source_dir = Path(source)
            if not source_dir.is_dir():
                continue
            probe = subprocess.run(
                [
                    "snap",
                    "run",
                    "--shell",
                    plug_snap,
                    "-c",
                    f"ls -A {shlex.quote(target)}",
                ],
                capture_output=True,
                text=True,
            )
            target_entries = {
                entry
                for entry in probe.stdout.split()
                if entry and not entry.startswith("WARNING")
            }
            if source_dir.iterdir() and not target_entries:
                logger.debug(
                    "Snap %s content mount %s is missing inside its"
                    " namespace",
                    plug_snap,
                    target,
                )
                return True
        return False

    def _connected_snap_content_connections(self) -> list[tuple[str, str]]:
        """Return connected (plug, slot) pairs for content interfaces.

        Parses ``snap connections`` output lines such as::

            content[ovn-chassis]  ovn-exporter:ovn-chassis  microovn:ovn-chassis  -

        Only connected content plugs (slot not "-") are returned.
        """
        result = subprocess.run(
            ["snap", "connections"], capture_output=True, text=True
        )
        pairs = []
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) < 3 or not fields[0].startswith("content"):
                continue
            plug, slot = fields[1], fields[2]
            # A plug or slot of "-" is an unconnected side with no snap
            # on this node; skip it silently.
            if plug == "-" or slot == "-":
                continue
            pairs.append((plug, slot))
        return pairs

    def _sysctl_configure(self):
        """Run sysctl configuration on the local machine."""
        sysctl_data = {"fs.inotify.max_user_instances": "1024"}
        try:
            self.sysctl.configure(config=sysctl_data)
        except (sysctl.ApplyError, sysctl.ValidationError):
            logger.error("Error setting values on sysctl", exc_info=True)
            raise sunbeam_guard.BlockedExceptionError("Sysctl config failed")
        except sysctl.CommandError:
            logger.error("Error executing sysctl", exc_info=True)
            raise sunbeam_guard.BlockedExceptionError("Sysctl command failed")

    def _configure_iscsi_initiator(self):
        """Configure the iSCSI initiator with a valid IQN."""
        fqdn = socket.getfqdn()
        iqn = f"iqn.2024-04.com.ubuntu.sunbeam:{fqdn}"
        content = textwrap.dedent(f"""\
            ## DO NOT EDIT OR REMOVE THIS FILE!
            ## This file is Juju managed.
            ## If you remove this file, the iSCSI daemon will not start.
            ## If you change the InitiatorName, existing access control lists
            ## may reject this initiator.  The InitiatorName must be unique
            ## for each iSCSI initiator.  Do NOT duplicate iSCSI InitiatorNames.
            InitiatorName={iqn}
            """)
        path = Path(ISCSI_INITIATORNAME_FILE)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.touch(mode=0o600)
        else:
            path.chmod(0o600)
        with path.open(mode="r+", encoding="utf-8") as file:
            data = file.read()
            if data == content:
                return
            file.seek(0)
            file.write(content)
            file.truncate()

    def _on_config_changed(self, event: ops.ConfigChangedEvent):
        self.configure_charm(event)
        with open(ETC_ENVIRONMENT, mode="r", encoding="utf-8") as file:
            current_env = dict(
                line.strip().split("=", 1) for line in file if "=" in line
            )
            logger.info(f"Existing content of /etc/environment: {current_env}")

        proxy = {p: v for p in self.proxy_configs if (v := self.config.get(p))}
        if all(
            proxy.get(p) == current_env.get(p.upper())
            for p in self.proxy_configs
        ):
            return

        # Remove proxies not set
        not_set_proxies = self.proxy_configs - proxy.keys()
        for p in not_set_proxies:
            if (p_upper := p.upper()) in current_env:
                del current_env[p_upper]

        # Capitalise proxy keys and update env
        proxy_in_caps = {k.upper(): v for k, v in proxy.items()}
        current_env.update(proxy_in_caps)

        with open(ETC_ENVIRONMENT, mode="w", encoding="utf-8") as file:
            file.write("\n".join([f"{k}={v}" for k, v in current_env.items()]))

    def _on_remove(self, event: ops.RemoveEvent):
        self.sysctl.remove()

    def _ensure_package_installed(self) -> None:
        """Ensure packages are installed on the local machine."""
        apt_updated = False
        for package in PACKAGES:
            if "{kernel}" in package:
                kernel = platform.release()
                package = package.format(kernel=kernel)
            else:
                kernel = None
            try:
                pkg = apt.DebianPackage.from_system(package)
            except apt.PackageNotFoundError:
                if kernel and self._nvme_tcp_module_present(kernel):
                    logger.info(
                        "Skipping package %s because nvme-tcp is already "
                        "available for kernel %s",
                        package,
                        kernel,
                    )
                    continue
                raise
            if not pkg.present:
                if not apt_updated:
                    apt.update()
                    apt_updated = True
                pkg.ensure(apt.PackageState.Present)

    def _nvme_tcp_module_present(self, kernel: str) -> bool:
        """Return whether the nvme-tcp kernel module is already available."""
        pattern = NVME_TCP_MODULE_PATTERN.format(kernel=kernel).lstrip("/")
        return any(Path("/").glob(pattern))


if __name__ == "__main__":  # pragma: nocover
    ops.main(SunbeamMachineCharm)
