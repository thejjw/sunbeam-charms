#!/usr/bin/env python3

# Copyright 2023 Canonical Ltd.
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


"""OpenStack Hypervisor Operator Charm.

This charm provide hypervisor services as part of an OpenStack deployment
"""

import base64
import functools
import io
import json
import logging
import os
import secrets
import socket
import string
import subprocess
from datetime import (
    datetime,
    timezone,
)
from typing import (
    FrozenSet,
    List,
    Optional,
    Set,
)

import charms.operator_libs_linux.v2.snap as snap
import epa_client
import jsonschema
import ops
import ops.framework
import ops_sunbeam.charm as sunbeam_charm
import ops_sunbeam.compound_status as compound_status
import ops_sunbeam.core as sunbeam_core
import ops_sunbeam.guard as sunbeam_guard
import ops_sunbeam.ovn.relation_handlers as ovn_relation_handlers
import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.tracing as sunbeam_tracing
import schemas
import utils
import yaml
from charms.ceilometer_k8s.v0.ceilometer_service import (
    CeilometerConfigChangedEvent,
    CeilometerServiceGoneAwayEvent,
)
from charms.consul_client.v0.consul_notify import (
    ConsulNotifyRequirer,
)
from charms.grafana_agent.v0.cos_agent import (
    COSAgentProvider,
)
from charms.nova_k8s.v0.nova_service import (
    NovaConfigChangedEvent,
    NovaServiceGoneAwayEvent,
)
from cryptography import (
    x509,
)
from ops.charm import (
    ActionEvent,
)
from utils import (
    ActionResultTooLargeError,
    get_local_ip_by_default_route,
)

logger = logging.getLogger(__name__)

MIGRATION_BINDING = "migration"
DATA_BINDING = "data"
MTLS_USAGES = {x509.OID_SERVER_AUTH, x509.OID_CLIENT_AUTH}
EPA_INFO_PLUG = "epa-info"
EPA_INFO_SLOT = "epa-orchestrator:epa-info"

# Allows overriding DPDK settings.
DPDK_CONFIG_OVERRIDE_PATH = "/etc/sunbeam/dpdk.yaml"

# We'll use separate reservation names for control plane cores and
# datapath cores so that EPA won't override the reservations.
EPA_ALLOCATION_OVS_DPDK_HUGEPAGES = "ovs-dpdk-hugepages"
EPA_ALLOCATION_OVS_DPDK_CONTROL_PLANE = "ovs-dpdk-control-plane"
EPA_ALLOCATION_OVS_DPDK_DATAPATH = "ovs-dpdk-datapath"
HYPERVISOR_SNAP_NAME = "openstack-hypervisor"
EVACUATION_UNIX_SOCKET_FILEPATH = "shutdown.sock"

# Snap Key if microovn switch restart is needed after DPDK config change.
MICROOVN_RESTART_TRIGGER_SNAP_KEY = "network.external-switch-restart"

# Valid values for the ovs-provider config option.
_VALID_OVS_PROVIDERS = frozenset({"auto", "microovn", "hypervisor"})


class SnapInstallationError(Exception):
    """Custom exception for snap installation failure errors."""


class HypervisorError(Exception):
    """Custom exception for Hypervisor errors."""


