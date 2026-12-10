#!/usr/bin/env python3
# Copyright 2022 Canonical Ltd.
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

"""Nova Operator Charm.

This charm provide Nova services as part of an OpenStack deployment
"""

import copy
import json
import logging
import socket
import uuid
from typing import (
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
)

import charms.sunbeam_nova_compute_operator.v0.cloud_compute as cloud_compute
import ops
import ops.framework
import ops.model
import ops_sunbeam.charm as sunbeam_charm
import ops_sunbeam.config_contexts as sunbeam_ctxts
import ops_sunbeam.container_handlers as sunbeam_chandlers
import ops_sunbeam.core as sunbeam_core
import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.tracing as sunbeam_tracing
import pydantic
from charms.nova_k8s.v0.nova_service import (
    NovaConfigRequestEvent,
    NovaServiceProvides,
)
from charms.traefik_k8s.v2.ingress import (
    DataValidationError,
    IngressHealthCheck,
    IngressPerAppRequirer,
    IngressRequirerAppData,
)
from ops.pebble import (
    ExecError,
)
from sunbeam_vendor_data_contract import relation as vendor_data_relation
from sunbeam_vendor_data_contract import (
    vendor_data,
)

logger = logging.getLogger(__name__)

NOVA_WSGI_CONTAINER = "nova-api"
NOVA_SCHEDULER_CONTAINER = "nova-scheduler"
NOVA_CONDUCTOR_CONTAINER = "nova-conductor"
NOVA_SPICEPROXY_CONTAINER = "nova-spiceproxy"
NOVA_API_INGRESS_NAME = "nova"
NOVA_SPICEPROXY_INGRESS_NAME = "nova-spiceproxy"
NOVA_SPICEPROXY_INGRESS_PORT = 6082
NOVA_METADATA_PORT = 8775
NOVA_METADATA_INGRESS_SUFFIX = "-metadata"

VENDOR_DATA_RELATION = "vendor-data"
NOVA_SERVICE_RELATION = "nova-service"
VENDOR_DATA_DATABAG_KEY = "vendor-data"
VENDOR_DATA_SECRET_LABEL = "vendor-data-credential"
VENDOR_DATA_SECRET_ID_KEY = "vendor-data-credential-secret-id"
VENDOR_DATA_PUBLISHED_KEY = "vendor-data-published-payload"
VENDOR_DATA_CA_PATH = "/usr/local/share/ca-certificates/ca-bundle.pem"
VENDOR_DATA_STATIC_PATH = "/etc/nova/vendor_data.json"
VENDOR_DATA_DISABLED_REVISION = "disabled"


@sunbeam_tracing.trace_type
class NovaWSGIPebbleHandler(sunbeam_chandlers.WSGIPebbleHandler):
    """Pebble handler for Nova API container."""

    def init_service(self, context: sunbeam_core.OPSCharmContexts) -> None:
        """Enable and start WSGI service."""
        container = self.charm.unit.get_container(self.container_name)
        for site in ("nova-api", "nova-api-metadata"):
            try:
                process = container.exec(["a2dissite", site], timeout=5 * 60)
                out, warnings = process.wait_output()
                if warnings:
                    for line in warnings.splitlines():
                        logger.warning("a2dissite warn: %s", line.strip())
                logging.debug(f"Output from a2dissite: \n{out}")
            except ops.pebble.ExecError:
                logger.exception("Failed to disable %s site in apache", site)
        super().init_service(context)


@sunbeam_tracing.trace_type
class WSGINovaMetadataConfigContext(sunbeam_ctxts.ConfigContext):
    """Configuration context for WSGI configuration."""

    def context(self) -> dict:
        """WSGI configuration options."""
        return {
            "name": self.charm.service_name,
            "public_port": 8775,
            "user": self.charm.service_user,
            "group": self.charm.service_group,
            "wsgi_admin_script": "/usr/bin/nova-metadata-wsgi",
            "wsgi_public_script": "/usr/bin/nova-metadata-wsgi",
            "error_log": "/dev/stdout",
            "custom_log": "/dev/stdout",
        }


@sunbeam_tracing.trace_type
class NovaConfigContext(sunbeam_ctxts.ConfigContext):
    """Configuration context for Nova configuration."""

    def context(self) -> dict:
        """Nova configuration options."""
        config = self.charm.model.config
        ctxt = {}

        aliases = json.loads(config.get("pci-aliases") or "[]")
        ctxt["pci_aliases"] = [
            json.dumps(alias, sort_keys=True) for alias in aliases
        ]
        ctxt["metadata_proxy_shared_secret"] = (
            self.charm.get_shared_metadatasecret()
        )

        return ctxt


@sunbeam_tracing.trace_type
class VendorDataConfigContext(sunbeam_ctxts.ConfigContext):
    """Render Nova's dynamic vendor-data configuration."""

    def context(self) -> dict:
        """Vendor-data options for nova.conf and the static JSON file."""
        handler = getattr(self.charm, "vendor_data", None)
        provider = handler.provider if handler else None
        credential = handler.credential if handler else None
        static_data = handler.static_data if handler else None

        dynamic = provider.get("dynamic") if provider else None
        auth_url = self._auth_url() if dynamic else ""
        ca_bundle = self._ca_bundle()

        targets = ""
        connect_timeout = 0
        read_timeout = 0
        failure_fatal = False
        ca_fingerprints: List[str] = []
        if dynamic:
            targets = ",".join(
                f"{name}@{url}"
                for name, url in sorted(dynamic["targets"].items())
            )
            connect_timeout = dynamic["connect_timeout"]
            read_timeout = dynamic["read_timeout"]
            failure_fatal = dynamic["failure_fatal"]
            ca_fingerprints = dynamic.get("ca_fingerprints", [])

        ca_ready = vendor_data.bundle_has_fingerprints(
            ca_bundle, ca_fingerprints
        )
        dynamic_enabled = bool(
            dynamic and credential and auth_url and ca_ready
        )
        static_enabled = static_data is not None
        enabled = dynamic_enabled or static_enabled

        ssl_certfile = ""
        if dynamic_enabled and ca_fingerprints:
            ssl_certfile = VENDOR_DATA_CA_PATH

        if dynamic_enabled:
            providers = "StaticJSON, DynamicJSON"
        elif static_enabled:
            providers = "StaticJSON"
        else:
            providers = ""

        static_json = (
            json.dumps(
                static_data,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
            )
            if static_enabled
            else "{}"
        )

        return {
            "enabled": enabled,
            "providers": providers,
            "dynamic_enabled": dynamic_enabled,
            "static_enabled": static_enabled,
            "dynamic_targets": targets,
            "connect_timeout": connect_timeout,
            "read_timeout": read_timeout,
            "failure_fatal": failure_fatal,
            "ca_fingerprints": ca_fingerprints,
            "ssl_certfile": ssl_certfile,
            "static_json": static_json,
            "auth_url": auth_url if dynamic_enabled else "",
            "application_credential_id": (
                credential.credential_id if dynamic_enabled else ""
            ),
            "application_credential_secret": (
                credential.credential_secret if dynamic_enabled else ""
            ),
            "ca_bundle": ca_bundle,
        }

    def _ca_bundle(self) -> str:
        handler = getattr(self.charm, "receive_ca_cert", None)
        if handler is None:
            return ""
        try:
            return handler.context().get("ca_bundle", "")
        except Exception:
            logger.debug("Unable to read CA bundle", exc_info=True)
            return ""

    def _auth_url(self) -> str:
        handler = getattr(self.charm, "id_svc", None)
        if handler is None:
            return ""
        try:
            ctx = handler.context()
        except Exception:
            logger.debug("Unable to read identity-service data", exc_info=True)
            return ""
        if ctx.get("admin_auth_url"):
            return ctx["admin_auth_url"]
        if ctx.get("internal_auth_url"):
            return ctx["internal_auth_url"]
        # Fail closed: host/protocol fields without an explicit auth URL
        # cannot produce a valid Keystone v3 endpoint (the versioned path
        # is mandatory), so dynamic lookup is disabled until the identity
        # relation provides a full auth URL.
        return ""


@sunbeam_tracing.trace_type
class VendorDataRequiresHandler(sunbeam_rhandlers.RelationHandler):
    """Handle the openstack_vendor_data relation on the consumer side."""

    def setup_event_handler(self) -> ops.Object:
        """Configure vendor-data relation event handlers."""
        logger.debug("Setting up vendor-data event handler")
        vd = vendor_data_relation.VendorDataRequires(
            self.charm, self.relation_name
        )
        self.framework.observe(vd.on.provider_changed, self._on_changed)
        self.framework.observe(vd.on.goneaway, self._on_goneaway)
        return vd

    def context(self) -> dict:
        """Export no relation context; the config context reads the data."""
        return {}

    def _on_changed(self, event: ops.framework.EventBase) -> None:
        logger.debug("Vendor-data provider configuration changed")
        self.charm._vendor_data_goneaway = False
        self.callback_f(event)

    def _on_goneaway(self, event: ops.framework.EventBase) -> None:
        logger.debug("Vendor-data relation departed or broken")
        # Relation data may remain readable while the broken event is
        # processed, so force the configuration to be withdrawn.
        self.charm._vendor_data_goneaway = True
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Whether a valid provider configuration is available."""
        provider = self.provider
        if provider is None:
            return False
        dynamic = provider.get("dynamic")
        if dynamic:
            expected = dynamic.get("ca_fingerprints") or []
            if expected and not vendor_data.bundle_has_fingerprints(
                self._ca_bundle(), expected
            ):
                return False
        return True

    def _ca_bundle(self) -> str:
        handler = getattr(self.charm, "receive_ca_cert", None)
        if handler is None:
            return ""
        try:
            return handler.context().get("ca_bundle", "")
        except Exception:
            logger.debug("Unable to read CA bundle", exc_info=True)
            return ""

    def _cached_provider_payload(self) -> str:
        """Return the last valid provider value cached in charm state."""
        return getattr(self.charm._state, "vendor_data_provider", "")

    def _set_cached_provider_payload(self, payload: str) -> None:
        if self._cached_provider_payload() != payload:
            self.charm._state.vendor_data_provider = payload

    def _cached_provider(self) -> Optional[Dict]:
        payload = self._cached_provider_payload()
        if not payload:
            return None
        try:
            return vendor_data.deserialize_vendor_data(payload)
        except vendor_data.VendorDataError:
            return None

    @property
    def provider(self) -> Optional[Dict]:
        """Return the validated provider configuration, if available.

        Invalid or oversized values are rejected at receipt.  The previous
        valid configuration is retained so that a failed publication does
        not disable an already approved configuration.
        """
        if getattr(self.charm, "_vendor_data_goneaway", False):
            self._set_cached_provider_payload("")
            return None
        try:
            raw = self.interface.raw_provider
        except ops.model.ModelError as exc:
            # A dying relation denies data access; treat it as withdrawn.
            logger.debug("Unable to read vendor-data relation data: %s", exc)
            raw = None
        if not raw:
            self._set_cached_provider_payload("")
            return None
        try:
            provider = self.interface.provider
        except vendor_data.VendorDataError as exc:
            logger.warning(
                "Ignoring invalid vendor-data value, keeping the last "
                "valid configuration: %s",
                exc,
            )
            self.status.set(
                ops.model.BlockedStatus(
                    f"Ignoring invalid vendor-data value: {exc}"
                )
            )
            return self._cached_provider()
        if provider is not None:
            self._set_cached_provider_payload(
                vendor_data.serialize_vendor_data(provider)
            )
            self.status.set(ops.model.ActiveStatus(""))
        return provider

    @property
    def credential(self) -> Optional[vendor_data.VendorDataCredential]:
        """Return the provider credential, if readable."""
        provider = self.provider
        dynamic = provider.get("dynamic") if provider else None
        secret_id = dynamic.get("credential_secret_id") if dynamic else None
        if not secret_id:
            return None
        try:
            secret = self.model.get_secret(id=secret_id)
            return vendor_data_relation.read_credential(secret)
        except (vendor_data.VendorDataError, ops.model.ModelError) as exc:
            logger.warning("Unable to read vendor-data credential: %s", exc)
            return None

    @property
    def static_data(self) -> Optional[Dict]:
        """Return the decoded static vendor data, if available."""
        provider = self.provider
        static = provider.get("static") if provider else None
        if not static:
            return None
        try:
            return vendor_data.deserialize_static(static["data"])
        except vendor_data.VendorDataError as exc:
            logger.warning("Unable to decode static vendor data: %s", exc)
            return None


class NovaMetadataIngressRequirer(IngressPerAppRequirer):
    """Ingress requirer that publishes a distinct metadata route name."""

    def _publish_app_data(self, scheme, port, relation):
        """Publish metadata ingress requirements."""
        app_databag = relation.data[self.app]
        if not scheme:
            scheme = self._get_scheme()

        try:
            IngressRequirerAppData(
                model=self.model.name,
                name=f"{self.model.app.name}{NOVA_METADATA_INGRESS_SUFFIX}",
                scheme=scheme,
                port=port,
                strip_prefix=self._strip_prefix,
                redirect_https=self._redirect_https,
                healthcheck_params=(
                    IngressHealthCheck(**self.healthcheck_params)
                    if self.healthcheck_params
                    else None
                ),
            ).dump(app_databag)
            # Older traefik-k8s ingress providers still validate host in the
            # application databag.
            app_databag["host"] = json.dumps(socket.getfqdn())
        except pydantic.ValidationError as exc:
            msg = "failed to validate metadata ingress app data"
            logger.info(msg, exc_info=True)
            raise DataValidationError(msg) from exc


@sunbeam_tracing.trace_type
class NovaMetadataIngressHandler(sunbeam_rhandlers.RelationHandler):
    """Handler for Nova metadata ingress."""

    interface: NovaMetadataIngressRequirer

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for metadata ingress."""
        logger.debug("Setting up Nova metadata ingress handler")
        interface = sunbeam_tracing.trace_type(NovaMetadataIngressRequirer)(
            self.charm,
            self.relation_name,
            port=NOVA_METADATA_PORT,
            strip_prefix=True,
            scheme="http",
            healthcheck_params={"path": "/"},
        )
        self.framework.observe(interface.on.ready, self._on_ready)
        self.framework.observe(interface.on.revoked, self._on_revoked)
        return interface

    def _on_ready(self, event) -> None:
        """Handle metadata ingress ready events."""
        if self.url:
            self.callback_f(event)

    def _on_revoked(self, event) -> None:
        """Handle metadata ingress revoked events."""
        self.callback_f(event)
        if self.mandatory:
            self.status.set(ops.model.BlockedStatus("integration missing"))

    def update_relation_data(self):
        """Publish metadata ingress requirements outside relation events."""
        if not self.charm.unit.is_leader():
            return
        if not self.charm.model.relations.get(self.relation_name):
            return
        self.interface.provide_ingress_requirements(port=NOVA_METADATA_PORT)

    @property
    def ready(self) -> bool:
        """Whether metadata ingress is ready."""
        try:
            return bool(self.interface.url)
        except DataValidationError:
            logger.debug("Failed to fetch metadata ingress URL", exc_info=True)
            return False

    @property
    def url(self) -> str | None:
        """Return the metadata ingress URL."""
        if not self.ready:
            return None
        return self.interface.url