@sunbeam_tracing.trace_sunbeam_charm(extra_types=(snap.SnapCache, snap.Snap))
class HypervisorOperatorCharm(sunbeam_charm.OSBaseOperatorCharm):
    """Charm the service."""

    _state = ops.framework.StoredState()
    service_name = "hypervisor"
    METADATA_SECRET_KEY = "ovn-metadata-proxy-shared-secret"
    DEFAULT_SECRET_LENGTH = 32

    def __init__(self, framework: ops.framework.Framework) -> None:
        """Run constructor."""
        super().__init__(framework)
        # Priority above "workload" (100) so a drift message is the
        # active status shown; blocked/waiting/maintenance statuses still
        # outrank it by severity.
        self.snap_channel_status = compound_status.Status(
            "snap-channel", priority=200
        )
        self.status_pool.add(self.snap_channel_status)
        self._state.set_default(metadata_secret="", ovs_provider="")
        self.enable_monitoring = self.check_relation_exists("cos-agent")
        # Enable telemetry when ceilometer-service relation is joined
        self.enable_telemetry = self.check_relation_exists(
            "ceilometer-service"
        )
        self.framework.observe(
            self.on.set_hypervisor_local_settings_action,
            self._set_hypervisor_local_settings_action,
        )
        self.framework.observe(
            self.on.list_nics_action,
            self._list_nics_action,
        )
        self.framework.observe(
            self.on.list_gpus_action,
            self._list_gpus_action,
        )
        self.framework.observe(
            self.on.enable_action,
            self._enable_action,
        )
        self.framework.observe(
            self.on.disable_action,
            self._disable_action,
        )
        self.framework.observe(
            self.on.running_guests_action,
            self._running_guests_action,
        )
        self.framework.observe(
            self.on.list_flavors_action,
            self._list_flavors_action,
        )
        self.framework.observe(
            self.on.refresh_snap_action,
            self._on_refresh_snap_action,
        )
        self.framework.observe(
            self.on.rpc_cache_refresh_action,
            self._on_rpc_cache_refresh_action,
        )
        self.framework.observe(
            self.on.install,
            self._on_install,
        )
        self.framework.observe(
            self.on.cos_agent_relation_joined,
            self._on_cos_agent_relation_joined,
        )
        self.framework.observe(
            self.on.cos_agent_relation_departed,
            self._on_cos_agent_relation_departed,
        )

        metrics_endpoints = [
            {"path": "/metrics", "port": 9177}  # libvirt exporter
        ]
        metrics_rules_dir = "./src/prometheus_alert_rules"

        # If using MicroOVN, OVS exporter shouldn't be used, MicroOVN charm has
        # its own endpoints to COS
        if not self._is_microovn_present():
            metrics_endpoints.append(
                {"path": "/metrics", "port": 9475}  # ovs exporter
            )
            metrics_rules_dir = "./src/prometheus_alert_rules_with_ovs/"

        self._grafana_agent = COSAgentProvider(
            self,
            metrics_endpoints=metrics_endpoints,
            metrics_rules_dir=metrics_rules_dir,
        )

        self.consul_notify = ConsulNotifyRequirer(self, "consul-notify")
        self.framework.observe(
            self.consul_notify.on.relation_ready,
            self._on_consul_notify_ready,
        )

        self._epa_client = epa_client.EPAClient()

        self._nova_compute_status = compound_status.Status(
            "nova-compute", priority=10
        )
        self.status_pool.add(self._nova_compute_status)
        self.framework.observe(self.on.update_status, self._on_update_status)

        self.framework.observe(self.on.upgrade_charm, self._on_upgrade_charm)

    def _on_install(self, _: ops.InstallEvent):
        """Run install on this unit."""
        with sunbeam_guard.guard(
            self, "Executing install hook event handler", False
        ):
            self.ensure_snap_present()

    @property
    def migration_address(self) -> Optional[str]:
        """Get address from migration binding."""
        use_binding = self.model.config.get("use-migration-binding")
        if not use_binding:
            return None
        binding = self.model.get_binding(MIGRATION_BINDING)
        if binding is None:
            return None
        address = binding.network.bind_address
        if address is None:
            return None
        return str(address)

    @property
    def data_address(self) -> Optional[str]:
        """Get address from data binding."""
        use_binding = self.model.config.get("use-data-binding")
        if not use_binding:
            return None
        binding = self.model.get_binding(DATA_BINDING)
        if binding is None:
            return None
        address = binding.network.bind_address
        if address is None:
            return None
        return str(address)

    def _proxy_configs(self) -> dict[str, str]:
        """Return proxy configs."""
        return {
            "HTTPS_PROXY": os.environ.get("JUJU_CHARM_HTTPS_PROXY", ""),
            "HTTP_PROXY": os.environ.get("JUJU_CHARM_HTTP_PROXY", ""),
            "NO_PROXY": os.environ.get("JUJU_CHARM_NO_PROXY", ""),
        }

    def check_relation_exists(self, relation_name: str) -> bool:
        """Check if a relation exists or not."""
        if self.model.get_relation(relation_name):
            return True
        return False

    def _on_cos_agent_relation_joined(self, event: ops.framework.EventBase):
        self.enable_monitoring = True
        self.configure_charm(event)

    def _on_cos_agent_relation_departed(self, event: ops.framework.EventBase):
        self.enable_monitoring = False
        self.configure_charm(event)

    def _on_consul_notify_ready(self, event: ops.framework.EventBase):
        """Handle the consul-notify relation ready event.

        This event happens when the relation is created or joined.
        """
        logger.debug("Handling consul-notify relation ready event")
        snap_name = HYPERVISOR_SNAP_NAME
        unix_socket_filepath = EVACUATION_UNIX_SOCKET_FILEPATH

        self.consul_notify.set_socket_info(
            snap_name=snap_name,
            unix_socket_filepath=unix_socket_filepath,
        )

    def _on_upgrade_charm(self, event: ops.framework.EventBase):
        """Handle the upgrade charm event."""
        logger.info("Handling upgrade-charm event")
        self.certs.validate_and_regenerate_certificates_if_needed(
            self.get_tls_certificate_requests()
        )

    def _on_update_status(self, event: ops.UpdateStatusEvent) -> None:
        hypervisor_snap = self.get_snap_cache()[HYPERVISOR_SNAP_NAME]
        if hypervisor_snap.services["nova-compute"].get("active"):
            self._nova_compute_status.set(ops.ActiveStatus())
        else:
            logger.error(
                "nova-compute is not running. Check logs at "
                "/var/snap/openstack-hypervisor/common/"
                "nova-compute-openstack-hypervisor.log"
            )
            self._nova_compute_status.set(
                ops.BlockedStatus(
                    "nova-compute not running, see juju debug-log"
                )
            )

    def get_domain_name_sans(self) -> list[str]:
        """Get Domain names for service."""
        sans = super().get_domain_name_sans()
        sans.append(socket.getfqdn())
        sans.append(socket.gethostname())
        if self.migration_address:
            sans.append(socket.getfqdn(self.migration_address))
        return sans

    def get_sans_ips(self) -> FrozenSet[str]:
        """Return Subject Alternate Names to use in cert for service."""
        str_ips_sans = [str(s) for s in self._ip_sans()]
        if (
            self.migration_address
            and self.migration_address not in str_ips_sans
        ):
            str_ips_sans.append(self.migration_address)
        return frozenset(str_ips_sans)

    def get_tls_certificate_requests(self) -> list:
        """Get TLS certificate requests for the service."""
        from charmlibs.interfaces.tls_certificates import (
            CertificateRequestAttributes,
        )

        certificate_requests = [
            CertificateRequestAttributes(  # type: ignore[arg-type]
                common_name=socket.getfqdn(),
                sans_dns=self.get_sans_dns(),
                sans_ip=self.get_sans_ips(),
                additional_critical_extensions=[
                    x509.KeyUsage(
                        digital_signature=True,
                        content_commitment=False,
                        key_encipherment=True,
                        data_encipherment=False,
                        key_agreement=True,
                        key_cert_sign=False,
                        crl_sign=False,
                        encipher_only=False,
                        decipher_only=False,
                    ),
                    x509.ExtendedKeyUsage(MTLS_USAGES),
                ],
            )
        ]
        return certificate_requests

    def get_relation_handlers(
        self, handlers: List[sunbeam_rhandlers.RelationHandler] = None
    ) -> List[sunbeam_rhandlers.RelationHandler]:
        """Relation handlers for the service."""
        handlers = handlers or []
        if self.can_add_handler("ovsdb-cms", handlers):
            self.ovsdb_cms = ovn_relation_handlers.OVSDBCMSRequiresHandler(
                self,
                "ovsdb-cms",
                self.configure_charm,
                external_connectivity=self.remote_external_access,
                mandatory="ovsdb-cms" in self.mandatory_relations,
            )
            handlers.append(self.ovsdb_cms)
        if self.can_add_handler("nova-service", handlers):
            self.nova_controller = (
                sunbeam_rhandlers.NovaServiceRequiresHandler(
                    self,
                    "nova-service",
                    self.handle_nova_controller_events,
                    "nova-service" in self.mandatory_relations,
                )
            )
            handlers.append(self.nova_controller)
        if self.can_add_handler("ceilometer-service", handlers):
            self.ceilometer = (
                sunbeam_rhandlers.CeilometerServiceRequiresHandler(
                    self,
                    "ceilometer-service",
                    self.handle_ceilometer_events,
                    "ceilometer-service" in self.mandatory_relations,
                )
            )
            handlers.append(self.ceilometer)
        if self.can_add_handler("certificates", handlers):
            self.certs = sunbeam_rhandlers.TlsCertificatesHandler(
                self,
                "certificates",
                self.configure_charm,
                sans_dns=self.get_sans_dns(),
                sans_ips=self.get_sans_ips(),
                certificate_requests=self.get_tls_certificate_requests(),
                mandatory="certificates" in self.mandatory_relations,
            )
            handlers.append(self.certs)
        if self.can_add_handler("masakari-service", handlers):
            self.masakari_svc = (
                sunbeam_rhandlers.ServiceReadinessRequiresHandler(
                    self,
                    "masakari-service",
                    self.configure_charm,
                    "masakari-service" in self.mandatory_relations,
                )
            )
            handlers.append(self.masakari_svc)
        if self.can_add_handler("barbican-service", handlers):
            self.barbican_svc = (
                sunbeam_rhandlers.ServiceReadinessRequiresHandler(
                    self,
                    "barbican-service",
                    self.configure_charm,
                    "barbican-service" in self.mandatory_relations,
                )
            )
            handlers.append(self.barbican_svc)
        handlers = super().get_relation_handlers(handlers)
        return handlers

    def _set_hypervisor_local_settings_action(self, event: ActionEvent):
        """Run set_hypervisor_local_settings action."""
        local_settings = [
            "compute.spice-proxy-address",
            "compute.pci-excluded-devices",
            # note(gboutry): Deprecated in favor of bridge-mapping
            "network.external-nic",
            "network.ip-address",
            "network.ovs-dpdk-ports",
            "network.bridge-mapping",
        ]
        new_snap_settings = {}
        for setting in local_settings:
            action_param = setting.split(".")[1]
            if event.params.get(action_param):
                new_snap_settings[setting] = event.params.get(action_param)
        if new_snap_settings:
            self.set_snap_data(new_snap_settings)

        # The OVS pinned cpus and memory need to be reconfigured based on
        # the list of DPDK ports.
        configure_required = "network.ovs-dpdk-ports" in new_snap_settings
        if configure_required:
            logger.info("The OVS DPDK ports changed, reconfiguring charm.")
            self.configure_charm(event)

    def _hypervisor_cli_cmd(self, cmd: str):
        """Helper to run cli commands on the snap."""
        cache = self.get_snap_cache()
        hypervisor = cache["openstack-hypervisor"]

        if not hypervisor.present:
            raise HypervisorError("Hypervisor is not installed")

        process = subprocess.run(
            [
                "snap",
                "run",
                "openstack-hypervisor",
                "--verbose",
            ]
            + cmd.split(),
            capture_output=True,
        )

        stderr = process.stderr.decode("utf-8")
        logger.debug("logs: %s", stderr)
        stdout = process.stdout.decode("utf-8")
        logger.debug("stdout: %s", stdout)
        if process.returncode != 0:
            raise HypervisorError(stderr)

        return stdout

    def _list_nics_action(self, event: ActionEvent):
        """Run list_nics action."""
        try:
            stdout = self._hypervisor_cli_cmd("list-nics --format json")
        except HypervisorError as e:
            event.fail(str(e))
            return

        # cli returns a json dict with keys "nics" and "candidate"
        try:
            event.set_results(utils.compress_large_json(stdout))
        except (ValueError, ActionResultTooLargeError) as e:
            event.fail(str(e))
            return

    def _list_gpus_action(self, event: ActionEvent):
        """Run list_gpus action."""
        try:
            stdout = self._hypervisor_cli_cmd("list-gpus --format json")
        except HypervisorError as e:
            event.fail(str(e))
            return

        # cli returns a json dict with keys "gpus"
        event.set_results({"result": stdout})

    def _enable_action(self, event: ActionEvent):
        """Run enable action."""
        try:
            stdout = self._hypervisor_cli_cmd("hypervisor enable")
        except HypervisorError as e:
            event.fail(str(e))
            return

        event.set_results({"result": stdout})

    def _disable_action(self, event: ActionEvent):
        """Run disable action."""
        try:
            stdout = self._hypervisor_cli_cmd("hypervisor disable")
        except HypervisorError as e:
            event.fail(str(e))
            return

        event.set_results({"result": stdout})

    def _running_guests_action(self, event: ActionEvent):
        """List running openstack guests."""
        try:
            stdout = self._hypervisor_cli_cmd(
                "hypervisor running-guests --format json"
            )
        except HypervisorError as e:
            event.fail(str(e))
            return

        # cli returns a json list
        event.set_results({"result": stdout})

    def _list_flavors_action(self, event: ActionEvent):
        """List compute host capabilities."""
        cache = self.get_snap_cache()
        hypervisor = cache["openstack-hypervisor"]
        try:
            flavors = hypervisor.get("compute.flavors", typed=True)
        except snap.SnapError as e:
            logger.debug(e)
            flavors = ""

        event.set_results({"result": flavors})

    def _on_refresh_snap_action(self, event: ActionEvent) -> None:
        """Refresh openstack-hypervisor snap to latest on configured channel."""
        channel: str | None = event.params.get(
            "channel"
        ) or self.model.config.get(
            "snap-channel"
        )  # type: ignore
        want_devmode = bool(
            self.model.config.get("experimental-devmode", False)
        )
        try:
            cache = self.get_snap_cache()
            hypervisor = cache[HYPERVISOR_SNAP_NAME]
            if hypervisor.present and hypervisor.channel:
                channel = sunbeam_charm.resolve_snap_channel(
                    hypervisor.channel, channel
                )
            hypervisor.unhold()
            hypervisor.ensure(
                snap.SnapState.Latest,
                channel=channel,
                devmode=want_devmode,
            )
            hypervisor.hold()
            event.set_results(
                {
                    "result": f"Snap {HYPERVISOR_SNAP_NAME} refreshed successfully"
                }
            )
        except snap.SnapError as e:
            event.fail(f"Failed to refresh snap {HYPERVISOR_SNAP_NAME}: {e}")

    def _on_rpc_cache_refresh_action(self, event: ActionEvent) -> None:
        """SIGHUP nova-compute to clear the cached RPC version cap."""
        service = f"snap.{HYPERVISOR_SNAP_NAME}.nova-compute.service"
        logger.info(
            "rpc-cache-refresh: SIGHUP %s on unit %s",
            service,
            self.unit.name,
        )
        try:
            subprocess.run(
                ["systemctl", "kill", "--signal=HUP", service],
                check=True,
                capture_output=True,
                text=True,
            )
        except subprocess.CalledProcessError as e:
            logger.error(
                "rpc-cache-refresh failed for %s: %s", service, e.stderr
            )
            event.fail(f"Failed to SIGHUP nova-compute: {e.stderr}")
            return
        event.set_results({"result": "nova-compute RPC cache refreshed"})

    def ensure_services_running(self):
        """Ensure systemd services running."""
        # This should taken care of by the snap
        snap_cache = self.get_snap_cache()
        hypervisor_snap = snap_cache["openstack-hypervisor"]

        if self._is_microovn_present():
            try:
                if (
                    hypervisor_snap.get(MICROOVN_RESTART_TRIGGER_SNAP_KEY)
                    == "true"
                ):
                    microovn_snap = snap_cache["microovn"]
                    logger.info(
                        "Restarting microovn switch due to DPDK config change."
                    )
                    microovn_snap.restart(["switch"])
                    # Reset the trigger key
                    hypervisor_snap.set(
                        {MICROOVN_RESTART_TRIGGER_SNAP_KEY: "false"}
                    )
            except snap.SnapNotFoundError:
                logger.debug(
                    "microovn snap not yet installed; "
                    "skipping switch restart check."
                )
        svcs = [
            "neutron-ovn-metadata-agent",
            "nova-api-metadata",
            "nova-compute",
        ]
        inactive = [
            svc
            for svc in svcs
            if not hypervisor_snap.services[svc].get("active")
        ]
        if inactive:
            logger.info(f"Starting inactive services: {', '.join(inactive)}")
            hypervisor_snap.start(inactive)

    def generate_metadata_secret(self) -> str:
        """Generate a secure secret.

        :param length: length of generated secret
        :type length: int
        :return: string containing the generated secret
        """
        return "".join(
            secrets.choice(string.ascii_letters + string.digits)
            for i in range(self.DEFAULT_SECRET_LENGTH)
        )

    def metadata_secret(self) -> str:
        """Retrieve or set self.METADATA_SECRET_KEY."""
        if self._state.metadata_secret:
            logging.debug("Found metadata secret in local db")
            return self._state.metadata_secret
        else:
            logging.debug("Generating new metadata secret")
            secret = self.generate_metadata_secret()
            self._state.metadata_secret = secret
            return secret

    def set_snap_data(self, snap_data: dict):
        """Set snap data on local snap."""
        cache = self.get_snap_cache()
        hypervisor = cache["openstack-hypervisor"]
        new_settings = {}
        old_settings = hypervisor.get(None, typed=True)
        for key, new_value in snap_data.items():
            group, subkey = key.split(".")
            if (
                old_value := old_settings.get(group, {}).get(subkey)
            ) is not None:
                if old_value != new_value:
                    new_settings[key] = new_value
            # Setting a value to None will unset the value from the snap,
            # which will fail if the value was never set.
            elif new_value is not None:
                new_settings[key] = new_value
        if new_settings:
            logger.debug(f"Applying new snap settings {new_settings}")
            hypervisor.set(new_settings, typed=True)
        else:
            logger.debug("Snap settings do not need updating")

    def _clear_system_ovs_datapaths(self):
        logger.info("Clearing system OVS datapaths.")

        system_ovs_dpctl = "/usr/bin/ovs-dpctl"
        if not os.path.exists(system_ovs_dpctl):
            logger.info(
                "System ovs-dpctl not found, skipped clearing system OVS datapaths."
            )
            return

        result = subprocess.run(
            [system_ovs_dpctl, "dump-dps"],
            capture_output=True,
            text=True,
            check=True,
        )
        datapaths = result.stdout.strip().split("\n")
        for datapath in datapaths:
            datapath = datapath.strip()
            if not datapath:
                continue
            logger.info("Removing OVS datapath: %s", datapath)
            subprocess.run([system_ovs_dpctl, "del-dp", datapath], check=True)

    def _disable_system_ovs(self) -> bool:
        """Disable deb installed OVS.

        OVS crashes if there are multiple conflicting installations, as such
        we are going to mask system OVS services and use the snap based
        installation from "openstack-hypervisor" instead.

        OVS bridges and bonds defined in MAAS will be included in the Netplan
        configuration. We expect Netplan to contain the following in
        order to work with snap based installations:
            https://github.com/canonical/netplan/pull/549

        Note that any configuration defined in the system OVS db that's
        not set in Netplan will be lost.

        Returns a boolean, stating if any changes were made.
        """
        ovs_services = [
            "openvswitch-switch.service",
            "ovs-vswitchd.service",
            "ovsdb-server.service",
            "ovs-record-hostname.service",
        ]

        changes_made = False

        for service_name in ovs_services:
            unit_info = utils.get_systemd_unit_status(service_name)
            if not unit_info:
                logger.debug("%s unit not found.", service_name)
                continue

            if unit_info["active_state"] != "inactive":
                logging.info("Stopping unit: %s", service_name)
                subprocess.run(["systemctl", "stop", service_name], check=True)
                changes_made = True
            else:
                logger.debug("%s unit already stopped.", service_name)

            if unit_info["load_state"] != "masked":
                logging.info("Masking unit: %s", service_name)
                subprocess.run(["systemctl", "mask", service_name], check=True)
                changes_made = True
            else:
                logger.debug("%s unit already masked.", service_name)

        if changes_made:
            self._clear_system_ovs_datapaths()

        return changes_made

    def _is_microovn_present(self) -> bool:
        """Check if microovn is installed on the system.

        The result is influenced by the ovs-provider config option:
          auto: auto-detect by inspecting the snap cache (default).
          microovn: always return True regardless of snap state.
          hypervisor: always return False regardless of snap state.
        """
        ovs_provider = self.model.config.get("ovs-provider", "auto")
        if ovs_provider == "microovn":
            logger.debug(
                "ovs-provider=microovn: treating microovn as present."
            )
            return True
        if ovs_provider == "hypervisor":
            logger.debug(
                "ovs-provider=hypervisor: treating microovn as absent."
            )
            return False
        # ovs_provider == "auto" — auto-detect
        cache = self.get_snap_cache()
        try:
            microovn = cache["microovn"]
            if microovn.present:
                logger.debug("microovn snap is present.")
                return True
            else:
                logger.debug("microovn snap is not present.")
                return False
        except snap.SnapNotFoundError:
            logger.debug("microovn snap not found in snap cache.")
            return False

    def _get_hypervisor_snap_channel_revision(
        self, snap_client, channel: Optional[str] = None
    ) -> str | None:
        """Return the revision published to the (configured) snap channel."""
        channel = channel or self.model.config.get("snap-channel")
        info = snap_client.get_snap_information(HYPERVISOR_SNAP_NAME)
        try:
            revision = info["channels"][channel]["revision"]
        except (KeyError, TypeError):
            logger.debug(
                "Unable to determine target revision for snap %s on channel %s",
                HYPERVISOR_SNAP_NAME,
                channel,
            )
            return None
        if revision is None:
            logger.debug(
                "No target revision reported for snap %s on channel %s",
                HYPERVISOR_SNAP_NAME,
                channel,
            )
            return None
        logger.debug(
            "Target revision for snap %s on channel %s is %s",
            HYPERVISOR_SNAP_NAME,
            channel,
            revision,
        )
        return str(revision)

    def _block_invalid_hypervisor_snap_confinement(
        self,
        hypervisor: "snap.Snap",
        is_devmode: bool,
        want_devmode: bool,
        target_revision: str | None,
        channel: Optional[str] = None,
    ) -> None:
        """Block when the requested confinement change is unsafe."""
        channel = channel or self.model.config.get("snap-channel")
        current_confinement = "devmode" if is_devmode else "strict"
        requested_confinement = "devmode" if want_devmode else "strict"
        if target_revision is None:
            revision_detail = (
                f"and the target revision for channel {channel} "
                "could not be determined"
            )
        else:
            revision_detail = (
                f"and channel {channel} resolves to the same "
                f"revision {target_revision}"
            )
        message = (
            f"Invalid snap state: {HYPERVISOR_SNAP_NAME} is installed in "
            f"{current_confinement} confinement at revision "
            f"{hypervisor.revision} on channel {hypervisor.channel}, "
            "but experimental-devmode requests "
            f"{requested_confinement} confinement {revision_detail}. "
            "This will require manual intervention to resolve. A snap cannot "
            "be switched between devmode and strict confinement without a "
            "revision change."
        )
        status_message = "Invalid snap state: see juju debug-logs"
        logger.error(message)
        raise sunbeam_guard.BlockedExceptionError(status_message)

    def _update_snap_channel_status(self) -> None:
        """Reflect snap channel drift in the unit status.

        Best effort: status publication must never fail a hook.
        UnknownStatus is the pool's "does not compete" value: it never
        outranks any real status, so the drift status is only shown when
        there is something to report.
        """
        try:
            # Re-read snapd: the cached cache holds stale channel data
            # after ensure() swaps the snap.
            self.get_snap_cache.cache_clear()
            hypervisor = self.get_snap_cache()[HYPERVISOR_SNAP_NAME]
            if not (hypervisor.present and hypervisor.channel):
                self.snap_channel_status.set(ops.UnknownStatus())
                return
            message = sunbeam_charm.snap_channel_drift_message(
                hypervisor.channel,
                self.model.config.get("snap-channel"),
            )
            self.snap_channel_status.set(
                ops.ActiveStatus(message) if message else ops.UnknownStatus()
            )
        except Exception:
            logger.debug("Could not update snap channel status", exc_info=True)

    def _on_collect_unit_status_event(self, event: ops.CollectStatusEvent):
        """Publish the snap channel drift status before the pool status."""
        self._update_snap_channel_status()
        super()._on_collect_unit_status_event(event)

    def ensure_snap_present(self):  # noqa: C901
        """Install snap if it is not already present."""
        config = self.model.config.get

        # If we've just disabled the system OVS services, reapply
        # the netplan configuration to the snap based installation.
        netplan_apply_needed = self._disable_system_ovs()

        want_devmode = bool(
            self.model.config.get("experimental-devmode", False)
        )
        snap_client = snap.SnapClient()
        installed_snaps = snap_client.get_installed_snaps()
        installed_hypervisor = next(
            (
                installed_snap
                for installed_snap in installed_snaps
                if installed_snap["name"] == HYPERVISOR_SNAP_NAME
            ),
            {},
        )
        is_devmode = bool(installed_hypervisor.get("devmode"))
        channel: str | None = config("snap-channel")  # type: ignore
        try:
            cache = self.get_snap_cache()
            hypervisor = cache[HYPERVISOR_SNAP_NAME]

            if (
                hypervisor.present
                and hypervisor.channel == channel
                and is_devmode == want_devmode
            ):
                logger.debug(
                    "%s snap already installed and in correct confinement",
                    HYPERVISOR_SNAP_NAME,
                )
            elif hypervisor.present and want_devmode != is_devmode:
                # Confinement change only — keep the installed channel
                # if it is on a different track, to avoid a mid-hop
                # track move from a hook.
                ensure_channel = channel
                if hypervisor.channel:
                    resolved = sunbeam_charm.resolve_snap_channel(
                        hypervisor.channel, channel
                    )
                    if sunbeam_charm.snap_track(
                        hypervisor.channel
                    ) != sunbeam_charm.snap_track(resolved):
                        ensure_channel = hypervisor.channel
                    else:
                        ensure_channel = resolved
                target_revision = self._get_hypervisor_snap_channel_revision(
                    snap_client, ensure_channel
                )
                if (
                    target_revision is None
                    or str(hypervisor.revision) == target_revision
                ):
                    self._block_invalid_hypervisor_snap_confinement(
                        hypervisor,
                        is_devmode,
                        want_devmode,
                        target_revision,
                        ensure_channel,
                    )
                hypervisor.ensure(
                    snap.SnapState.Latest,
                    channel=ensure_channel,
                    devmode=want_devmode,
                )
            elif hypervisor.present and hypervisor.channel != channel:
                resolved = sunbeam_charm.resolve_snap_channel(
                    hypervisor.channel, channel
                )
                if sunbeam_charm.snap_track(
                    hypervisor.channel
                ) != sunbeam_charm.snap_track(resolved):
                    # Track mismatch (major upgrade) — log only; track
                    # moves are driven via the refresh-snap action to
                    # avoid mid-hop downgrades on partially moved fleets.
                    logger.info(
                        "hypervisor snap track mismatch (no swap from hook): "
                        "installed=%s configured=%s",
                        hypervisor.channel,
                        channel,
                    )
                else:
                    # Risk change within the same track (minor upgrade)
                    # — safe to swap to the configured channel.
                    hypervisor.ensure(
                        snap.SnapState.Latest,
                        channel=resolved,
                        devmode=want_devmode,
                    )
            else:
                # Either not present, or present but not latest
                # In both cases, ensure Latest will work
                hypervisor.ensure(
                    snap.SnapState.Latest,
                    channel=channel,
                    devmode=want_devmode,
                )
            self._connect_to_epa_orchestrator()

            # Set network.ovs-managed-by early (e.g. during install) so the
            # snap's configure hook knows the OVS management mode before any
            # relation data is available.  Clamp to "auto" if the value is
            # absent or invalid — _validate_ovs_provider() will block the
            # charm on the next configure_unit run.
            ovs_provider = config("ovs-provider") or "auto"
            if ovs_provider not in _VALID_OVS_PROVIDERS:
                ovs_provider = "auto"
            hypervisor.set(
                {"network.ovs-managed-by": ovs_provider}, typed=True
            )

            # Netplan expects the "ovs-vsctl" alias in order to pick up the
            # snap installation. The other aliases are there for consistency
            # and convenience.
            if not self._is_microovn_present():
                hypervisor.alias("ovs-vsctl", "ovs-vsctl")
                hypervisor.alias("ovs-appctl", "ovs-appctl")
                hypervisor.alias("ovs-dpctl", "ovs-dpctl")
                hypervisor.alias("ovs-ofctl", "ovs-ofctl")
            hypervisor.hold()
        except sunbeam_guard.BlockedExceptionError:
            raise
        except (snap.SnapError, snap.SnapNotFoundError) as e:
            logger.error(
                "An exception occurred when installing openstack-hypervisor. Reason: %s",
                e.message,
            )

            raise SnapInstallationError(
                "openstack-hypervisor installation failed"
            )
        finally:
            if netplan_apply_needed:
                logger.info("System OVS services masked, reapplying netplan.")
                subprocess.run(["netplan", "apply"], check=True)
            else:
                logger.debug(
                    "No OVS changes made, skipping netplan configuration."
                )

    def _connect_to_epa_orchestrator(self):
        """Connect openstack-hypervisor snap plug to epa-orchestrator snap slot."""
        cache = self.get_snap_cache()
        hypervisor = cache["openstack-hypervisor"]

        try:
            epa_orchestrator = cache["epa-orchestrator"]
            if not epa_orchestrator.present:
                logger.info(
                    "epa-orchestrator not installed, skipping connection"
                )
                return
        except snap.SnapNotFoundError:
            logger.info(
                "epa-orchestrator not found in snap cache, skipping connection"
            )
            return

        try:
            # Temporary manual connection and hook trigger until ownership is transferred
            # to Canonical.
            hypervisor.connect(EPA_INFO_PLUG, slot=EPA_INFO_SLOT)
            logger.info(
                "Successfully connected openstack-hypervisor to epa-orchestrator"
            )
            hypervisor.set(
                {
                    "configure-trigger": int(
                        datetime.now(timezone.utc).timestamp()
                    )
                }
            )
            logger.info(
                "Triggered configure hook via snap set on openstack-hypervisor"
            )
        except snap.SnapError as e:
            logger.error(f"Failed to connect to epa-orchestrator: {e.message}")
            raise

    @functools.cache
    def get_snap_cache(self) -> snap.SnapCache:
        """Return snap cache."""
        return snap.SnapCache()

    def _validate_ovs_provider(self) -> None:
        """Block if ovs-provider is set to an invalid value."""
        value = self.model.config.get("ovs-provider", "auto")
        if value not in _VALID_OVS_PROVIDERS:
            raise sunbeam_guard.BlockedExceptionError(
                f"Invalid ovs-provider value '{value}'. "
                "Allowed values: auto, microovn, hypervisor."
            )

    def _check_ovs_provider_immutable(self) -> None:
        """Block if ovs-provider is changed after initial configuration."""
        stored = self._state.ovs_provider
        if stored == "" or stored is None:
            # Not yet committed — first-time configuration, allow any value.
            return
        current = self.model.config.get("ovs-provider", "auto")
        if current != stored:
            raise sunbeam_guard.BlockedExceptionError(
                f"ovs-provider cannot be changed after initial configuration "
                f"(set: '{stored}', requested: '{current}'). "
                "Restore the original value to unblock."
            )

    def configure_unit(self, event) -> None:
        """Run configuration on this unit."""
        self.check_leader_ready()
        self.check_relation_handlers_ready(event)
        config = self.model.config.get
        self._validate_ovs_provider()
        self._check_ovs_provider_immutable()
        self.ensure_snap_present()
        local_ip = get_local_ip_by_default_route()
        try:
            contexts = self.contexts()
            sb_connection_strs = list(
                contexts.ovsdb_cms.db_ingress_sb_connection_strs
            )
            if not sb_connection_strs:
                raise AttributeError(name="ovsdb southbound ingress string")

            snap_data = {
                "compute.cpu-mode": "host-model",
                "compute.spice-proxy-address": config("ip-address")
                or local_ip,
                "compute.cacert": base64.b64encode(
                    contexts.certificates.ca_cert.encode()
                ).decode(),
                "compute.cert": base64.b64encode(
                    contexts.certificates.cert.encode()
                ).decode(),
                "compute.key": base64.b64encode(
                    contexts.certificates.key.encode()
                ).decode(),
                "compute.migration-address": self.migration_address
                or config("ip-address")
                or local_ip,
                "compute.resume-on-boot": config("resume-on-boot"),
                "compute.block-device-allocate-retries": config(
                    "block-device-allocate-retries"
                ),
                "compute.block-device-allocate-retries-interval": config(
                    "block-device-allocate-retries-interval"
                ),
                "compute.pci-device-specs": config("pci-device-specs"),
                "credentials.ovn-metadata-proxy-shared-secret": self.metadata_secret(),
                "identity.admin-role": contexts.identity_credentials.admin_role,
                "identity.auth-url": contexts.identity_credentials.internal_endpoint,
                "identity.password": contexts.identity_credentials.password,
                "identity.project-domain-id": contexts.identity_credentials.project_domain_id,
                "identity.project-domain-name": contexts.identity_credentials.project_domain_name,
                "identity.project-id": contexts.identity_credentials.project_id,
                "identity.project-name": contexts.identity_credentials.project_name,
                "identity.region-name": contexts.identity_credentials.region,
                "identity.user-domain-id": contexts.identity_credentials.user_domain_id,
                "identity.user-domain-name": contexts.identity_credentials.user_domain_name,
                "identity.username": contexts.identity_credentials.username,
                "logging.debug": config("debug"),
                "network.dns-servers": config("dns-servers"),
                "network.ovs-managed-by": config("ovs-provider"),
                "network.ip-address": self.data_address
                or config("ip-address")
                or local_ip,
                "network.ovn-key": base64.b64encode(
                    contexts.certificates.key.encode()
                ).decode(),
                "network.ovn-cert": base64.b64encode(
                    contexts.certificates.cert.encode()
                ).decode(),
                "network.ovn-cacert": base64.b64encode(
                    contexts.certificates.ca_with_chain.encode()
                ).decode(),
                "network.ovn-sb-connection": ",".join(sb_connection_strs),
                "network.physnet-name": config("physnet-name"),
                "node.fqdn": socket.getfqdn(),
                "node.ip-address": config("ip-address") or local_ip,
                "rabbitmq.url": contexts.amqp.transport_url,
                "monitoring.enable": self.enable_monitoring,
                "sev.reserved-host-memory-mb": config(
                    "reserved-host-memory-mb-for-sev"
                ),
            }
        except AttributeError as e:
            raise sunbeam_guard.WaitingExceptionError(
                "Data missing: {}".format(e.name)
            )
        # The old charm used defaults for both provider settings. An unset
        # option must leave the snap's existing value intact on upgrade.
        for option in ("external-bridge", "external-bridge-address"):
            if value := config(option):
                snap_data[f"network.{option}"] = value
        # Handle optional config contexts
        snap_data.update(self._handle_ceph_access(contexts))
        snap_data.update(self._handle_ceilometer_service(contexts))
        snap_data.update(self._handle_nova_service(contexts))
        snap_data.update(self._handle_receive_ca_cert(contexts))
        snap_data.update(self._handle_masakari_service(contexts))
        snap_data.update(self._handle_barbican_service(contexts))
        if self._epa_client.is_available():
            snap_data.update(self._handle_ovs_dpdk())

        self.set_snap_data(snap_data)
        self._state.ovs_provider = self.model.config.get(
            "ovs-provider", "auto"
        )
        self.ensure_services_running()
        self._state.unit_bootstrapped = True

    def _handle_ceph_access(
        self, contexts: sunbeam_core.OPSCharmContexts
    ) -> dict:
        try:
            if contexts.ceph_access.uuid:
                return {
                    "compute.rbd-user": "nova",
                    "compute.rbd-secret-uuid": contexts.ceph_access.uuid,
                    "compute.rbd-key": contexts.ceph_access.key,
                }
        except AttributeError:
            # If the relation has been removed it is probably less disruptive to leave the
            # rbd setting in the snap rather than unsetting them.
            logger.debug("ceph_access relation not integrated")

        return {}

    def _handle_ceilometer_service(
        self, contexts: sunbeam_core.OPSCharmContexts
    ) -> dict:
        try:
            if contexts.ceilometer_service.telemetry_secret:
                return {
                    "telemetry.enable": self.enable_telemetry,
                    "telemetry.publisher-secret": contexts.ceilometer_service.telemetry_secret,
                }
            else:
                return {"telemetry.enable": self.enable_telemetry}
        except AttributeError:
            logger.debug("ceilometer_service relation not integrated")
            return {"telemetry.enable": self.enable_telemetry}

    def _handle_nova_service(
        self, contexts: sunbeam_core.OPSCharmContexts
    ) -> dict:
        config = {}
        try:
            if contexts.nova_service.nova_spiceproxy_url:
                config["compute.spice-proxy-url"] = (
                    contexts.nova_service.nova_spiceproxy_url
                )
            if getattr(contexts.nova_service, "pci_aliases", None):
                config["compute.pci-aliases"] = (
                    contexts.nova_service.pci_aliases
                )
            if getattr(contexts.nova_service, "region", None):
                # Keystone will run in a separate region in multi-region environments.
                # We'll fetch the Nova region from the Nova relation data
                # (also used for non-Keystone API services) and the Keystone region
                # from the identity relation.
                config["identity.region-name"] = contexts.nova_service.region
                config["identity.keystone-region-name"] = (
                    contexts.identity_credentials.region
                    or contexts.nova_service.region
                )
        except AttributeError as e:
            logger.debug(f"Nova service relation not integrated: {str(e)}")

        return config

    def _handle_masakari_service(
        self, contexts: sunbeam_core.OPSCharmContexts
    ) -> dict:
        try:
            return {"masakari.enable": contexts.masakari_service.service_ready}
        except AttributeError:
            logger.info("masakari_service relation not integrated")
            return {"masakari.enable": False}

    def _handle_barbican_service(
        self, contexts: sunbeam_core.OPSCharmContexts
    ) -> dict:
        try:
            return {
                "compute.key-manager-enabled": (
                    contexts.barbican_service.service_ready
                )
            }
        except AttributeError:
            logger.info("barbican_service relation not integrated")
            return {"compute.key-manager-enabled": False}

    def _handle_receive_ca_cert(
        self, context: sunbeam_core.OPSCharmContexts
    ) -> dict:
        if (
            hasattr(context.receive_ca_cert, "ca_bundle")
            and context.receive_ca_cert.ca_bundle
        ):
            return {
                "ca.bundle": base64.b64encode(
                    context.receive_ca_cert.ca_bundle.encode()
                ).decode()
            }

        return {"ca.bundle": None}

    def _get_dpdk_settings_override(self) -> dict:
        # Allow overriding DPDK settings through /etc/sunbeam/dpdk.yaml.
        # The field names should match the charm settings.
        #
        # Example:
        #   dpdk:
        #     dpdk-enabled: true
        #     dpdk-memory: 2048
        #     dpdk-datapath-cores: 4
        #     dpdk-controlplane-cores: 4
        if not os.path.exists(DPDK_CONFIG_OVERRIDE_PATH):
            return {}

        with open(DPDK_CONFIG_OVERRIDE_PATH, "r") as f:
            dpdk_config = yaml.safe_load(f)

        schema = yaml.safe_load(
            io.StringIO(schemas.DPDK_CONFIG_OVERRIDE_SCHEMA)
        )
        try:
            jsonschema.validate(dpdk_config, schema)
        except Exception:
            logger.exception("Invalid DPDK configuration.")
            raise

        return dpdk_config["dpdk"]

    def _core_list_to_bitmask(self, core_list: list) -> str:
        """Convert a list of cpu core ids to a bitmask understood by OVS/DPDK."""
        bitmask = 0
        for core in core_list:
            core = int(core)
            # Perform some sanity checks.
            if core < 0 or core > 2048:
                raise ValueError("Invalid core id: %s", core)
            bitmask += 1 << core
        return hex(bitmask)

    def _bitmask_to_core_list(self, core_bitmask: int) -> list[int]:
        """Convert a cpu id bitmask to a list of cpu ids.

        The reverse of _core_list_to_bitmask.
        """
        idx = 0
        cores = []
        while core_bitmask:
            if core_bitmask % 2:
                cores.append(idx)
            idx += 1
            core_bitmask >>= 1
        return cores

    def _get_dpdk_nics_pci_addresses(self) -> list[str]:
        """Obtain the PCI addresses of the nics used with DPDK."""
        cache = self.get_snap_cache()
        hypervisor = cache["openstack-hypervisor"]
        try:
            dpdk_port_mappings = (
                hypervisor.get("internal.dpdk-port-mappings", typed=True) or {}
            )
        except snap.SnapError as e:
            logger.info("Unable to retrieve dpdk port mappings, error: %s", e)
            return []

        if isinstance(dpdk_port_mappings, str):
            dpdk_port_mappings = json.loads(dpdk_port_mappings)

        dpdk_ports = dpdk_port_mappings.get("ports")
        if not dpdk_ports:
            logger.info("No DPDK ports available.")
            return []

        pci_addresses = []
        for interface_name, port_info in dpdk_ports.items():
            logger.info(
                "Found DPDK port: %s -> %s",
                interface_name,
                port_info["pci_address"],
            )
            pci_addresses.append(port_info["pci_address"])

        return pci_addresses

    def _get_dpdk_numa_nodes(self) -> list[int]:
        """Get the list of NUMA nodes that will be used with DPDK.

        We'll use the list of bridged physical ports to determine
        NUMA placement.
        """
        dpdk_iface_pci_addresses = self._get_dpdk_nics_pci_addresses()

        numa_nodes = []
        for pci_address in dpdk_iface_pci_addresses:
            numa_node = utils.get_pci_numa_node(pci_address)
            if numa_node is not None and numa_node not in numa_nodes:
                logger.info(
                    "Detected DPDK port NUMA node: %s -> %s",
                    pci_address,
                    numa_node,
                )
                numa_nodes.append(numa_node)

        if not numa_nodes:
            logging.info(
                "Couldn't detect NUMA nodes based on the network interfaces. "
                "Using NUMA node 0 for DPDK."
            )
            # We could either:
            # * use NUMA node 0 by default
            # * let EPA provide cores and memory from any NUMA node
            #   * we could end up with cores and memory from different NUMA nodes,
            #     impacting performance
            # * spread the allocation across NUMA nodes
            #   * what if the user requested 2GB of memory and we have 4 numa nodes?
            #   * it's easier/safer to just use NUMA node 0 by default.
            numa_nodes = [0]
        return numa_nodes

    def _allocate_dpdk_cores(
        self, allocation_name: str, core_count: int, dpdk_numa_nodes: list[int]
    ) -> list[int]:
        logger.info(
            "Allocating %s cores, name: %s, numa nodes: %s",
            core_count,
            allocation_name,
            dpdk_numa_nodes,
        )

        dpdk_numa_node_count = len(dpdk_numa_nodes)
        if core_count % dpdk_numa_node_count:
            raise Exception(
                f"Core count ({core_count}) not divisible "
                f"by the number of dpdk numa nodes: {dpdk_numa_node_count}."
            )
        cores: list[int] = []

        numa_architecture = utils.get_cpu_numa_architecture()
        numa_nodes = len(numa_architecture)
        for numa_node in range(numa_nodes):
            if numa_node in dpdk_numa_nodes:
                cores += self._epa_client.allocate_cores(
                    allocation_name,
                    core_count // dpdk_numa_node_count,
                    numa_node,
                )
            else:
                # Clear allocations from other NUMA nodes.
                self._epa_client.allocate_cores(
                    allocation_name,
                    -1,
                    numa_node,
                )
        return cores

    def _clear_dpdk_allocations(self):
        logger.info("Clearing DPDK EPA allocations.")
        numa_architecture = utils.get_cpu_numa_architecture()
        numa_nodes = len(numa_architecture)
        for numa_node in range(numa_nodes):
            self._epa_client.allocate_hugepages(
                EPA_ALLOCATION_OVS_DPDK_HUGEPAGES,
                -1,
                1024 * 1024,
                numa_node,
            )
            self._epa_client.allocate_cores(
                EPA_ALLOCATION_OVS_DPDK_CONTROL_PLANE,
                -1,
                numa_node,
            )
            self._epa_client.allocate_cores(
                EPA_ALLOCATION_OVS_DPDK_DATAPATH,
                -1,
                numa_node,
            )

    def _handle_ovs_dpdk(self) -> dict:
        dpdk_settings_override = self._get_dpdk_settings_override() or {}
        if dpdk_settings_override:
            logger.info(
                "%s provided, overriding DPDK settings: %s",
                DPDK_CONFIG_OVERRIDE_PATH,
                dpdk_settings_override,
            )

        dpdk_config = lambda key: dpdk_settings_override.get(  # noqa: E731
            key, self.model.config.get(key)
        )

        dpdk_enabled = dpdk_config("dpdk-enabled")
        updates = {"network.ovs-dpdk-enabled": dpdk_enabled}
        if not dpdk_enabled:
            logger.info("DPDK disabled.")
            self._clear_dpdk_allocations()
            return updates

        updates["network.dpdk-driver"] = dpdk_config("dpdk-driver")

        datapath_num_cores = dpdk_config("dpdk-datapath-cores")
        cp_num_cores = dpdk_config("dpdk-control-plane-cores")
        total_memory_mb = dpdk_config("dpdk-memory")

        dpdk_numa_nodes = self._get_dpdk_numa_nodes()
        numa_architecture = utils.get_cpu_numa_architecture()
        all_numa_nodes = list(range(len(numa_architecture)))

        logger.info(
            "DPDK configuration: "
            "control plane cores: %s, datapath cores: %s, dpdk memory (MB): %s, "
            "DPDK numa nodes: %s, total numa nodes: %s",
            cp_num_cores,
            datapath_num_cores,
            total_memory_mb,
            dpdk_numa_nodes,
            len(all_numa_nodes),
        )

        if total_memory_mb:
            memory_mb_per_numa_node = int(total_memory_mb) // len(
                dpdk_numa_nodes
            )
            hugepage_size_kb = 1024 * 1024  # 1GB pages
            hugepages_requested = memory_mb_per_numa_node // 1024

            dpdk_numa_memory = []
            for numa_node in all_numa_nodes:
                if numa_node in dpdk_numa_nodes:
                    self._epa_client.allocate_hugepages(
                        EPA_ALLOCATION_OVS_DPDK_HUGEPAGES,
                        hugepages_requested,
                        hugepage_size_kb,
                        numa_node,
                    )
                    dpdk_numa_memory.append(str(memory_mb_per_numa_node))
                else:
                    # Clear allocation.
                    self._epa_client.allocate_hugepages(
                        EPA_ALLOCATION_OVS_DPDK_HUGEPAGES,
                        -1,
                        1024 * 1024,
                        numa_node,
                    )
                    dpdk_numa_memory.append("0")
            updates["network.ovs-memory"] = ",".join(dpdk_numa_memory)

        if cp_num_cores:
            cp_cores = self._allocate_dpdk_cores(
                EPA_ALLOCATION_OVS_DPDK_CONTROL_PLANE,
                cp_num_cores,
                dpdk_numa_nodes,
            )
            updates["network.ovs-lcore-mask"] = self._core_list_to_bitmask(
                cp_cores
            )
        else:
            for numa_node in all_numa_nodes:
                # Clear allocation.
                self._epa_client.allocate_cores(
                    EPA_ALLOCATION_OVS_DPDK_CONTROL_PLANE,
                    -1,
                    numa_node,
                )

        if datapath_num_cores:
            datapath_cores = self._allocate_dpdk_cores(
                EPA_ALLOCATION_OVS_DPDK_DATAPATH,
                datapath_num_cores,
                dpdk_numa_nodes,
            )
            updates["network.ovs-pmd-cpu-mask"] = self._core_list_to_bitmask(
                datapath_cores
            )
        else:
            for numa_node in all_numa_nodes:
                self._epa_client.allocate_cores(
                    EPA_ALLOCATION_OVS_DPDK_DATAPATH,
                    -1,
                    numa_node,
                )

        logger.debug("DPDK snap settings: %s", updates)
        return updates

    def handle_ceilometer_events(self, event: ops.framework.EventBase) -> None:
        """Handle ceilometer events."""
        if isinstance(event, CeilometerConfigChangedEvent):
            self.enable_telemetry = True
            self.configure_charm(event)
        elif isinstance(event, CeilometerServiceGoneAwayEvent):
            self.enable_telemetry = False
            self.configure_charm(event)

    def handle_nova_controller_events(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle nova controller events."""
        if isinstance(event, NovaConfigChangedEvent) or isinstance(
            event, NovaServiceGoneAwayEvent
        ):
            self.configure_charm(event)

    def stop_services(self, relation: Optional[Set[str]]) -> None:
        """Stop services based on relation goneaway event."""
        snap_data = {}
        for relation_ in relation:
            logger.info(f"In stop_services for relation {relation_}")
            if relation_ == "amqp":
                logger.debug("Resetting rabbitmq url")
                snap_data.update({"rabbitmq.url": None})
            elif relation_ == "ovsdb-cms":
                logger.debug("Resetting OVN SB connection")
                snap_data.update({"network.ovn-sb-connection": None})

        if snap_data:
            self.set_snap_data(snap_data)


if __name__ == "__main__":  # pragma: no cover
    ops.main(HypervisorOperatorCharm)