@sunbeam_tracing.trace_type
class NovaSchedulerPebbleHandler(sunbeam_chandlers.ServicePebbleHandler):
    """Pebble handler for Nova scheduler."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.enable_service_check = True

    def get_layer(self) -> dict:
        """Nova Scheduler service layer.

        :returns: pebble layer configuration for scheduler service
        :rtype: dict
        """
        return {
            "summary": "nova scheduler layer",
            "description": "pebble configuration for nova services",
            "services": {
                "nova-scheduler": {
                    "override": "replace",
                    "summary": "Nova Scheduler",
                    "command": "nova-scheduler",
                    "user": "nova",
                    "group": "nova",
                }
            },
        }

    def default_container_configs(
        self,
    ) -> List[sunbeam_core.ContainerConfigFile]:
        """Container configurations for handler."""
        return [
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/nova.conf",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/usr/local/share/ca-certificates/ca-bundle.pem",
                "root",
                "nova",
                0o640,
            ),
        ]

    @property
    def service_ready(self) -> bool:
        """Determine whether the service the container provides is running."""
        if self.enable_service_check:
            logging.debug("Service checks enabled for nova scheduler")
            return super().service_ready
        else:
            logging.debug("Service checks disabled for nova scheduler")
            return self.pebble_ready


@sunbeam_tracing.trace_type
class NovaConductorPebbleHandler(sunbeam_chandlers.ServicePebbleHandler):
    """Pebble handler for Nova Conductor container."""

    def get_layer(self):
        """Nova Conductor service.

        :returns: pebble service layer configuration for conductor service
        :rtype: dict
        """
        return {
            "summary": "nova conductor layer",
            "description": "pebble configuration for nova services",
            "services": {
                "nova-conductor": {
                    "override": "replace",
                    "summary": "Nova Conductor",
                    "command": "nova-conductor",
                    "user": "nova",
                    "group": "nova",
                }
            },
            "checks": {
                "nova-conductor-alive": {
                    "override": "replace",
                    "level": "alive",
                    "exec": {"command": "pgrep -f nova-conductor"},
                    "period": "10s",
                    "threshold": 3,
                },
            },
        }

    def default_container_configs(
        self,
    ) -> List[sunbeam_core.ContainerConfigFile]:
        """Container configurations for handler."""
        return [
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/nova.conf",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/usr/local/share/ca-certificates/ca-bundle.pem",
                "root",
                "nova",
                0o640,
            ),
        ]


@sunbeam_tracing.trace_type
class NovaSpiceProxyPebbleHandler(sunbeam_chandlers.ServicePebbleHandler):
    """Pebble handler for Nova spice proxy."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.enable_service_check = True

    def get_layer(self) -> dict:
        """Nova Scheduler service layer.

        :returns: pebble layer configuration for scheduler service
        :rtype: dict
        """
        return {
            "summary": "nova spice proxy layer",
            "description": "pebble configuration for nova services",
            "services": {
                "nova-spiceproxy": {
                    "override": "replace",
                    "summary": "Nova Spice Proxy",
                    "command": "nova-spicehtml5proxy --use-syslog",
                    "user": "nova",
                    "group": "nova",
                },
            },
        }

    def default_container_configs(
        self,
    ) -> List[sunbeam_core.ContainerConfigFile]:
        """Container configurations for handler."""
        return [
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/nova.conf",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/usr/local/share/ca-certificates/ca-bundle.pem",
                "root",
                "nova",
                0o640,
            ),
        ]

    @property
    def service_ready(self) -> bool:
        """Determine whether the service the container provides is running."""
        if self.enable_service_check:
            logging.debug("Service checks enabled for nova spice proxy")
            return super().service_ready
        else:
            logging.debug("Service checks disabled for nova spice proxy")
            return self.pebble_ready


@sunbeam_tracing.trace_type
class CloudComputeRequiresHandler(sunbeam_rhandlers.RelationHandler):
    """Handles the cloud-compute relation on the requires side."""

    def __init__(
        self,
        charm: ops.charm.CharmBase,
        relation_name: str,
        region: str,
        callback_f: Callable,
        mandatory: bool = False,
    ):
        """Constructor for CloudComputeRequiresHandler.

        Creates a new CloudComputeRequiresHandler that handles initial
        events from the relation and invokes the provided callbacks based on
        the event raised.

        :param charm: the Charm class the handler is for
        :type charm: ops.charm.CharmBase
        :param relation_name: the relation the handler is bound to
        :type relation_name: str
        :param region: the region the nova services are configured for
        :type region: str
        :param callback_f: the function to call when the nodes are connected
        :type callback_f: Callable
        :param mandatory: flag to determine if relation handler is mandatory
        :type mandatory: bool
        """
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.region = region

    def setup_event_handler(self):
        """Configure event handlers for the cloud-compute service relation."""
        logger.debug("Setting up cloud-compute event handler")
        compute_service = sunbeam_tracing.trace_type(
            cloud_compute.CloudComputeRequires
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            compute_service.on.compute_nodes_connected,
            self._compute_nodes_connected,
        )
        self.framework.observe(
            compute_service.on.compute_nodes_ready,
            self._compute_nodes_connected,
        )
        return compute_service

    def _compute_nodes_connected(self, event) -> None:
        """Handles cloud-compute change events."""
        # Ready is only emitted when the interface considers
        # that the relation is complete (indicated by an availability zone)
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Interface ready for use."""
        return True


@sunbeam_tracing.trace_type
class NovaServiceProvidesHandler(sunbeam_rhandlers.RelationHandler):
    """Handler for nova service relation."""

    def setup_event_handler(self):
        """Configure event handlers for nova service relation."""
        logger.debug("Setting up Nova service event handler")
        svc = sunbeam_tracing.trace_type(NovaServiceProvides)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.config_request,
            self._on_config_request,
        )
        return svc

    def _on_config_request(self, event: NovaConfigRequestEvent) -> None:
        """Handle Config request event."""
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True


@sunbeam_tracing.trace_sunbeam_charm
class NovaOperatorCharm(sunbeam_charm.OSBaseOperatorAPICharm):
    """Charm the service."""

    _state = ops.framework.StoredState()
    service_name = "nova-api"
    wsgi_admin_script = "/usr/bin/nova-api-wsgi"
    wsgi_public_script = "/usr/bin/nova-api-wsgi"
    shared_metadata_secret_key = "shared-metadata-secret"
    metadata_proxy_secret_key = "metadata-proxy-shared-secret"

    def __init__(self, framework):
        super().__init__(framework)
        self.traefik_route_public = None
        self.traefik_route_internal = None
        self.metadata_ingress = None
        self._vendor_data_goneaway = False
        self.framework.observe(
            self.on.update_status,
            self._on_update_status,
        )
        self.framework.observe(
            self.on.peers_relation_created, self._on_peer_relation_created
        )
        self.framework.observe(
            self.on["peers"].relation_departed, self._on_peer_relation_departed
        )
        self.framework.observe(
            self.on.nova_conductor_pebble_check_recovered,
            self._on_nova_conductor_check_recovered,
        )
        self.framework.observe(
            self.on.rpc_cache_refresh_action,
            self._on_rpc_cache_refresh_action,
        )

    def _on_rpc_cache_refresh_action(self, event: ops.ActionEvent) -> None:
        """SIGHUP nova-conductor to clear the cached RPC version cap."""
        container = self.unit.get_container(NOVA_CONDUCTOR_CONTAINER)
        if not container.can_connect():
            event.fail("nova-conductor container not ready")
            return
        logger.info(
            "rpc-cache-refresh: SIGHUP nova-conductor on unit %s",
            self.unit.name,
        )
        try:
            container.exec(["pkill", "-HUP", "-f", "nova-conductor"]).wait()
        except ExecError as e:
            logger.error("rpc-cache-refresh failed: %s", e)
            event.fail(f"Failed to SIGHUP nova-conductor: {e}")
            return
        event.set_results({"result": "nova-conductor RPC cache refreshed"})

    def _on_nova_conductor_check_recovered(
        self, event: ops.framework.EventBase
    ) -> None:
        """Re-run charm configuration when nova-conductor recovers.

        Nova-conductor can crash immediately on first start if the placement
        endpoint is temporarily unavailable (e.g. traefik route not yet
        propagated).  Once pebble's backoff restarts the service successfully
        the alive check recovers, firing this event so the charm can complete
        its bootstrap.
        """
        self.configure_charm(event)

    def _on_update_status(self, event: ops.framework.EventBase) -> None:
        """Reconcile periodically, retrying transient secret failures."""
        self.configure_charm(event)

    def _on_peer_relation_created(
        self, event: ops.framework.EventBase
    ) -> None:
        logger.info("Setting peer unit data")
        self.peers.set_unit_data({"host": socket.getfqdn()})

    def _on_peer_relation_departed(
        self, event: ops.framework.EventBase
    ) -> None:
        self.handle_traefik_ready(event)

    @property
    def db_sync_cmds(self) -> List[List[str]]:
        """DB sync commands for Nova operator."""
        # we must provide the database connection for the cell database,
        # because the database credentials are different to the main database.
        # If we don't provide them:
        # > If you don't specify --database_connection then nova-manage will
        # > use the [database]/connection value from your config file,
        # > and mangle the database name to have a _cell0 suffix.
        # https://docs.openstack.org/nova/yoga/admin/cells.html#configuring-a-new-deployment
        cell_database = self.dbs["cell-database"].context()["connection"]
        return [
            ["sudo", "-u", "nova", "nova-manage", "api_db", "sync"],
            [
                "sudo",
                "-u",
                "nova",
                "nova-manage",
                "cell_v2",
                "map_cell0",
                "--database_connection",
                cell_database,
            ],
            ["sudo", "-u", "nova", "nova-manage", "db", "sync"],
            ["/root/cell_create_wrapper.sh", "cell1"],
        ]

    @property
    def service_conf(self) -> str:
        """Service default configuration file."""
        return "/etc/nova/nova.conf"

    @property
    def service_user(self) -> str:
        """Service user file and directory ownership."""
        return "nova"

    @property
    def service_group(self) -> str:
        """Service group file and directory ownership."""
        return "nova"

    @property
    def service_endpoints(self):
        """Service endpoints for Nova."""
        return [
            {
                "service_name": "nova",
                "type": "compute",
                "description": "OpenStack Compute",
                "internal_url": f"{self.internal_url}/v2.1",
                "public_url": f"{self.public_url}/v2.1",
                "admin_url": f"{self.admin_url}/v2.1",
            }
        ]

    @property
    def default_public_ingress_port(self):
        """Default port for service ingress."""
        return 8774

    @property
    def nova_metadata_url(self) -> str | None:
        """URL for accessing Nova metadata API from compute nodes."""
        if self.metadata_ingress:
            return self.metadata_ingress.url
        return None

    def open_ports(self):
        """Register Nova API and metadata ports in the underlying cloud."""
        super().open_ports()
        self.unit.open_port("tcp", NOVA_METADATA_PORT)

    @property
    def nova_spiceproxy_public_url(self) -> str | None:
        """URL for accessing public endpoint for nova spiceproxy service."""
        if self.traefik_route_public and self.traefik_route_public.ready:
            scheme = self.traefik_route_public.interface.scheme
            external_host = self.traefik_route_public.interface.external_host
            public_url = (
                f"{scheme}://{external_host}/{self.model.name}"
                f"-{NOVA_SPICEPROXY_INGRESS_NAME}/spice_auto.html?path=/"
                f"{self.model.name}-{NOVA_SPICEPROXY_INGRESS_NAME}"
            )
            return public_url
        elif self.traefik_route_internal and self.traefik_route_internal.ready:
            scheme = self.traefik_route_internal.interface.scheme
            external_host = self.traefik_route_internal.interface.external_host
            internal_url = (
                f"{scheme}://{external_host}/{self.model.name}"
                f"-{NOVA_SPICEPROXY_INGRESS_NAME}/spice_auto.html?path=/"
                f"{self.model.name}-{NOVA_SPICEPROXY_INGRESS_NAME}"
            )
            return internal_url

        return None

    @property
    def databases(self) -> Mapping[str, str]:
        """Databases needed to support this charm.

        Need to override the default
        because we're registering multiple databases.
        """
        return {
            "database": "nova",
            "api-database": "nova_api",
            "cell-database": "nova_cell0",
        }

    def get_pebble_handlers(
        self,
    ) -> List[sunbeam_chandlers.ServicePebbleHandler]:
        """Pebble handlers for operator."""
        pebble_handlers = [
            NovaWSGIPebbleHandler(
                self,
                NOVA_WSGI_CONTAINER,
                self.service_name,
                self.container_configs,
                self.template_dir,
                self.configure_charm,
                f"wsgi-{self.service_name}",
            ),
            NovaSchedulerPebbleHandler(
                self,
                NOVA_SCHEDULER_CONTAINER,
                "nova-scheduler",
                [],
                self.template_dir,
                self.configure_charm,
            ),
            NovaConductorPebbleHandler(
                self,
                NOVA_CONDUCTOR_CONTAINER,
                "nova-conductor",
                [],
                self.template_dir,
                self.configure_charm,
            ),
            NovaSpiceProxyPebbleHandler(
                self,
                NOVA_SPICEPROXY_CONTAINER,
                "nova-spiceproxy",
                [],
                self.template_dir,
                self.configure_charm,
            ),
        ]
        return pebble_handlers

    def get_relation_handlers(
        self, handlers: List[sunbeam_rhandlers.RelationHandler] = None
    ) -> List[sunbeam_rhandlers.RelationHandler]:
        """Relation handlers for operator."""
        handlers = super().get_relation_handlers(handlers or [])
        if self.can_add_handler("cloud-compute", handlers):
            self.compute_nodes = CloudComputeRequiresHandler(
                self,
                "cloud-compute",
                self.model.config["region"],
                self.register_compute_nodes,
            )
            handlers.append(self.compute_nodes)

        if self.can_add_handler("nova-service", handlers):
            self.config_svc = NovaServiceProvidesHandler(
                self,
                "nova-service",
                self.set_config_from_event,
            )
            handlers.append(self.config_svc)

        if self.can_add_handler(VENDOR_DATA_RELATION, handlers):
            self.vendor_data = VendorDataRequiresHandler(
                self,
                VENDOR_DATA_RELATION,
                self.configure_charm,
            )
            handlers.append(self.vendor_data)

        if self.can_add_handler("ingress-metadata", handlers):
            self.metadata_ingress = NovaMetadataIngressHandler(
                self,
                "ingress-metadata",
                self.configure_charm,
                "ingress-metadata" in self.mandatory_relations,
            )
            handlers.append(self.metadata_ingress)

        self.traefik_route_public = sunbeam_rhandlers.TraefikRouteHandler(
            self,
            "traefik-route-public",
            self.handle_traefik_ready,
            "traefik-route-public" in self.mandatory_relations,
            [NOVA_API_INGRESS_NAME, NOVA_SPICEPROXY_INGRESS_NAME],
        )
        handlers.append(self.traefik_route_public)
        self.traefik_route_internal = sunbeam_rhandlers.TraefikRouteHandler(
            self,
            "traefik-route-internal",
            # NOTE: self.configure_charm will call self.handle_traefik_ready.
            self.configure_charm,
            "traefik-route-internal" in self.mandatory_relations,
            [NOVA_API_INGRESS_NAME, NOVA_SPICEPROXY_INGRESS_NAME],
        )
        handlers.append(self.traefik_route_internal)
        self.placement_svc = sunbeam_rhandlers.ServiceReadinessRequiresHandler(
            self,
            "placement",
            self.configure_charm,
            "placement" in self.mandatory_relations,
        )
        handlers.append(self.placement_svc)

        return handlers

    @property
    def config_contexts(self) -> List[sunbeam_ctxts.ConfigContext]:
        """Generate list of configuration adapters for the charm."""
        _cadapters = super().config_contexts
        _cadapters.extend(
            [
                WSGINovaMetadataConfigContext(
                    self,
                    "wsgi_nova_metadata",
                ),
                NovaConfigContext(self, "nova"),
                VendorDataConfigContext(self, "vendordata"),
            ]
        )
        return _cadapters

    @property
    def container_configs(self) -> List[sunbeam_core.ContainerConfigFile]:
        """Container configuration files for the service."""
        _cconfigs = [
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/nova.conf",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/api_audit_map.conf",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/etc/nova/api-paste.ini",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/usr/local/share/ca-certificates/ca-bundle.pem",
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                VENDOR_DATA_STATIC_PATH,
                "root",
                "nova",
                0o640,
            ),
            sunbeam_core.ContainerConfigFile(
                "/root/cell_create_wrapper.sh", "root", "root", 0o755
            ),
        ]
        return _cconfigs

    @property
    def traefik_config(self) -> dict:
        """Config to publish to traefik."""
        model = self.model.name
        router_cfg = {}
        # Add routers for both nova-api and nova-spiceproxy
        # Rename router tls and add priority as workaround for
        # bug https://github.com/canonical/traefik-k8s-operator/issues/335
        router_cfg.update(
            {
                f"juju-{model}-{NOVA_SPICEPROXY_INGRESS_NAME}-router": {
                    "rule": f"PathPrefix(`/{model}-{NOVA_SPICEPROXY_INGRESS_NAME}`)",
                    "middlewares": [
                        "custom-stripprefix",
                        "custom-wsheaders-http",
                    ],
                    "service": f"juju-{model}-{NOVA_SPICEPROXY_INGRESS_NAME}-service",
                    "entryPoints": ["web"],
                },
                f"juju-{model}-{NOVA_SPICEPROXY_INGRESS_NAME}-router-https": {
                    "rule": f"PathPrefix(`/{model}-{NOVA_SPICEPROXY_INGRESS_NAME}`)",
                    "middlewares": [
                        "custom-stripprefix",
                        "custom-wsheaders-https",
                    ],
                    "service": f"juju-{model}-{NOVA_SPICEPROXY_INGRESS_NAME}-service",
                    "entryPoints": ["websecure"],
                    "tls": {},
                    "priority": 100,
                },
            }
        )

        # Add middlewares to nova-spiceproxy
        middleware_cfg = {
            "custom-stripprefix": {
                "stripPrefix": {
                    "prefixes": [f"/{model}-{NOVA_SPICEPROXY_INGRESS_NAME}"],
                    "forceSlash": False,
                }
            },
            "custom-wsheaders-http": {
                "headers": {
                    "customRequestHeaders": {"X-Forwarded-Proto": "http"}
                }
            },
            "custom-wsheaders-https": {
                "headers": {
                    "customRequestHeaders": {"X-Forwarded-Proto": "https"}
                }
            },
        }

        # Get host key value from all units
        hosts = self.peers.get_all_unit_values(
            key="host", include_local_unit=True
        )
        spice_lb_servers = [
            {"url": f"http://{host}:{NOVA_SPICEPROXY_INGRESS_PORT}"}
            for host in hosts
        ]
        # Add services for heat-api and heat-api-cfn
        service_cfg = {
            f"juju-{model}-{NOVA_SPICEPROXY_INGRESS_NAME}-service": {
                "loadBalancer": {"servers": spice_lb_servers},
            },
        }

        config = {
            "http": {
                "routers": router_cfg,
                "middlewares": middleware_cfg,
                "services": service_cfg,
            },
        }
        return config

    def get_shared_metadatasecret(self) -> str | None:
        """Return the shared metadata secret."""
        secret_id = self.leader_get(self.shared_metadata_secret_key)
        if not secret_id:
            return None

        try:
            secret = self.model.get_secret(id=secret_id)
            return secret.get_content(refresh=True).get(
                self.metadata_proxy_secret_key
            )
        except ops.model.ModelError:
            logger.exception("Failed to retrieve metadata proxy secret")
            return None

    def get_shared_metadatasecret_id(self) -> str | None:
        """Return the shared metadata Juju secret ID."""
        return self.leader_get(self.shared_metadata_secret_key)

    def set_shared_metadatasecret(self) -> None:
        """Store the shared metadata secret in Juju secret storage."""
        if self.leader_get(self.shared_metadata_secret_key):
            return

        secret = self.model.app.add_secret(
            {self.metadata_proxy_secret_key: str(uuid.uuid4())},
            label=self.shared_metadata_secret_key,
        )
        self.leader_set({self.shared_metadata_secret_key: secret.id})

    def grant_shared_metadatasecret(self, relation: ops.Relation) -> None:
        """Grant the shared metadata secret to a relation."""
        if not self.unit.is_leader():
            logger.debug(
                "Unit is not leader, cannot grant access to metadata secret"
            )
            return
        secret_id = self.get_shared_metadatasecret_id()
        if not secret_id:
            return

        secret = self.model.get_secret(id=secret_id)
        secret.grant(relation)

    def register_compute_nodes(self, event: ops.framework.EventBase) -> None:
        """Register compute nodes when the event is received.

        :param event: the event that new compute nodes are available.
        :type event: ops.framework.EventBase
        :return: None
        """
        logger.debug("register_compute_nodes event received")
        if not self.bootstrapped():
            logger.debug("Event received while not bootstrapped, deferring")
            event.defer()
            return

        if not self.unit.is_leader():
            logger.debug("Unit is not the current leader")
            return

        handler = self.get_named_pebble_handler(NOVA_CONDUCTOR_CONTAINER)
        # TODO(wolsen) make sure the container is there to run the command in
        # if not handler.service_ready:
        #     logger.info(f'Container {NOVA_CONDUCTOR_CONTAINER} is not ready,'
        #                 ' deferring')
        #     event.defer()
        #     return

        self.compute_nodes.interface.set_controller_info(
            region=self.model.config["region"],
            cross_az_attach=False,
        )

        try:
            logger.debug("Discovering hosts for cell1")
            cell1_uuid = self.get_cell_uuid("cell1")
            cmd = [
                "nova-manage",
                "cell_v2",
                "discover_hosts",
                "--cell_uuid",
                cell1_uuid,
                "--verbose",
            ]
            handler.execute(cmd, exception_on_error=True)
        except ExecError:
            logger.exception("Failed to discover hosts for cell1")
            raise

    def handle_traefik_ready(self, event: ops.framework.EventBase):
        """Handle Traefik route ready callback."""
        if not self.unit.is_leader():
            logger.debug(
                "Not a leader unit, not updating traefik route config"
            )
            return

        if (
            self.traefik_route_public
            and self.traefik_route_public.interface.is_ready()
        ):
            logger.debug("Sending traefik config for public interface")
            self.traefik_route_public.interface.submit_to_traefik(
                config=self.traefik_config
            )

            # Update nova spiceproxy url
            # Any http/https changes are detected here
            self.set_config_on_update()

        if (
            self.traefik_route_internal
            and self.traefik_route_internal.interface.is_ready()
        ):
            logger.debug("Sending traefik config for internal interface")
            self.traefik_route_internal.interface.submit_to_traefik(
                config=self.traefik_config
            )

    def get_cell_uuid(self, cell, fatal=True):
        """Returns the cell UUID from the name.

        :param cell: string cell name i.e. 'cell1'
        :returns: string cell uuid
        """
        logger.debug(f"listing cells for {cell}")
        cells = self.get_cells()
        cell_info = cells.get(cell)
        if not cell_info:
            if fatal:
                raise Exception(f"Cell {cell} not found")
            return None

        return cell_info["uuid"]

    def get_cells(self):
        """Returns the cells configured in the environment.

        :returns: dict containing the cell information
        :rtype: dict
        """
        logger.info("Getting details of cells")
        cells = {}
        cmd = ["sudo", "nova-manage", "cell_v2", "list_cells", "--verbose"]
        handler = self.get_named_pebble_handler(NOVA_CONDUCTOR_CONTAINER)
        try:
            out = handler.execute(cmd, exception_on_error=True)
        except ExecError:
            logger.exception("list_cells failed")
            raise

        for line in out.split("\n"):
            columns = line.split("|")
            if len(columns) < 2:
                continue
            columns = [c.strip() for c in columns]
            try:
                uuid.UUID(columns[2].strip())
                cells[columns[1]] = {
                    "uuid": columns[2],
                    "amqp": columns[3],
                    "db": columns[4],
                }
            except ValueError:
                pass

        return cells

    def configure_charm(self, event: ops.framework.EventBase) -> None:
        """Callback handler for nova operator configuration."""
        if not self.peers.ready:
            return

        metadata_secret_id = self.get_shared_metadatasecret_id()
        if not metadata_secret_id and self.unit.is_leader():
            logger.debug("Creating metadata secret")
            self.set_shared_metadatasecret()
        elif not metadata_secret_id:
            logger.debug("Metadata secret not ready")
            return

        metadata_secret = self.get_shared_metadatasecret()
        if metadata_secret:
            logger.debug("Found metadata secret")
        else:
            logger.debug("Metadata secret not ready")
            return

        if self.unit.is_leader():
            self.handle_traefik_ready(event)
            self.set_config_on_update()

        super().configure_charm(event)

    def configure_app_leader(self, event: ops.framework.EventBase) -> None:
        """Run application-wide setup and share vendor data."""
        super().configure_app_leader(event)
        self._reconcile_vendor_data()

    def _nova_service_relations(self) -> List[ops.model.Relation]:
        """Return the nova-service relations, if any."""
        return list(self.model.relations.get(NOVA_SERVICE_RELATION) or [])

    def _get_vendor_data_secret(self) -> Optional[ops.model.Secret]:
        """Return the Nova-owned vendor-data secret, if available."""
        secret_id = self.leader_get(VENDOR_DATA_SECRET_ID_KEY)
        if not secret_id:
            return None
        try:
            return self.model.get_secret(id=secret_id)
        except ops.model.ModelError:
            logger.warning(
                "Vendor-data credential secret %s is unavailable",
                secret_id,
            )
            return None

    def _grant_vendor_data_secret(
        self, secret: ops.model.Secret, relations: List[ops.model.Relation]
    ) -> None:
        """Grant the vendor-data secret on each nova-service relation."""
        for relation in relations:
            try:
                secret.grant(relation)
            except ops.model.ModelError:
                logger.warning(
                    "Unable to grant vendor-data secret on relation %s",
                    relation.id,
                )

    def _vendor_data_secret(
        self, credential: vendor_data.VendorDataCredential
    ) -> Optional[str]:
        """Create or update the Nova-owned vendor-data credential secret."""
        content = credential.as_dict()
        secret = self._get_vendor_data_secret()
        if secret is None:
            secret = self.model.app.add_secret(
                content, label=VENDOR_DATA_SECRET_LABEL
            )
            self.leader_set({VENDOR_DATA_SECRET_ID_KEY: secret.id})
        else:
            try:
                current = secret.get_content(refresh=True)
            except ops.model.ModelError:
                current = None
            if current != content:
                secret.set_content(content)
        self._grant_vendor_data_secret(secret, self._nova_service_relations())
        return secret.id

    def _compute_vendor_data(
        self, credential_secret_id: Optional[str]
    ) -> Dict:
        """Build the vendor-data configuration shared with compute."""
        handler = getattr(self, "vendor_data", None)
        provider = handler.provider if handler else None
        if not provider:
            return {
                "version": 1,
                "revision": VENDOR_DATA_DISABLED_REVISION,
                "dynamic": None,
                "static": None,
            }
        config = copy.deepcopy(provider)
        if config.get("dynamic"):
            if credential_secret_id is None:
                config["dynamic"] = None
            else:
                config["dynamic"][
                    "credential_secret_id"
                ] = credential_secret_id
        return config

    def _publish_vendor_data(self, payload: str) -> None:
        """Publish a vendor-data payload on all nova-service relations."""
        provider = getattr(self, "config_svc", None)
        if provider is not None:
            provider.interface.set_vendor_data(payload)

    def _get_published_vendor_data(self) -> str:
        """Return the last payload published on nova-service, if any."""
        try:
            return self.leader_get(VENDOR_DATA_PUBLISHED_KEY) or ""
        except Exception:
            logger.debug(
                "Unable to read published vendor-data state", exc_info=True
            )
            return ""

    def _set_published_vendor_data(self, payload: str) -> None:
        """Record the payload published on nova-service."""
        try:
            self.leader_set({VENDOR_DATA_PUBLISHED_KEY: payload})
        except Exception:
            logger.warning(
                "Unable to record published vendor-data state", exc_info=True
            )

    def _resolve_vendor_data_payload(
        self, handler, provider_config: Optional[Dict]
    ) -> tuple:
        """Build the payload to publish on nova-service.

        Returns ``(payload, config)``.  ``payload`` is None when nothing
        should be published; ``config`` is None when the payload is the
        cached previous publication.
        """
        credential = handler.credential
        secret_id = None
        if credential is not None:
            try:
                secret_id = self._vendor_data_secret(credential)
            except ops.model.ModelError as exc:
                logger.warning(
                    "Unable to share vendor-data credential: %s", exc
                )
        if (
            provider_config is not None
            and provider_config.get("dynamic")
            and secret_id is None
        ):
            # Dynamic lookup is configured but its credential is temporarily
            # unreadable.  Do not downgrade compute to a credential-less
            # revision; republish the last configuration until the
            # credential resolves (spec: retry when a replacement secret is
            # temporarily unreadable).  With no prior publication (fresh
            # deployment), the downgraded config below applies, matching
            # "startup without a current credential disables dynamic
            # lookup".
            cached = self._get_published_vendor_data()
            if cached:
                return cached, None
        config = self._compute_vendor_data(secret_id)
        try:
            return vendor_data.serialize_vendor_data(config), config
        except vendor_data.VendorDataError as exc:
            logger.warning(
                "Unable to serialise vendor-data for compute: %s", exc
            )
            return None, None

    def _reconcile_vendor_data(self) -> None:
        """Share the current vendor-data configuration with compute."""
        if not self.unit.is_leader():
            return
        handler = getattr(self, "vendor_data", None)
        if handler is None:
            return
        payload, config = self._resolve_vendor_data_payload(
            handler, handler.provider
        )
        if payload is None:
            return
        self._publish_vendor_data(payload)
        self._set_published_vendor_data(payload)
        if config is not None and handler.provider is not None:
            self._state.vendor_data_applied_revision = config["revision"]

    def set_config_from_event(self, event: ops.framework.EventBase) -> None:
        """Set config in relation data."""
        self.config_svc.interface.set_config(
            relation=event.relation,
            nova_spiceproxy_url=self.nova_spiceproxy_public_url,
            pci_aliases=self.model.config.get("pci-aliases") or "[]",
            region=self.model.config.get("region") or "RegionOne",
            metadata_url=self.nova_metadata_url,
            metadata_proxy_shared_secret_id=(
                self.get_shared_metadatasecret_id()
            ),
        )
        self.grant_shared_metadatasecret(event.relation)
        self._reconcile_vendor_data()

    def set_config_on_update(self) -> None:
        """Set config on relation on update of local data."""
        secret_id = self.get_shared_metadatasecret_id()
        self.config_svc.interface.set_config(
            relation=None,
            nova_spiceproxy_url=self.nova_spiceproxy_public_url,
            pci_aliases=self.model.config.get("pci-aliases") or "[]",
            region=self.model.config.get("region") or "RegionOne",
            metadata_url=self.nova_metadata_url,
            metadata_proxy_shared_secret_id=secret_id,
        )
        if secret_id:
            for relation in self.model.relations["nova-service"]:
                self.grant_shared_metadatasecret(relation)
        self._reconcile_vendor_data()


if __name__ == "__main__":  # pragma: nocover
    ops.main(NovaOperatorCharm)
