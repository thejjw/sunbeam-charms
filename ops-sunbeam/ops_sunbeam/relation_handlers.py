# Copyright 2021 Canonical Ltd.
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

"""Base classes for defining a charm using the Operator framework."""

import abc
import hashlib
import json
import logging
import secrets
import string
import typing
from typing import (
    Any,
    Callable,
    Dict,
    FrozenSet,
)
from urllib.parse import (
    urlencode,
    urlparse,
)

import ops.charm
import ops.framework
import ops_sunbeam.compound_status as compound_status
import ops_sunbeam.interfaces as sunbeam_interfaces
import ops_sunbeam.tracing as sunbeam_tracing
from ops import (
    ModelError,
)
from ops.model import (
    ActiveStatus,
    BlockedStatus,
    Unit,
    UnknownStatus,
    WaitingStatus,
)
from ops_sunbeam.core import (
    PostInitMeta,
    RelationDataMapping,
)

if typing.TYPE_CHECKING:
    import charmlibs.interfaces.tls_certificates as tls_certificates
    import charms.ceilometer_k8s.v0.ceilometer_service as ceilometer_service
    import charms.certificate_transfer_interface.v0.certificate_transfer as certificate_transfer
    import charms.cinder_volume.v0.cinder_volume as sunbeam_cinder_volume
    import charms.cinder_volume_ceph.v0.ceph_access as ceph_access
    import charms.data_platform_libs.v0.data_interfaces as data_interfaces
    import charms.gnocchi_k8s.v0.gnocchi_service as gnocchi_service
    import charms.horizon_k8s.v0.cors_origin as cors_origin
    import charms.horizon_k8s.v0.trusted_dashboard as trusted_dashboard
    import charms.keystone_k8s.v0.identity_credentials as identity_credentials
    import charms.keystone_k8s.v0.identity_endpoints as identity_endpoints
    import charms.keystone_k8s.v0.identity_resource as identity_resource
    import charms.keystone_k8s.v1.identity_service as identity_service
    import charms.loki_k8s.v1.loki_push_api as loki_push_api
    import charms.nova_k8s.v0.nova_service as nova_service
    import charms.rabbitmq_k8s.v0.rabbitmq as rabbitmq
    import charms.sunbeam_libs.v0.service_readiness as service_readiness
    import charms.tempo_coordinator_k8s.v0.tracing as tracing
    import charms.traefik_k8s.v0.traefik_route as traefik_route
    import charms.traefik_k8s.v2.ingress as ingress
    import interface_ceph_client.ceph_client as ceph_client  # type: ignore [import-untyped]
    from ops_sunbeam.charm import (
        OSBaseOperatorCharm,
    )


logger = logging.getLogger(__name__)

ERASURE_CODED = "erasure-coded"
REPLICATED = "replicated"


@sunbeam_tracing.trace_type
class RelationHandler(ops.framework.Object, metaclass=PostInitMeta):
    """Base handler class for relations.

    A relation handler is used to manage a charms interaction with a relation
    interface. This includes:

    1) Registering handlers to process events from the interface. The last
       step of these handlers is to make a callback to a specified method
       within the charm `callback_f`
    2) Expose a `ready` property so the charm can check a relations readiness
    3) A `context` method which returns a dict which pulls together data
       received and sent on an interface.
    """

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        mandatory: bool = False,
    ) -> None:
        """Run constructor."""
        super().__init__(
            charm,
            # Ensure we can have multiple instances of a relation handler,
            # but only one per relation.
            key=type(self).__name__ + "_" + relation_name,
        )
        self.charm = charm
        self.relation_name = relation_name
        self.callback_f = callback_f
        self.mandatory = mandatory
        self.status = compound_status.Status(self.relation_name)
        self.charm.status_pool.add(self.status)

    def __post_init__(self):
        """Run post init."""
        self.interface = self.setup_event_handler()
        self.set_status(self.status)

    def set_status(self, status: compound_status.Status) -> None:
        """Set the status based on current state.

        Will be called once, during construction,
        after everything else is initialised.
        Override this in a child class if custom logic should be used.
        """
        if not self.model.relations.get(self.relation_name):
            if self.mandatory:
                status.set(BlockedStatus("integration missing"))
            else:
                status.set(UnknownStatus())
        elif self.ready:
            status.set(ActiveStatus(""))
        else:
            status.set(WaitingStatus("integration incomplete"))

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for the relation.

        This method must be overridden in concrete class
        implementations.
        """
        raise NotImplementedError

    def get_interface(self) -> tuple[ops.Object, str]:
        """Return the interface that this handler encapsulates.

        This is a combination of the interface object and the
        name of the relation its wired into.
        """
        return self.interface, self.relation_name

    def interface_properties(self) -> dict:
        """Extract properties of the interface."""
        property_names = [
            p
            for p in dir(self.interface)
            if isinstance(getattr(type(self.interface), p, None), property)
        ]
        properties = {
            p: getattr(self.interface, p)
            for p in property_names
            if not p.startswith("_") and p not in ["model"]
        }
        return properties

    @property
    def ready(self) -> bool:
        """Determine with the relation is ready for use."""
        raise NotImplementedError

    def context(self) -> dict:
        """Pull together context for rendering templates."""
        return self.interface_properties()

    def update_relation_data(self):
        """Update relation outside of relation context."""
        raise NotImplementedError


@sunbeam_tracing.trace_type
class IngressHandler(RelationHandler):
    """Base class to handle Ingress relations."""

    interface: "ingress.IngressPerAppRequirer"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        service_name: str,
        default_ingress_port: int,
        ingress_healthcheck_params: Dict[str, Any],
        callback_f: Callable,
        mandatory: bool = False,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.default_ingress_port = default_ingress_port
        self.service_name = service_name
        self.ingress_healthcheck_params = ingress_healthcheck_params

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for an Ingress relation."""
        logger.debug("Setting up ingress event handler")
        from charms.traefik_k8s.v2.ingress import (
            IngressPerAppRequirer,
        )

        interface = sunbeam_tracing.trace_type(IngressPerAppRequirer)(
            self.charm,
            self.relation_name,
            port=self.default_ingress_port,
            healthcheck_params=self.ingress_healthcheck_params,
        )
        self.framework.observe(interface.on.ready, self._on_ingress_ready)
        self.framework.observe(interface.on.revoked, self._on_ingress_revoked)
        return interface

    def _on_ingress_ready(self, event) -> None:  # noqa: ANN001
        """Handle ingress relation changed events.

        `event` is an instance of
        `charms.traefik_k8s.v2.ingress.IngressPerAppReadyEvent`.
        """
        url = self.url
        logger.debug(f"Received url: {url}")
        if not url:
            return

        self.callback_f(event)

    def _on_ingress_revoked(self, event) -> None:  # noqa: ANN001
        """Handle ingress relation revoked event.

        `event` is an instance of
        `charms.traefik_k8s.v2.ingress.IngressPerAppRevokedEvent`
        """
        # Callback call to update keystone endpoints
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether the handler is ready for use."""
        from charms.traefik_k8s.v2.ingress import (
            DataValidationError,
        )

        try:
            url = self.interface.url
        except DataValidationError:
            logger.debug(
                "Failed to fetch relation's url,"
                " the root cause might a change to V2 Ingress, "
                "in this case, this error should go away.",
                exc_info=True,
            )
            return False

        if url:
            return True

        return False

    @property
    def url(self) -> str | None:
        """Return the URL used by the remote ingress service."""
        if not self.ready:
            return None

        return self.interface.url

    def context(self) -> dict:
        """Context containing ingress data."""
        parse_result = urlparse(self.url)
        return {
            "ingress_path": parse_result.path,
        }


@sunbeam_tracing.trace_type
class IngressInternalHandler(IngressHandler):
    """Handler for Ingress relations on internal interface."""


@sunbeam_tracing.trace_type
class IngressPublicHandler(IngressHandler):
    """Handler for Ingress relations on public interface."""


@sunbeam_tracing.trace_type
class DBHandler(RelationHandler):
    """Handler for DB relations."""

    interface: "data_interfaces.DatabaseRequires"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        database: str,
        mandatory: bool = False,
        external_access: bool = False,
    ) -> None:
        """Run constructor."""
        # a database name as requested by the charm.
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.database_name = database
        self.external_access = external_access

    def update_relation_data(self):
        """Update relation outside of relation context."""
        self._update_mysql_data()

    def _update_mysql_data(self):
        """Publish mysql encoded fields."""
        if not self.charm.model.unit.is_leader():
            return

        relation = self.get_relation()
        if relation is None or not relation.active:
            return

        # note(gboutry): Need to mimic a created_event
        # to ensure mysql db publishes all the data
        try:
            self.interface._on_relation_created_event(
                ops.RelationCreatedEvent(
                    self.handle, relation, relation.app, None
                )
            )
        except ops.ModelError:
            logger.debug("Failed to publish encoded fields.", exc_info=True)

    def get_relation(self) -> ops.Relation | None:
        """Fetch the relation for the handler.

        We're guaranteed to have only one relation for a given
        database.
        """
        for relation in self.model.relations[self.relation_name]:
            return relation
        return None

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for a MySQL relation."""
        logger.debug("Setting up DB event handler")
        # Import here to avoid import errors if ops_sunbeam is being used
        # with a charm that doesn't want a DBHandler
        # and doesn't install this database_requires library.
        from charms.data_platform_libs.v0.data_interfaces import (
            DatabaseRequires,
        )

        # Alias is required to events for this db
        # from trigger handlers for other dbs.
        # It also must be a valid python identifier.
        alias = self.relation_name.replace("-", "_")
        # tracing this library is currently failing
        # implement when either one of these is fixed:
        # https://github.com/canonical/tempo-k8s-operator/issues/155
        # https://github.com/canonical/data-platform-libs/issues/186
        db = DatabaseRequires(
            self.charm,
            self.relation_name,
            self.database_name,
            relations_aliases=[alias],
            external_node_connectivity=self.external_access,
        )
        self.framework.observe(
            # db.on[f"{alias}_database_created"], # this doesn't work because:
            # RuntimeError: Framework.observe requires a BoundEvent as
            # second parameter, got <ops.framework.PrefixedEvents object ...
            getattr(db.on, f"{alias}_database_created"),
            self._on_database_updated,
        )
        self.framework.observe(
            getattr(db.on, f"{alias}_endpoints_changed"),
            self._on_database_updated,
        )

        # Gone away events are not handled by the database interface library.
        # So handle them in this class
        self.framework.observe(
            self.charm.on[self.relation_name].relation_broken,
            self._on_database_relation_broken,
        )

        # this will be set to self.interface in parent class
        return db

    def _on_database_updated(
        self,
        event: typing.Union[
            "data_interfaces.DatabaseCreatedEvent",
            "data_interfaces.DatabaseEndpointsChangedEvent",
            "data_interfaces.DatabaseReadOnlyEndpointsChangedEvent",
        ],
    ) -> None:
        """Handle database change events."""
        if not (event.username or event.password or event.endpoints):
            return

        data = event.relation.data[event.relation.app]
        display_data = {k: v for k, v in data.items()}
        if "password" in display_data:
            display_data["password"] = "REDACTED"
        logger.info(f"Received data: {display_data}")
        self.callback_f(event)

    def _on_database_relation_broken(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle database gone away event."""
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    def get_relation_data(self) -> RelationDataMapping:
        """Load the data from the relation for consumption in the handler."""
        # there is at most one relation for a database
        relation = self.get_relation()
        if relation:
            return relation.data[relation.app]
        return {}

    @property
    def ready(self) -> bool:
        """Whether the handler is ready for use."""
        data = self.get_relation_data()
        return bool(data.get("endpoints") and data.get("secret-user"))

    def context(self) -> dict:
        """Context containing database connection data."""
        if not self.ready:
            return {}

        data = self.get_relation_data()
        database_name = self.database_name
        database_host = data["endpoints"]
        user_secret = self.model.get_secret(id=data["secret-user"])
        secret_data = user_secret.get_content(refresh=True)
        database_user = secret_data["username"]
        database_password = secret_data["password"]
        database_type = "mysql+pymysql"
        has_tls = data.get("tls")
        tls_ca = data.get("tls-ca")

        connection = (
            f"{database_type}://{database_user}:{database_password}"
            f"@{database_host}/{database_name}"
        )
        if has_tls:
            connection = connection + f"?ssl_ca={tls_ca}"

        # This context ends up namespaced under the relation name
        # (normalised to fit a python identifier - s/-/_/),
        # and added to the context for jinja templates.
        # eg. if this DBHandler is added with relation name api-database,
        # the database connection string can be obtained in templates with
        # `api_database.connection`.
        return {
            "database": database_name,
            "database_host": database_host,
            "database_password": database_password,
            "database_user": database_user,
            "database_type": database_type,
            "connection": connection,
        }


@sunbeam_tracing.trace_type
class ValkeyRequiresHandler(RelationHandler):
    """Base handler for valkey_client relations.

    Requests a Valkey ACL user from the Valkey operator and exposes the
    connection data, independent of the client that uses it. Subclasses
    turn it into the configuration a given client expects, e.g.
    ValkeyCacheHandler for oslo.cache and ValkeyCoordinationHandler for
    tooz.

    The Valkey operator accepts data-interfaces v0 requirers, in which
    case the requested resource (the ACL key pattern, e.g. ``*``) is sent
    in the ``database`` field. The provider answers with flat
    relation fields: ``endpoints``, ``read-only-endpoints``,
    ``sentinel-endpoints`` (``sentinel_endpoints`` for v0 requirers),
    ``mode``, ``tls``, ``tls-ca``, ``version`` and the ``secret-user``
    (and optionally ``secret-tls``) Juju secrets.
    """

    interface: "data_interfaces.DatabaseRequires"

    # The Valkey operator does not publish the Sentinel master name;
    # it is hardcoded to "primary" on the provider side.
    SENTINEL_SERVICE_NAME = "primary"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        resource: str,
        mandatory: bool = False,
        ca_file_path: str | None = None,
    ) -> None:
        """Run constructor.

        :param resource: ACL key pattern requested from Valkey, e.g.
            ``*`` for all keys, or ``keystone:*`` for a key prefix.
        :param ca_file_path: path, inside the workload container, where
            the charm renders the Valkey CA. Defaults to
            ``/etc/<service_name>/<relation_name>-ca.pem``. The charm
            must list this path in ``container_configs``. The template
            is looked up by the path's basename plus ``.j2``, so a
            custom path must keep a basename that has a matching
            template, e.g. ``distributed-cache-ca.pem`` for the shared
            ``distributed-cache-ca.pem.j2``.
        """
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.resource = resource
        self.ca_file_path = (
            ca_file_path or f"/etc/{charm.service_name}/{relation_name}-ca.pem"
        )

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for a Valkey relation."""
        logger.debug("Setting up Valkey event handler")
        # Lazy import to ensure this lib is only required if the charm
        # has this relation.
        from charms.data_platform_libs.v0.data_interfaces import (
            DatabaseRequires,
        )

        valkey = DatabaseRequires(
            self.charm,
            self.relation_name,
            self.resource,
        )
        # The library only emits events for credential and endpoint
        # changes. Observe relation-changed directly so changes to
        # sentinel-endpoints or TLS data are picked up too. The library
        # registers its observer first, so its secrets bookkeeping has
        # already run when this one is called.
        self.framework.observe(
            self.charm.on[self.relation_name].relation_changed,
            self._on_valkey_relation_changed,
        )
        self.framework.observe(
            self.charm.on[self.relation_name].relation_broken,
            self._on_valkey_relation_broken,
        )
        return valkey

    def _on_valkey_relation_changed(
        self, event: ops.RelationChangedEvent
    ) -> None:
        """Handle Valkey relation changes."""
        if not self.ready:
            logger.debug(f"{self.relation_name} relation not ready yet")
            return
        # Credentials are Juju secret IDs, so the databag holds no
        # plaintext password. Skip the CA to keep the log short.
        display_data = {
            k: v for k, v in self.get_relation_data().items() if k != "tls-ca"
        }
        logger.info(f"Received {self.relation_name} data: {display_data}")
        self.callback_f(event)

    def _on_valkey_relation_broken(
        self, event: ops.RelationBrokenEvent
    ) -> None:
        """Handle Valkey relation removal."""
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))
        # Re-render the configuration without the cache backend.
        self.callback_f(event)

    def get_relation(self) -> ops.Relation | None:
        """Fetch the relation for the handler."""
        for relation in self.model.relations[self.relation_name]:
            return relation
        return None

    def get_relation_data(self) -> RelationDataMapping:
        """Load the provider application data from the relation."""
        relation = self.get_relation()
        if relation and relation.app:
            return relation.data[relation.app]
        return {}

    @property
    def ready(self) -> bool:
        """Whether the handler is ready for use.

        Requires the endpoints and usable credentials: the user secret
        (and ``secret-tls``, when published) must be readable and hold
        a username and password.
        """
        data = self.get_relation_data()
        return bool(data.get("endpoints") and self._credentials(data))

    def _get_secret_content(self, secret_id: str) -> dict:
        """Read the latest content of a provider secret."""
        secret = self.model.get_secret(id=secret_id)
        return secret.get_content(refresh=True)

    def _credentials(self, data: RelationDataMapping) -> dict | None:
        """Read the credentials and TLS data from the provider secrets.

        Returns ``None`` when there is no user secret yet, a secret
        cannot be read, or the username or password is missing.
        """
        secret_user = data.get("secret-user")
        if not secret_user:
            return None
        try:
            user = self._get_secret_content(secret_user)
            tls_data = {
                "tls": data.get("tls"),
                "tls-ca": data.get("tls-ca"),
            }
            # When the requirer asks for secrets (the v0 library does),
            # tls and tls-ca are moved into the secret-tls secret.
            if secret_tls := data.get("secret-tls"):
                tls_data.update(self._get_secret_content(secret_tls))
        except (ops.SecretNotFoundError, ops.ModelError) as e:
            logger.warning(f"Cannot read {self.relation_name} secrets: {e}")
            return None

        username = user.get("username")
        password = user.get("password")
        if not (username and password):
            logger.warning(f"{self.relation_name} credentials incomplete")
            return None
        return {
            "username": username,
            "password": password,
            "tls": tls_data.get("tls"),
            "tls-ca": tls_data.get("tls-ca"),
        }

    def context(self) -> dict:
        """Context containing the Valkey connection data.

        Keys: ``username``, ``password``, ``tls_enabled``, ``primary``
        (``host:port`` of the primary Service) and ``sentinels`` (list of
        ``host:port``). ``sentinels`` is only filled when Sentinel
        discovery should be used, in which case ``sentinel_service_name``
        is set too. ``tls_ca`` and ``tls_cafile`` are set when client TLS
        is on and the provider publishes a CA.
        """
        data = self.get_relation_data()
        # Equivalent to "if not self.ready", but keeps the credentials
        # instead of reading the secrets a second time.
        if not data.get("endpoints"):
            return {}
        credentials = self._credentials(data)
        if credentials is None:
            return {}

        tls_enabled = str(credentials["tls"]).lower() == "true"
        ctxt: dict[str, typing.Any] = {
            "username": credentials["username"],
            "password": credentials["password"],
            "tls_enabled": tls_enabled,
            # endpoints is the primary Service, e.g. <app>-primary:6379
            # (or :6380 when client TLS is on).
            "primary": data["endpoints"].split(",")[0].strip(),
            "sentinels": [],
        }

        tls_ca = credentials["tls-ca"]
        # The provider publishes the string "None" when there is no CA.
        if tls_ca in (None, "", "None"):
            tls_ca = None
        if tls_enabled and tls_ca:
            ctxt["tls_ca"] = tls_ca
            ctxt["tls_cafile"] = self.ca_file_path

        # For v0 requirers the Valkey operator currently publishes this
        # field as "sentinel_endpoints" (underscore), unlike the other
        # fields and the v1 "sentinel-endpoints". Accept both, so the
        # handler keeps working when the provider settles on one name.
        sentinel_endpoints = data.get("sentinel-endpoints") or data.get(
            "sentinel_endpoints"
        )
        sentinels = [
            s.strip()
            for s in (sentinel_endpoints or "").split(",")
            if s.strip()
        ]
        # Sentinel monitors Valkey over peer TLS and always announces the
        # TLS port, so Sentinel discovery only works when client TLS is
        # enabled. Without it, clients connect to the primary Service.
        # https://github.com/canonical/valkey-operator/issues/230
        if sentinels and tls_enabled:
            ctxt["sentinels"] = sentinels
            ctxt["sentinel_service_name"] = self.SENTINEL_SERVICE_NAME

        # This context ends up namespaced under the relation name
        # (normalised to fit a python identifier - s/-/_/),
        # e.g. `distributed_cache.username` in templates.
        return ctxt


@sunbeam_tracing.trace_type
class ValkeyCacheHandler(ValkeyRequiresHandler):
    """Handler for valkey_client relations used as an oslo.cache backend."""

    SENTINEL_BACKEND = "dogpile.cache.redis_sentinel"
    DIRECT_BACKEND = "dogpile.cache.redis"

    def context(self) -> dict:
        """Context containing the oslo.cache options for Valkey."""
        conn = super().context()
        if not conn:
            return {}
        ctxt: dict[str, typing.Any] = {
            k: conn[k]
            for k in (
                "username",
                "password",
                "tls_enabled",
                "tls_ca",
                "tls_cafile",
            )
            if k in conn
        }
        if conn["sentinels"]:
            ctxt["backend"] = self.SENTINEL_BACKEND
            ctxt["redis_sentinels"] = ",".join(conn["sentinels"])
            ctxt["redis_sentinel_service_name"] = conn["sentinel_service_name"]
        else:
            ctxt["backend"] = self.DIRECT_BACKEND
            ctxt["redis_server"] = conn["primary"]
        return ctxt


@sunbeam_tracing.trace_type
class ValkeyCoordinationHandler(ValkeyRequiresHandler):
    """Handler for valkey_client relations used for tooz coordination.

    Adds ``backend_url``, a tooz redis URL for the ``[coordination]``
    section, to the connection data.
    """

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        resource: str,
        mandatory: bool = False,
        ca_file_path: str | None = None,
        namespace: str | None = None,
    ) -> None:
        """Run constructor.

        :param namespace: tooz namespace, the prefix of group and
            heartbeat keys. Defaults to the application name, so that
            applications sharing a Valkey do not share groups.
        """
        super().__init__(
            charm, relation_name, callback_f, resource, mandatory, ca_file_path
        )
        self.namespace = namespace or charm.app.name

    def context(self) -> dict:
        """Context containing a tooz backend_url for Valkey."""
        ctxt = super().context()
        if not ctxt:
            return {}
        ctxt["backend_url"] = self._backend_url(ctxt)
        return ctxt

    def _backend_url(self, ctxt: dict) -> str:
        """Build the tooz redis URL from the connection context."""
        params: list[tuple[str, str]] = []
        tls_enabled = ctxt["tls_enabled"]
        if sentinels := ctxt["sentinels"]:
            host = sentinels[0]
            params.append(("sentinel", ctxt["sentinel_service_name"]))
            params.extend(("sentinel_fallback", s) for s in sentinels[1:])
            # Valkey's Sentinel ACL holds the same client user.
            params.append(("sentinel_username", ctxt["username"]))
            params.append(("sentinel_password", ctxt["password"]))
            if tls_enabled:
                params.append(("sentinel_ssl", "true"))
        else:
            host = ctxt["primary"]
        if tls_enabled:
            params.append(("ssl", "true"))
            if ctxt.get("tls_cafile"):
                params.append(("ssl_ca_certs", ctxt["tls_cafile"]))
        params.append(("namespace", self.namespace))
        # tooz hands the user info to redis-py without percent-decoding
        # it, so it must not be quoted. The Valkey operator generates
        # relation-<id> usernames and alphanumeric passwords.
        return (
            f"redis://{ctxt['username']}:{ctxt['password']}@{host}"
            f"?{urlencode(params)}"
        )


@sunbeam_tracing.trace_type
class RabbitMQHandler(RelationHandler):
    """Handler for managing a rabbitmq relation."""

    interface: "rabbitmq.RabbitMQRequires"
    DEFAULT_PORT = "5672"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        username: str,
        vhost: str,
        external_connectivity: bool,
        mandatory: bool = False,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.username = username
        self.vhost = vhost
        self.external_connectivity = external_connectivity

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for an AMQP relation."""
        logger.debug("Setting up AMQP event handler")
        # Lazy import to ensure this lib is only required if the charm
        # has this relation.
        import charms.rabbitmq_k8s.v0.rabbitmq as sunbeam_rabbitmq

        amqp = sunbeam_tracing.trace_type(sunbeam_rabbitmq.RabbitMQRequires)(
            self.charm,
            self.relation_name,
            self.username,
            self.vhost,
            self.external_connectivity,
        )
        self.framework.observe(amqp.on.ready, self._on_amqp_ready)
        self.framework.observe(amqp.on.goneaway, self._on_amqp_goneaway)
        return amqp

    def update_relation_data(self):
        """Update relation outside of relation context."""
        self.interface.request_access(
            self.username,
            self.vhost,
            self.external_connectivity,
        )

    def _on_amqp_ready(self, event: ops.framework.EventBase) -> None:
        """Handle AMQP change events."""
        # Ready is only emitted when the interface considers
        # that the relation is complete (indicated by a password)
        self.callback_f(event)

    def _on_amqp_goneaway(self, event: ops.framework.EventBase) -> None:
        """Handle AMQP change events."""
        # Goneaway is only emitted when the interface considers
        # that the relation is broken
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.password) and bool(
                self.interface.hostname
            )
        except (AttributeError, KeyError):
            return False

    def context(self) -> dict:
        """Context containing AMQP connection data."""
        try:
            host = self.interface.hostname
        except (AttributeError, KeyError):
            return {}
        if not host:
            return {}
        ctxt = super().context()
        ctxt["hostname"] = host
        ctxt["port"] = ctxt.get("ssl_port") or self.DEFAULT_PORT
        transport_url_host = "{}:{}@{}:{}".format(
            self.username,
            ctxt["password"],
            host,  # TODO deal with IPv6
            ctxt["port"],
        )

        transport_url = "rabbit://{}/{}".format(transport_url_host, self.vhost)
        ctxt["transport_url"] = transport_url
        return ctxt


@sunbeam_tracing.trace_type
class AMQPHandler(RabbitMQHandler):
    """Backwards compatibility class for older library consumers."""

    pass


@sunbeam_tracing.trace_type
class IdentityServiceRequiresHandler(RelationHandler):
    """Handler for managing a identity-service relation."""

    interface: "identity_service.IdentityServiceRequires"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        service_endpoints: list[dict],
        region: str,
        mandatory: bool = False,
        extra_roles: list[str] | None = None,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.service_endpoints = service_endpoints
        self.region = region
        self.extra_roles = extra_roles or []

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for an Identity service relation."""
        logger.debug("Setting up Identity Service event handler")
        import charms.keystone_k8s.v1.identity_service as sun_id

        id_svc = sunbeam_tracing.trace_type(sun_id.IdentityServiceRequires)(
            self.charm,
            self.relation_name,
            self.service_endpoints,
            self.region,
            self.extra_roles,
        )
        self.framework.observe(
            id_svc.on.ready, self._on_identity_service_ready
        )
        self.framework.observe(
            id_svc.on.goneaway, self._on_identity_service_goneaway
        )
        return id_svc

    def _on_identity_service_ready(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle AMQP change events."""
        # Ready is only emitted when the interface considers
        # that the relation is complete (indicated by a password)
        self.callback_f(event)

    def _on_identity_service_goneaway(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle identity service gone away event."""
        # Goneaway is only emitted when the interface considers
        # that the relation is broken or departed.
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    def update_relation_data(self):
        """Update relation outside of relation context."""
        if self.model.get_relation(self.relation_name):
            self.interface.register_services(
                self.service_endpoints, self.region, self.extra_roles
            )

    def update_service_endpoints(self, service_endpoints: list[dict]) -> None:
        """Update service endpoints on the relation."""
        self.service_endpoints = service_endpoints
        self.interface.register_services(
            service_endpoints, self.region, self.extra_roles
        )

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.service_password)
        except (AttributeError, KeyError, ModelError):
            return False


@sunbeam_tracing.trace_type
class BasePeerHandler(RelationHandler):
    """Base handler for managing a peers relation."""

    interface: sunbeam_interfaces.OperatorPeers
    LEADER_READY_KEY = "leader_ready"
    UNIT_PAUSED_KEY = "paused"

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for peer relation."""
        logger.debug("Setting up peer event handler")
        # Lazy import to ensure this lib is only required if the charm
        # has this relation.
        peer_int = sunbeam_tracing.trace_type(
            sunbeam_interfaces.OperatorPeers
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            peer_int.on.peers_relation_joined, self._on_peers_relation_joined
        )
        self.framework.observe(
            peer_int.on.peers_data_changed, self._on_peers_data_changed
        )
        return peer_int

    def _on_peers_relation_joined(
        self, event: ops.framework.EventBase
    ) -> None:
        """Process peer joined event."""
        self.callback_f(event)

    def _on_peers_data_changed(self, event: ops.framework.EventBase) -> None:
        """Process peer data changed event."""
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Whether the handler is complete."""
        return bool(self.interface.peers_rel)

    def context(self) -> dict:
        """Return all app data set on the peer relation."""
        try:
            translators = str.maketrans({"/": "_", ".": "_", "-": "_"})
            _db = {
                k.translate(translators): v
                for k, v in self.interface.get_all_app_data().items()
            }
            return _db
        except (AttributeError, KeyError):
            return {}

    def set_app_data(self, settings: RelationDataMapping) -> None:
        """Store data in peer app db."""
        self.interface.set_app_data(settings)

    def get_app_data(self, key: str) -> str | None:
        """Retrieve data from the peer relation."""
        return self.interface.get_app_data(key)

    def leader_get(self, key: str) -> str | None:
        """Retrieve data from the peer relation."""
        return self.interface.get_app_data(key)

    def leader_set(
        self, settings: RelationDataMapping | None, **kwargs
    ) -> None:
        """Store data in peer app db."""
        settings = settings or {}
        settings.update(kwargs)
        self.set_app_data(settings)

    def set_leader_ready(self) -> None:
        """Tell peers the leader is ready."""
        self.set_app_data({self.LEADER_READY_KEY: json.dumps(True)})

    def is_leader_ready(self) -> bool:
        """Whether the leader has announced it is ready."""
        ready = self.get_app_data(self.LEADER_READY_KEY)
        if ready is None:
            return False
        else:
            return json.loads(ready)

    def set_unit_data(self, settings: dict[str, str]) -> None:
        """Publish settings on the peer unit data bag."""
        self.interface.set_unit_data(settings)

    def get_local_unit_value(self, key: str) -> str | None:
        """Return the value for key from the local unit's peer unit databag."""
        return self.interface.get_local_unit_value(key)

    def set_unit_paused_state(self, paused: bool) -> None:
        """Set the local unit pause state on the peer unit databag."""
        self.set_unit_data({self.UNIT_PAUSED_KEY: json.dumps(paused)})

    def is_unit_paused(self) -> bool:
        """Return whether the local unit is marked paused in the peer relation."""
        is_paused = self.get_local_unit_value(self.UNIT_PAUSED_KEY)
        if is_paused is None:
            return False
        else:
            return json.loads(is_paused)

    def get_all_unit_values(
        self, key: str, include_local_unit: bool = False
    ) -> list[str]:
        """Retrieve value for key from all related units.

        :param include_local_unit: Include value set by local unit
        """
        return self.interface.get_all_unit_values(
            key, include_local_unit=include_local_unit
        )


@sunbeam_tracing.trace_type
class CephClientHandler(RelationHandler):
    """Handler for ceph-client interface."""

    interface: "ceph_client.CephClientRequires"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        allow_ec_overwrites: bool = True,
        app_name: str | None = None,
        mandatory: bool = False,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.allow_ec_overwrites = allow_ec_overwrites
        self.app_name = app_name

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for an ceph-client interface."""
        logger.debug("Setting up ceph-client event handler")
        # Lazy import to ensure this lib is only required if the charm
        # has this relation.
        import interface_ceph_client.ceph_client as ceph_client

        ceph = sunbeam_tracing.trace_type(ceph_client.CephClientRequires)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            ceph.on.pools_available, self._on_pools_available
        )
        self.framework.observe(ceph.on.broker_available, self.request_pools)
        return ceph

    def _on_pools_available(self, event: ops.framework.EventBase) -> None:
        """Handle pools available event."""
        # Ready is only emitted when the interface considers
        # that the relation is complete
        self.callback_f(event)

    def request_pools(self, event: ops.framework.EventBase) -> None:
        """Request Ceph pool creation when interface broker is ready.

        The default handler will automatically request erasure-coded
        or replicated pools depending on the configuration of the
        charm from which the handler is being used.

        To provide charm specific behaviour, subclass the default
        handler and use the required broker methods on the underlying
        interface object.
        """
        config = self.model.config.get
        data_pool_name = (
            config("rbd-pool-name")
            or config("rbd-pool")
            or self.charm.app.name
        )
        # schema defined as str
        metadata_pool_name: str = typing.cast(
            str,
            config("ec-rbd-metadata-pool")
            or f"{self.charm.app.name}-metadata",
        )
        # schema defined as int and with a default
        # weight is then managed as a float.
        weight = float(typing.cast(int, config("ceph-pool-weight")))
        # schema defined as int and with a default
        replicas = typing.cast(int, config("ceph-osd-replication-count"))
        # TODO: add bluestore compression options
        if config("pool-type") == ERASURE_CODED:
            # General EC plugin config
            # schema defined as str and with a default
            plugin = typing.cast(str, config("ec-profile-plugin"))
            technique = config("ec-profile-technique")
            device_class = config("ec-profile-device-class")
            bdm_k = config("ec-profile-k")
            bdm_m = config("ec-profile-m")
            # LRC plugin config
            bdm_l = config("ec-profile-locality")
            crush_locality = config("ec-profile-crush-locality")
            # SHEC plugin config
            bdm_c = config("ec-profile-durability-estimator")
            # CLAY plugin config
            bdm_d = config("ec-profile-helper-chunks")
            scalar_mds = config("ec-profile-scalar-mds")
            # Profile name
            profile_name = (
                config("ec-profile-name") or f"{self.charm.app.name}-profile"
            )
            # Metadata sizing is approximately 1% of overall data weight
            # but is in effect driven by the number of rbd's rather than
            # their size - so it can be very lightweight.
            metadata_weight = weight * 0.01
            # Resize data pool weight to accommodate metadata weight
            weight = weight - metadata_weight
            # Create erasure profile
            self.interface.create_erasure_profile(
                name=profile_name,
                k=bdm_k,
                m=bdm_m,
                lrc_locality=bdm_l,
                lrc_crush_locality=crush_locality,
                shec_durability_estimator=bdm_c,
                clay_helper_chunks=bdm_d,
                clay_scalar_mds=scalar_mds,
                device_class=device_class,
                erasure_type=plugin,
                erasure_technique=technique,
            )

            # Create EC data pool
            self.interface.create_erasure_pool(
                name=data_pool_name,
                erasure_profile=profile_name,
                weight=weight,
                allow_ec_overwrites=self.allow_ec_overwrites,
                app_name=self.app_name,
            )
            # Create EC metadata pool
            self.interface.create_replicated_pool(
                name=metadata_pool_name,
                replicas=replicas,
                weight=metadata_weight,
                app_name=self.app_name,
            )
        else:
            self.interface.create_replicated_pool(
                name=data_pool_name,
                replicas=replicas,
                weight=weight,
                app_name=self.app_name,
            )

    @property
    def ready(self) -> bool:
        """Whether handler ready for use."""
        return self.interface.pools_available

    @property
    def key(self) -> str | None:
        """Retrieve the cephx key provided for the application."""
        return self.interface.get_relation_data().get("key")

    def context(self) -> dict:
        """Context containing Ceph connection data."""
        ctxt = super().context()
        data = self.interface.get_relation_data()
        # mon_hosts is a list of sorted host strings
        mon_hosts = typing.cast(list[str] | None, data.get("mon_hosts"))
        if not mon_hosts:
            return {}
        ctxt["mon_hosts"] = ",".join(mon_hosts)
        ctxt["auth"] = data.get("auth")
        ctxt["key"] = data.get("key")
        ctxt["rbd_features"] = None
        return ctxt


class _StoreEntry(typing.TypedDict, total=False):
    """Type definition for a store entry."""

    private_key: str
    csr: str


class _Store(abc.ABC):

    @abc.abstractmethod
    def ready(self) -> bool:
        """Check if store is ready."""
        ...

    @abc.abstractmethod
    def get_entries(self) -> dict[str, _StoreEntry]:
        """Get store dict from relation data."""
        ...

    @abc.abstractmethod
    def save_entries(self, entries: dict[str, _StoreEntry]):
        """Save store dict to relation data."""
        ...

    def get_entry(self, name: str) -> _StoreEntry | None:
        """Return store entry."""
        if not self.ready():
            logger.debug("Store not ready, cannot get entry.")
            return None
        return self.get_entries().get(name)

    def save_entry(self, name: str, entry: _StoreEntry):
        """Save store entry."""
        if not self.ready():
            logger.debug("Store not ready, cannot set entry.")
            return
        store = self.get_entries()
        store[name] = entry
        self.save_entries(store)

    def delete_entry(self, name: str):
        """Delete store entry."""
        if not self.ready():
            logger.debug("Store not ready, cannot delete entry.")
            return
        store = self.get_entries()
        store.pop(name, None)
        self.save_entries(store)

    def get_private_key(self, name: str) -> str | None:
        """Return private key."""
        if entry := self.get_entry(name):
            return entry.get("private_key")
        return None

    def get_csr(self, name: str) -> str | None:
        """Return csr."""
        if entry := self.get_entry(name):
            return entry.get("csr")
        return None

    def set_private_key(self, name: str, private_key: str):
        """Update private key."""
        entry = self.get_entry(name) or {}
        entry["private_key"] = private_key
        self.save_entry(name, entry)

    def set_csr(self, name: str, csr: bytes):
        """Update csr."""
        entry = self.get_entry(name) or {}
        entry["csr"] = csr.decode()
        self.save_entry(name, entry)

    def delete_csr(self, name: str):
        """Delete csr."""
        entry = self.get_entry(name) or {}
        entry.pop("csr", None)
        self.save_entry(name, entry)


@sunbeam_tracing.trace_type
class TlsCertificatesHandler(RelationHandler):
    """Handler for certificates interface."""

    interface: "tls_certificates.TLSCertificatesRequiresV4"
    _stored = ops.framework.StoredState()

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        sans_dns: FrozenSet[str] | None = None,
        sans_ips: FrozenSet[str] | None = None,
        certificate_requests: list | None = None,
        app_managed_certificates: bool = False,
        mandatory: bool = False,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self._stored.set_default(certificate_fingerprints={})
        # Prevent configure_charm -> sync -> certificate_available recursion.
        self._certificate_callback_in_progress = False
        self._private_keys: dict[str, str] = {}
        self.sans_dns = sans_dns
        self.sans_ips = sans_ips
        self.app_managed_certificates = app_managed_certificates
        if certificate_requests is not None:
            self.certificate_requests = certificate_requests
        else:
            self.certificate_requests = self.default_certificate_requests()

    def get_entity(self) -> ops.Unit | ops.Application:
        """Return the entity for the key store.

        Defaults to the unit.
        """
        if self.app_managed_certificates:
            return self.charm.model.app

        return self.charm.model.unit

    def default_certificate_requests(self) -> list:
        """Return default certificate requests."""
        from charmlibs.interfaces.tls_certificates import (
            CertificateRequestAttributes,
        )

        return [
            CertificateRequestAttributes(
                common_name=self.get_entity().name.replace("/", "-"),
                sans_dns=self.sans_dns,
                sans_ip=self.sans_ips,
            )
        ]

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for tls relation."""
        logger.debug("Setting up certificates event handler")
        # Lazy import to ensure this lib is only required if the charm
        # has this relation.
        from charmlibs.interfaces.tls_certificates import (
            Mode,
            TLSCertificatesRequiresV4,
        )

        mode: Mode = Mode.APP if self.app_managed_certificates else Mode.UNIT
        self.certificates = sunbeam_tracing.trace_type(
            TLSCertificatesRequiresV4
        )(
            self.charm,
            "certificates",
            self.certificate_requests,
            mode,
            refresh_events=[self.charm.on.update_status],
        )

        self.framework.observe(
            self.certificates.on.certificate_available,
            self._on_certificate_available,
        )

        return self.certificates

    def update_relation_data(self):
        """Update relation outside of relation context."""
        self.certificates.sync()

    def _on_certificate_available(
        self,
        event: "tls_certificates.CertificateAvailableEvent",
    ) -> None:
        self._stored.set_default(certificate_fingerprints={})
        csr_fingerprint = hashlib.sha256(
            str(event.certificate_signing_request).encode()
        ).hexdigest()
        certificate_fingerprint = hashlib.sha256(
            json.dumps(
                {
                    "ca": str(event.ca),
                    "certificate": str(event.certificate),
                    "certificate_signing_request": str(
                        event.certificate_signing_request
                    ),
                    "chain": [str(certificate) for certificate in event.chain],
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        certificate_fingerprints = dict(
            typing.cast(dict[str, str], self._stored.certificate_fingerprints)
        )
        if (
            certificate_fingerprints.get(csr_fingerprint)
            == certificate_fingerprint
        ):
            logger.debug(
                "Certificate material is unchanged; skipping callback"
            )
            return
        if self._certificate_callback_in_progress:
            logger.debug(
                "Certificate callback is already in progress; skipping nested "
                "callback"
            )
            return

        self._certificate_callback_in_progress = True
        try:
            self.charm._configure_charm_completed = False
            self.callback_f(event)
            if not self.charm._configure_charm_completed:
                logger.debug(
                    "Charm configuration did not complete; certificate "
                    "material will be retried"
                )
                return

            self._stored.certificate_fingerprints = {
                **certificate_fingerprints,
                csr_fingerprint: certificate_fingerprint,
            }
        finally:
            self._certificate_callback_in_progress = False

    def get_certs(self) -> list:
        """Return certificates."""
        # If certificates are managed at the app level
        # return all the certificates
        assigned_certificates = []
        for certificate_request in self.certificate_requests:
            certificate, _ = self.interface.get_assigned_certificate(
                certificate_request
            )
            assigned_certificates.append(
                (certificate_request.common_name, certificate)
            )

        return assigned_certificates

    def get_private_key(self) -> str:
        """Return private key."""
        return str(self.interface.private_key)

    def get_private_key_secret(self) -> str:
        """Return private key secret."""
        from charmlibs.interfaces.tls_certificates import (
            Mode,
        )

        mode: typing.Literal[Mode.APP, Mode.UNIT] = (
            Mode.APP if self.app_managed_certificates else Mode.UNIT
        )
        secret = self.charm.model.get_secret(
            label=self.interface._get_private_key_secret_label(mode=mode)
        )
        secret_info = secret.get_info()
        return secret_info.id

    @property
    def ready(self) -> bool:
        """Whether handler ready for use."""
        certs = self.get_certs()

        if len(certs) == 0:
            return False

        # Check if any certificates are actually available (not None)
        # In case of app managed certificates, non-leader units will have certs as
        # (common_name, None) however the certificates can be read from relation
        # app data. So return true without any None check.
        if self.app_managed_certificates and not self.model.unit.is_leader():
            return True

        for common_name, certificate in certs:
            if certificate is not None:
                return True

        return False

    def get_certificate_context(self, common_name: str) -> dict:
        """Return certificate bundle for a given common name."""
        certificates = self.get_certs()
        for cn, certificate in certificates:
            if cn == common_name:
                # Skip if certificate is not yet available
                if certificate is None:
                    continue

                private_key_secret = self.get_private_key_secret()

                # Build certificate chain with CA
                ca_cert = str(certificate.ca)
                chain_certs = [
                    str(chain_cert) for chain_cert in certificate.chain
                ]
                ca_with_chain = "\n".join([ca_cert] + chain_certs)

                return {
                    "key": private_key_secret,
                    "ca_cert": ca_cert,
                    "ca_with_chain": ca_with_chain,
                    "cert": str(certificate.certificate),
                }

        return {}

    def context(self) -> dict:
        """Certificates context.

        Returns a dictionary with the following keys for each certificate:
        - key
        - ca_cert
        - ca_with_chain
        - cert
        For multiple certificates, the keys are suffixed with the common name.
        However the first certificate uses the default key names without suffix.
        """
        certificates = self.get_certs()
        if not certificates:
            return {}

        private_key = self.get_private_key()
        context = {}

        for index, certificate_info in enumerate(certificates):
            common_name, certificate = certificate_info

            # Skip if certificate is not yet available
            if certificate is None:
                continue

            # Build certificate chain with CA
            ca_cert = str(certificate.ca)
            chain_certs = [str(chain_cert) for chain_cert in certificate.chain]
            ca_with_chain = "\n".join([ca_cert] + chain_certs)

            # Create certificate context
            cert_context = {
                "key": private_key,
                "ca_cert": ca_cert,
                "ca_with_chain": ca_with_chain,
                "cert": str(certificate.certificate),
            }

            # Add to main context with appropriate keys
            if index == 0:
                # First certificate uses default key names
                context.update(cert_context)
            else:
                # Additional certificates use common_name suffix
                suffixed_context = {
                    f"{key}_{common_name}": value
                    for key, value in cert_context.items()
                }
                context.update(suffixed_context)

        return context

    def validate_and_regenerate_certificates_if_needed(
        self, expected_cert_requests: list | None = None
    ) -> None:
        """Validate certificate SANs and regenerate if they don't match expected values.

        This function compares the certificate SANs currently stored in the relation
        with the expected SANs based on the current configuration. If there's a mismatch,
        it triggers certificate regeneration.

        Args:
            expected_cert_requests: List of certificate request objects with attributes:
                common_name (str), sans_dns (list/set), sans_ip (list/set).
        """
        if expected_cert_requests is None:
            expected_cert_requests = self.certificate_requests
        else:
            self.certificate_requests = expected_cert_requests

        # Fetch current CSRs from relation data
        relation_csrs = self.interface.get_csrs_from_requirer_relation_data()

        # Build a dict of CSRs indexed by common name for easy lookup
        relation_csrs_by_cn = {
            csr.certificate_signing_request.common_name: csr.certificate_signing_request
            for csr in relation_csrs
        }

        logger.debug(
            "Validating certificate SANs. Relation CSRs: %s",
            (
                list(relation_csrs_by_cn.keys())
                if relation_csrs_by_cn
                else "empty"
            ),
        )

        # If we have expected requests but no CSRs in relation, regenerate
        if not relation_csrs_by_cn and expected_cert_requests:
            logger.info(
                "No CSRs found in relation data but have %d expected certificate request(s). "
                "Will regenerate certificates.",
                len(expected_cert_requests),
            )
            self.interface.certificate_requests = expected_cert_requests
            self.interface.sync()
            return

        needs_regeneration = False
        for expected_cert_request in expected_cert_requests:
            common_name = expected_cert_request.common_name

            # Check if CSR exists in relation
            if common_name not in relation_csrs_by_cn:
                logger.info(
                    "CSR for '%s' not found in relation data. Will regenerate certificates.",
                    common_name,
                )
                needs_regeneration = True
                break

            # Compare SANs (both are already sets, so convert expected to set for comparison)
            relation_csr = relation_csrs_by_cn[common_name]
            relation_sans_dns = relation_csr.sans_dns
            relation_sans_ip = relation_csr.sans_ip

            # Convert expected SANs to sets if they're lists
            expected_sans_dns = (
                set(expected_cert_request.sans_dns)
                if expected_cert_request.sans_dns
                else set()
            )
            expected_sans_ip = (
                set(expected_cert_request.sans_ip)
                if expected_cert_request.sans_ip
                else set()
            )

            dns_match = relation_sans_dns == expected_sans_dns
            ip_match = relation_sans_ip == expected_sans_ip

            if dns_match and ip_match:
                logger.debug("SANs for '%s' are correct.", common_name)
                continue

            # Log what changed
            if not dns_match:
                expected_dns_list = (
                    sorted(expected_sans_dns)
                    if expected_sans_dns
                    else "(empty)"
                )
                relation_dns_list = (
                    sorted(relation_sans_dns)
                    if relation_sans_dns
                    else "(empty)"
                )
                logger.info(
                    "DNS SANs mismatch for '%s'. Expected: %s, Got: %s",
                    common_name,
                    expected_dns_list,
                    relation_dns_list,
                )
            if not ip_match:
                expected_ip_list = (
                    sorted(expected_sans_ip) if expected_sans_ip else "(empty)"
                )
                relation_ip_list = (
                    sorted(relation_sans_ip) if relation_sans_ip else "(empty)"
                )
                logger.info(
                    "IP SANs mismatch for '%s'. Expected: %s, Got: %s",
                    common_name,
                    expected_ip_list,
                    relation_ip_list,
                )

            needs_regeneration = True
            break

        if needs_regeneration:
            logger.info(
                "Certificate SANs validation failed. Regenerating certificates."
            )
            self.interface.certificate_requests = expected_cert_requests
            self.interface.sync()
        else:
            logger.debug("All certificate SANs are valid.")


@sunbeam_tracing.trace_type
class IdentityCredentialsRequiresHandler(RelationHandler):
    """Handles the identity credentials relation on the requires side."""

    interface: "identity_credentials.IdentityCredentialsRequires"

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for identity-credentials relation."""
        import charms.keystone_k8s.v0.identity_credentials as identity_credentials

        logger.debug("Setting up the identity-credentials event handler")
        credentials_service = sunbeam_tracing.trace_type(
            identity_credentials.IdentityCredentialsRequires
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            credentials_service.on.ready, self._credentials_ready
        )
        self.framework.observe(
            credentials_service.on.goneaway, self._credentials_goneaway
        )
        return credentials_service

    def _credentials_ready(self, event: ops.framework.EventBase) -> None:
        """React to credential ready event."""
        self.callback_f(event)

    def _credentials_goneaway(self, event: ops.framework.EventBase) -> None:
        """React to credential goneaway event."""
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    def update_relation_data(self):
        """Update relation outside of relation context."""
        if self.model.get_relation(self.relation_name):
            self.interface.request_credentials()

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.password)
        except (AttributeError, KeyError, ModelError):
            return False


@sunbeam_tracing.trace_type
class IdentityResourceRequiresHandler(RelationHandler):
    """Handles the identity resource relation on the requires side."""

    interface: "identity_resource.IdentityResourceRequires"

    def setup_event_handler(self):
        """Configure event handlers for an Identity resource relation."""
        import charms.keystone_k8s.v0.identity_resource as ops_svc

        logger.debug("Setting up Identity Resource event handler")
        ops_svc = sunbeam_tracing.trace_type(ops_svc.IdentityResourceRequires)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            ops_svc.on.provider_ready,
            self._on_provider_ready,
        )
        self.framework.observe(
            ops_svc.on.provider_goneaway,
            self._on_provider_goneaway,
        )
        self.framework.observe(
            ops_svc.on.response_available,
            self._on_response_available,
        )
        return ops_svc

    def _on_provider_ready(self, event) -> None:
        """Handles provider_ready  event."""
        logger.debug(
            "Identity ops provider available and ready to process any requests"
        )
        self.callback_f(event)

    def _on_provider_goneaway(self, event) -> None:
        """Handles provider_goneaway  event."""
        logger.info("Keystone provider not available process any requests")
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    def _on_response_available(self, event) -> None:
        """Handles response available  events."""
        logger.info("Handle response from identity ops")
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        return self.interface.ready()


@sunbeam_tracing.trace_type
class IdentityEndpointsRequiresHandler(RelationHandler):
    """Handles the identity endpoints relation on the requires side."""

    interface: "identity_endpoints.IdentityEndpointsRequires"

    def setup_event_handler(self):
        """Configure event handlers for an Identity endpoints relation."""
        import charms.keystone_k8s.v0.identity_endpoints as identity_endpoints

        logger.debug("Setting up Identity Resource event handler")
        id_endpoints = sunbeam_tracing.trace_type(
            identity_endpoints.IdentityEndpointsRequires
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            id_endpoints.on.connected,
            self._on_connected,
        )
        self.framework.observe(
            id_endpoints.on.changed,
            self._on_changed,
        )
        self.framework.observe(
            id_endpoints.on.goneaway,
            self._on_goneaway,
        )
        return id_endpoints

    def _on_connected(self, event) -> None:
        """Handles 'connected' event."""
        logger.debug("Identity endpoints relation connected.")

    def _on_changed(self, event) -> None:
        """Handles 'changed' event."""
        logger.debug("Identity endpoints relation changed.")
        self.callback_f(event)

    def _on_goneaway(self, event) -> None:
        """Handles 'goneaway' event."""
        logger.info("Identity endpoints relation broken.")
        self.callback_f(event)
        if self.mandatory:
            self.status.set(
                BlockedStatus("integration missing: identity-endpoints")
            )

    @property
    def ready(self) -> bool:
        """Whether the handler is ready for use."""
        try:
            return bool(self.interface.endpoints)
        except (AttributeError, KeyError, ModelError):
            return False


@sunbeam_tracing.trace_type
class CeilometerServiceRequiresHandler(RelationHandler):
    """Handle ceilometer service relation on the requires side."""

    interface: "ceilometer_service.CeilometerServiceRequires"

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for Ceilometer service relation."""
        import charms.ceilometer_k8s.v0.ceilometer_service as ceilometer_svc

        logger.debug("Setting up Ceilometer service event handler")
        svc = sunbeam_tracing.trace_type(
            ceilometer_svc.CeilometerServiceRequires
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.config_changed,
            self._on_config_changed,
        )
        self.framework.observe(
            svc.on.goneaway,
            self._on_goneaway,
        )
        return svc

    def _on_config_changed(self, event: ops.framework.EventBase) -> None:
        """Handle config_changed  event."""
        logger.debug(
            "Ceilometer service provider config changed event received"
        )
        self.callback_f(event)

    def _on_goneaway(self, event: ops.framework.EventBase) -> None:
        """Handle gone_away  event."""
        logger.debug("Ceilometer service relation is departed/broken")
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.telemetry_secret)
        except (AttributeError, KeyError):
            return False


@sunbeam_tracing.trace_type
class CephAccessRequiresHandler(RelationHandler):
    """Handles the ceph access relation on the requires side."""

    interface: "ceph_access.CephAccessRequires"

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for ceph-access relation."""
        import charms.cinder_volume_ceph.v0.ceph_access as ceph_access

        logger.debug("Setting up the ceph-access event handler")
        ceph_access_requires = sunbeam_tracing.trace_type(
            ceph_access.CephAccessRequires
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            ceph_access_requires.on.ready, self._ceph_access_ready
        )
        self.framework.observe(
            ceph_access_requires.on.goneaway, self._ceph_access_goneaway
        )
        return ceph_access_requires

    def _ceph_access_ready(self, event: ops.framework.EventBase) -> None:
        """React to credential ready event."""
        self.callback_f(event)

    def _ceph_access_goneaway(self, event: ops.framework.EventBase) -> None:
        """React to credential goneaway event."""
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.ready)
        except (AttributeError, KeyError):
            return False

    def context(self) -> dict:
        """Context containing Ceph access data."""
        ctxt = super().context()
        data = self.interface.ceph_access_data
        ctxt["key"] = data.get("key")
        ctxt["uuid"] = data.get("uuid")
        return ctxt


ExtraOpsProcess = Callable[[ops.EventBase, dict], None]


@sunbeam_tracing.trace_type
class UserIdentityResourceRequiresHandler(RelationHandler):
    """Handle user management on IdentityResource relation."""

    interface: "identity_resource.IdentityResourceRequires"

    CREDENTIALS_SECRET_PREFIX = "user-identity-resource-"
    CONFIGURE_SECRET_PREFIX = "configure-credential-"

    resource_identifiers: frozenset[str] = frozenset(
        {
            "name",
            "email",
            "description",
            "domain",
            "project",
            "project_domain",
            "enable",
            "may_exist",
        }
    )

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        mandatory: bool,
        name: str,
        domain: str,
        email: str | None = None,
        description: str | None = None,
        project: str | None = None,
        project_domain: str | None = None,
        enable: bool = True,
        may_exist: bool = True,
        role: str | None = None,
        add_suffix: bool = False,
        rotate: ops.SecretRotate = ops.SecretRotate.NEVER,
        extra_ops: list[dict | Callable] | None = None,
        extra_ops_process: ExtraOpsProcess | None = None,
    ):
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.username = name
        self.charm = charm
        self.add_suffix = add_suffix
        # add_suffix is used to add suffix to username to create unique user
        self.role = role
        self.rotate = rotate
        self.extra_ops = extra_ops
        self.extra_ops_process = extra_ops_process

        self._params = {}
        _locals = locals()
        for keys in self.resource_identifiers:
            value = _locals.get(keys)
            if value is not None:
                self._params[keys] = value

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for the relation."""
        import charms.keystone_k8s.v0.identity_resource as id_ops

        logger.debug("Setting up Identity Resource event handler")
        ops_svc = sunbeam_tracing.trace_type(id_ops.IdentityResourceRequires)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            ops_svc.on.provider_ready,
            self._on_provider_ready,
        )
        self.framework.observe(
            ops_svc.on.provider_goneaway,
            self._on_provider_goneaway,
        )
        self.framework.observe(
            ops_svc.on.response_available,
            self._on_response_available,
        )
        self.framework.observe(
            self.charm.on.secret_changed, self._on_secret_changed
        )
        self.framework.observe(
            self.charm.on.secret_rotate, self._on_secret_rotate
        )
        self.framework.observe(
            self.charm.on.secret_remove, self._on_secret_remove
        )
        return ops_svc

    def _hash_ops(self, ops: list) -> str:
        """Hash ops request."""
        return hashlib.sha256(json.dumps(ops).encode()).hexdigest()

    @property
    def label(self) -> str:
        """Secret label to share over keystone resource relation."""
        return self.CREDENTIALS_SECRET_PREFIX + self.username

    @property
    def config_label(self) -> str:
        """Secret label to template configuration from."""
        return self.CONFIGURE_SECRET_PREFIX + self.username

    @property
    def _create_user_tag(self) -> str:
        return "create_user_" + self.username

    @property
    def _delete_user_tag(self) -> str:
        return "delete_user_" + self.username

    def random_string(self, length: int) -> str:
        """Utility function to generate secure random string."""
        alphabet = string.ascii_letters + string.digits
        return "".join(secrets.choice(alphabet) for i in range(length))

    def _ensure_credentials(self, refresh_user: bool = False) -> str:
        credentials_id = self.charm.leader_get(self.label)
        suffix_length = 6
        password_length = 18

        if credentials_id:
            if refresh_user:
                username = self.username
                if self.add_suffix:
                    suffix = self.random_string(suffix_length)
                    username += "-" + suffix
                secret = self.model.get_secret(id=credentials_id)
                secret.set_content(
                    {
                        "username": username,
                        "password": self.random_string(password_length),
                    }
                )
            return credentials_id

        username = self.username
        password = self.random_string(password_length)
        if self.add_suffix:
            suffix = self.random_string(suffix_length)
            username += "-" + suffix
        secret = self.model.app.add_secret(
            {"username": username, "password": password},
            label=self.label,
            rotate=self.rotate,
        )
        if not secret.id:
            # We just created the secret, therefore id is always set
            raise RuntimeError("Secret id not set")
        self.charm.leader_set({self.label: secret.id})
        return secret.id

    def _grant_ops_secret(self, relation: ops.Relation):
        secret = self.model.get_secret(id=self._ensure_credentials())
        secret.grant(relation)

    def _get_credentials(self) -> tuple[str, str]:
        credentials_id = self._ensure_credentials()
        secret = self.model.get_secret(id=credentials_id)
        content = secret.get_content(refresh=True)
        return content["username"], content["password"]

    def get_config_credentials(self) -> tuple[str, str] | None:
        """Get credential from config secret."""
        credentials_id = self.charm.leader_get(self.config_label)
        if not credentials_id:
            return None
        secret = self.model.get_secret(id=credentials_id)
        content = secret.get_content(refresh=True)
        return content["username"], content["password"]

    def _update_config_credentials(self) -> bool:
        """Update config credentials.

        Returns True if credentials are updated, False otherwise.
        """
        credentials_id = self.charm.leader_get(self.config_label)
        username, password = self._get_credentials()
        content = {"username": username, "password": password}
        if credentials_id is None:
            secret = self.model.app.add_secret(
                content, label=self.config_label
            )
            if not secret.id:
                # We just created the secret, therefore id is always set
                raise RuntimeError("Secret id not set")
            self.charm.leader_set({self.config_label: secret.id})
            return True

        secret = self.model.get_secret(id=credentials_id)
        old_content = secret.get_content(refresh=True)
        if old_content != content:
            secret.set_content(content)
            return True
        return False

    def _create_user_request(self) -> dict:
        credentials_id = self._ensure_credentials()
        username, _ = self._get_credentials()
        requests = []
        domain = self._params["domain"]
        create_domain = {
            "name": "create_domain",
            "params": {"name": domain, "enable": True},
        }
        requests.append(create_domain)
        if self.role:
            create_role = {
                "name": "create_role",
                "params": {"name": self.role},
            }
            requests.append(create_role)
        params = self._params.copy()
        params.pop("name", None)
        create_user = {
            "name": "create_user",
            "params": {
                "name": username,
                "password": credentials_id,
                **params,
            },
        }
        requests.append(create_user)
        requests.extend(self._create_role_requests(username, domain))
        if self.extra_ops:
            for extra_op in self.extra_ops:
                if isinstance(extra_op, dict):
                    requests.append(extra_op)
                elif callable(extra_op):
                    requests.append(extra_op())
                else:
                    logger.debug(f"Invalid type of extra_op: {extra_op!r}")

        request = {
            "id": self._hash_ops(requests),
            "tag": self._create_user_tag,
            "ops": requests,
        }
        return request

    def _create_role_requests(
        self, username, domain: str | None
    ) -> list[dict]:
        requests = []
        if self.role:
            params = {
                "role": self.role,
            }
            if domain:
                params["domain"] = domain
                params["user_domain"] = domain
            project_domain = self._params.get("project_domain")
            if project_domain:
                params["project_domain"] = project_domain
            params["user"] = username
            grant_role_domain = {"name": "grant_role", "params": params}
            requests.append(grant_role_domain)
            project = self._params.get("project")
            if project:
                requests.append(
                    {
                        "name": "show_project",
                        "params": {
                            "name": project,
                            "domain": project_domain or domain,
                        },
                    }
                )
                params = {
                    "project": "{{ show_project[0].id }}",
                    "role": "{{ create_role[0].id }}",
                    "user": "{{ create_user[0].id }}",
                    "user_domain": "{{ create_domain[0].id }}",
                }
                if project_domain:
                    params["project_domain"] = (
                        "{{ show_project[0].domain_id }}"
                    )
                requests.append(
                    {
                        "name": "grant_role",
                        "params": params,
                    }
                )
        return requests

    def _delete_user_request(self, users: list[str]) -> dict:
        requests = []
        for user in users:
            params = {"name": user}
            domain = self._params.get("domain")
            if domain:
                params["domain"] = domain
            requests.append(
                {
                    "name": "delete_user",
                    "params": params,
                }
            )

        return {
            "id": self._hash_ops(requests),
            "tag": self._delete_user_tag,
            "ops": requests,
        }

    def _process_create_user_response(self, response: dict) -> None:
        if {op.get("return-code") for op in response.get("ops", [])} == {0}:
            logger.debug("Create user completed.")
            config_credentials = self.get_config_credentials()
            credentials_updated = self._update_config_credentials()
            if config_credentials and credentials_updated:
                username = config_credentials[0]
                self.add_user_to_delete_user_list(username)
        else:
            logger.debug("Error in creation of user ops " f"{response}")

    def add_user_to_delete_user_list(self, user: str) -> None:
        """Update users list to delete."""
        logger.debug(f"Adding user to delete list {user}")
        old_users = self.charm.leader_get("old_users")
        delete_users = json.loads(old_users) if old_users else []
        if user not in delete_users:
            delete_users.append(user)
            self.charm.leader_set({"old_users": json.dumps(delete_users)})

    def _process_delete_user_response(self, response: dict) -> None:
        deleted_users = []
        for op in response.get("ops", []):
            if op.get("return-code") == 0:
                deleted_users.append(op.get("value").get("name"))
            else:
                logger.debug(f"Error in running delete user for op {op}")

        if deleted_users:
            logger.debug(f"Deleted users: {deleted_users}")

        old_users = self.charm.leader_get("old_users")
        users_to_delete = json.loads(old_users) if old_users else []
        new_users_to_delete = [
            x for x in users_to_delete if x not in deleted_users
        ]
        self.charm.leader_set({"old_users": json.dumps(new_users_to_delete)})

    def _on_secret_changed(self, event: ops.SecretChangedEvent):
        logger.debug(
            f"secret-changed triggered for label {event.secret.label}"
        )

        # Secret change on configured user secret
        if event.secret.label == self.config_label:
            logger.debug(
                "Calling configure charm to populate user info in "
                "configuration files"
            )
            self.callback_f(event)
        else:
            logger.debug(
                "Ignoring the secret-changed event for label "
                f"{event.secret.label}"
            )

    def _on_secret_rotate(self, event: ops.SecretRotateEvent):
        # All the juju secrets are created on leader unit, so return
        # if unit is not leader at this stage instead of checking at
        # each secret.
        logger.debug(f"secret-rotate triggered for label {event.secret.label}")
        if not self.model.unit.is_leader():
            logger.debug("Not leader unit, no action required")
            return

        # Secret rotate on stack user secret sent to ops
        if event.secret.label == self.label:
            self._ensure_credentials(refresh_user=True)
            request = self._create_user_request()
            logger.debug(f"Sending ops request: {request}")
            self.interface.request_ops(request)
        else:
            logger.debug(
                "Ignoring the secret-rotate event for label "
                f"{event.secret.label}"
            )

    def _on_secret_remove(self, event: ops.SecretRemoveEvent):
        logger.debug(f"secret-remove triggered for label {event.secret.label}")
        if not self.model.unit.is_leader():
            logger.debug("Not leader unit, no action required")
            return

        # Secret remove on configured stack admin secret
        if event.secret.label == self.config_label:
            old_users = self.charm.leader_get("old_users")
            users_to_delete = json.loads(old_users) if old_users else []

            if not users_to_delete:
                return

            request = self._delete_user_request(users_to_delete)
            logger.debug(f"Sending ops request: {request}")
            self.interface.request_ops(request)
        else:
            logger.debug(
                "Ignoring the secret-remove event for label "
                f"{event.secret.label}"
            )

    def _on_provider_ready(self, event) -> None:
        """Handles response available  events."""
        logger.info("Handle response from identity ops")
        if not self.model.unit.is_leader():
            return
        self.interface.request_ops(self._create_user_request())
        self._grant_ops_secret(event.relation)
        self.callback_f(event)

    def _on_response_available(self, event) -> None:
        """Handles response available  events."""
        if not self.model.unit.is_leader():
            return
        logger.info("Handle response from identity ops")

        response = self.interface.response
        tag = response.get("tag")
        if tag == self._create_user_tag:
            self._process_create_user_response(response)
            if self.extra_ops_process is not None:
                self.extra_ops_process(event, response)
        elif tag == self._delete_user_tag:
            self._process_delete_user_response(response)
        self.callback_f(event)

    def _on_provider_goneaway(self, event) -> None:
        """Handle gone_away  event."""
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Whether the relation is ready."""
        return self.get_config_credentials() is not None


@sunbeam_tracing.trace_type
class CertificateTransferRequiresHandler(RelationHandler):
    """Handle certificate transfer relation on the requires side."""

    interface: "certificate_transfer.CertificateTransferRequires"

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for tls relation."""
        logger.debug("Setting up certificate transfer event handler")

        from charms.certificate_transfer_interface.v0.certificate_transfer import (
            CertificateTransferRequires,
        )

        recv_ca_cert = sunbeam_tracing.trace_type(CertificateTransferRequires)(
            self.charm, "receive-ca-cert"
        )
        self.framework.observe(
            recv_ca_cert.on.certificate_available,
            self._on_recv_ca_cert_available,
        )
        self.framework.observe(
            recv_ca_cert.on.certificate_removed, self._on_recv_ca_cert_removed
        )
        return recv_ca_cert

    def _on_recv_ca_cert_available(self, event: ops.framework.EventBase):
        self.callback_f(event)

    def _on_recv_ca_cert_removed(self, event: ops.framework.EventBase):
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Check if relation handler is ready."""
        return True

    def context(self) -> dict:
        """Context containing ca cert data."""
        receive_ca_cert_relations = list(
            self.model.relations[self.relation_name]
        )
        if not receive_ca_cert_relations:
            return {}

        ca_bundle = []
        for k, v in receive_ca_cert_relations[0].data.items():
            if isinstance(k, Unit) and k != self.model.unit:
                ca = v.get("ca")
                chain = json.loads(v.get("chain", "[]"))
                if ca and ca not in ca_bundle:
                    ca_bundle.append(ca)
                for chain_ in chain:
                    if chain_ not in ca_bundle:
                        ca_bundle.append(chain_)

        return {"ca_bundle": "\n".join(ca_bundle)}


@sunbeam_tracing.trace_type
class TraefikRouteHandler(RelationHandler):
    """Base class to handle traefik route relations."""

    interface: "traefik_route.TraefikRouteRequirer"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        callback_f: Callable,
        mandatory: bool = False,
        ingress_names: list | None = None,
    ) -> None:
        """Run constructor."""
        super().__init__(charm, relation_name, callback_f, mandatory)
        self.ingress_names = ingress_names or []

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for an Ingress relation."""
        logger.debug("Setting up ingress event handler")
        from charms.traefik_k8s.v0.traefik_route import (
            TraefikRouteRequirer,
        )

        interface = sunbeam_tracing.trace_type(TraefikRouteRequirer)(
            self.charm,
            self.model.get_relation(self.relation_name),  # type: ignore # TraefikRouteRequirer has safeguards against None
            self.relation_name,
            # note(gboutry): raw=True until we rework the TLS in requirer charms
            raw=True,
        )

        self.framework.observe(interface.on.ready, self._on_ingress_ready)
        self.framework.observe(
            self.charm.on[self.relation_name].relation_joined,
            self._on_traefik_relation_joined,
        )
        return interface

    def _on_traefik_relation_joined(
        self, event: ops.charm.RelationEvent
    ) -> None:
        """Handle traefik relation joined event."""
        # This is passed as None during the init method, so update the
        # relation attribute in TraefikRouteRequirer
        self.interface._relation = event.relation

    def _on_ingress_ready(self, event: ops.charm.RelationEvent) -> None:
        """Handle ingress relation changed events.

        `event` is an instance of
        `charms.traefik_k8s.v2.ingress.IngressPerAppReadyEvent`.
        """
        if self.interface.is_ready():
            self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Whether the handler is ready for use."""
        if self.charm.unit.is_leader():
            try:
                return bool(self.interface.external_host)
            except ModelError:
                return False
        else:
            return self.interface.is_ready()

    def context(self) -> dict:
        """Context containing ingress data.

        Returns dictionary of ingress_key: value
        ingress_key will be <ingress name>_ingress_path (replace - with _ in name)
        value will be /<model name>-<ingress name>
        """
        return {
            f"{name.replace('-', '_')}_ingress_path": f"/{self.charm.model.name}-{name}"
            for name in self.ingress_names
        }


@sunbeam_tracing.trace_type
class NovaServiceRequiresHandler(RelationHandler):
    """Handle nova service relation on the requires side."""

    interface: "nova_service.NovaServiceRequires"

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for Nova service relation."""
        import charms.nova_k8s.v0.nova_service as nova_svc

        logger.debug("Setting up Nova service event handler")
        svc = sunbeam_tracing.trace_type(nova_svc.NovaServiceRequires)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.config_changed,
            self._on_config_changed,
        )
        self.framework.observe(
            svc.on.goneaway,
            self._on_goneaway,
        )
        return svc

    def _on_config_changed(self, event: ops.framework.EventBase) -> None:
        """Handle config_changed  event."""
        logger.debug("Nova service provider config changed event received")
        self.callback_f(event)

    def _on_goneaway(self, event: ops.framework.EventBase) -> None:
        """Handle gone_away  event."""
        logger.debug("Nova service relation is departed/broken")
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        try:
            return bool(self.interface.nova_spiceproxy_url)
        except (AttributeError, KeyError):
            return False


@sunbeam_tracing.trace_type
class LogForwardHandler(RelationHandler):
    """Handle log forward relation on the requires side."""

    interface: "loki_push_api.LogForwarder"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        mandatory: bool = False,
    ):
        """Create a new log-forward handler.

        Create a new LogForwardHandler that handles initial
        events from the relation and invokes the provided callbacks based on
        the event raised.

        :param charm: the Charm class the handler is for
        :type charm: ops.charm.CharmBase
        :param relation_name: the relation the handler is bound to
        :type relation_name: str
        :param mandatory: If the relation is mandatory to proceed with
                          configuring charm
        :type mandatory: bool
        """
        super().__init__(charm, relation_name, lambda *args: None, mandatory)

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for log forward relation."""
        import charms.loki_k8s.v1.loki_push_api as loki_push_api

        logger.debug("Setting up log forward event handler")
        log_forwarder = sunbeam_tracing.trace_type(loki_push_api.LogForwarder)(
            self.charm,
            relation_name=self.relation_name,
        )
        return log_forwarder

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        return self.interface.is_ready()


@sunbeam_tracing.trace_type
class TracingRequireHandler(RelationHandler):
    """Handle tracing relation on the requires side."""

    interface: "tracing.TracingEndpointRequirer"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        mandatory: bool = False,
        protocols: list[str] | None = None,
    ) -> None:
        """Create a new tracing-relation handler.

        :param charm: the Charm class the handler
        :type charm: ops.charm.CharmBase
        :param relation_name: the relation the handler is bound to
        :type relation_name: str
        :param mandatory: If the relation is mandatory to proceed with
                          configuring charm.
        :type mandatory: bool
        """
        super().__init__(charm, relation_name, lambda *args: None, mandatory)
        if protocols is None:
            protocols = ["otlp_http"]
        self.protocols = protocols

    def setup_event_handler(self) -> ops.Object:
        """Configure event handlers for tracing relation."""
        import charms.tempo_coordinator_k8s.v0.tracing as tracing

        tracing_interface = sunbeam_tracing.trace_type(
            tracing.TracingEndpointRequirer
        )(
            self.charm,
            self.relation_name,
            protocols=self.protocols,  # type: ignore[arg-type]
        )

        return tracing_interface

    def tracing_endpoint(self) -> str | None:
        """Otlp endpoint for charm tracing."""
        if self.ready:
            return self.interface.get_endpoint("otlp_http")
        return None

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        return self.interface.is_ready()


@sunbeam_tracing.trace_type
class GnocchiServiceRequiresHandler(RelationHandler):
    """Handle gnocchi service relation on the requires side."""

    interface: "gnocchi_service.GnocchiServiceRequires"

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for Gnocchi service relation."""
        import charms.gnocchi_k8s.v0.gnocchi_service as gnocchi_svc

        logger.debug("Setting up Gnocchi service event handler")
        svc = sunbeam_tracing.trace_type(gnocchi_svc.GnocchiServiceRequires)(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.readiness_changed,
            self._on_gnocchi_service_readiness_changed,
        )
        self.framework.observe(
            svc.on.goneaway,
            self._on_gnocchi_service_goneaway,
        )
        return svc

    def _on_gnocchi_service_readiness_changed(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle config_changed  event."""
        logger.debug("Gnocchi service readiness changed event received")
        self.callback_f(event)

    def _on_gnocchi_service_goneaway(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle gone_away  event."""
        logger.debug("Gnocchi service gone away event received")
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        return self.interface.service_ready


@sunbeam_tracing.trace_type
class ServiceReadinessRequiresHandler(RelationHandler):
    """Handle service-ready relation on the requires side."""

    interface: "service_readiness.ServiceReadinessRequirer"

    def setup_event_handler(self) -> ops.framework.Object:
        """Configure event handlers for service-ready relation."""
        import charms.sunbeam_libs.v0.service_readiness as service_readiness

        logger.debug(
            f"Setting up service-ready event handler for {self.relation_name}"
        )
        svc = sunbeam_tracing.trace_type(
            service_readiness.ServiceReadinessRequirer
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.readiness_changed,
            self._on_remote_service_readiness_changed,
        )
        self.framework.observe(
            svc.on.goneaway,
            self._on_remote_service_goneaway,
        )
        return svc

    def _on_remote_service_readiness_changed(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle config_changed  event."""
        logger.debug(
            f"Remote service readiness changed event received for relation {self.relation_name}"
        )
        self.callback_f(event)

    def _on_remote_service_goneaway(
        self, event: ops.framework.EventBase
    ) -> None:
        """Handle gone_away  event."""
        logger.debug(
            "Remote service gone away event received for relation {self.relation_name}"
        )
        self.callback_f(event)
        if self.mandatory:
            self.status.set(BlockedStatus("integration missing"))

    @property
    def ready(self) -> bool:
        """Whether handler is ready for use."""
        return self.interface.service_ready


@sunbeam_tracing.trace_type
class ServiceReadinessProviderHandler(RelationHandler):
    """Handler for service-readiness relation on provider side."""

    interface: "service_readiness.ServiceReadinessProvider"

    def setup_event_handler(self):
        """Configure event handlers for service-readiness relation."""
        import charms.sunbeam_libs.v0.service_readiness as service_readiness

        logger.debug(f"Setting up event handler for {self.relation_name}")

        svc = sunbeam_tracing.trace_type(
            service_readiness.ServiceReadinessProvider
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            svc.on.service_readiness,
            self._on_service_readiness,
        )
        return svc

    def _on_service_readiness(self, event: ops.framework.EventBase) -> None:
        """Handle service readiness request event."""
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True


@sunbeam_tracing.trace_type
class CinderVolumeRequiresHandler(RelationHandler):
    """Handler for Cinder Volume relation."""

    interface: "sunbeam_cinder_volume.CinderVolumeRequires"

    def __init__(
        self,
        charm: "OSBaseOperatorCharm",
        relation_name: str,
        backend_key: str,
        callback_f: Callable,
        mandatory: bool = True,
    ):
        self.backend_key = backend_key
        super().__init__(charm, relation_name, callback_f, mandatory=mandatory)

    def setup_event_handler(self):
        """Configure event handlers for Cinder Volume relation."""
        import charms.cinder_volume.v0.cinder_volume as sunbeam_cinder_volume

        logger.debug("Setting up Cinder Volume event handler")
        cinder_volume = sunbeam_tracing.trace_type(
            sunbeam_cinder_volume.CinderVolumeRequires
        )(
            self.charm,
            self.relation_name,
            backend_key=self.backend_key,
        )
        self.framework.observe(
            cinder_volume.on.ready,
            self._on_cinder_volume_ready,
        )

        return cinder_volume

    def _on_cinder_volume_ready(self, event: ops.RelationEvent) -> None:
        """Handles Cinder Volume change events."""
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return self.interface.provider_ready()

    def snap(self) -> str | None:
        """Return snap name."""
        return self.interface.snap_name()


@sunbeam_tracing.trace_type
class TrustedDashboardProvidesHandler(RelationHandler):
    """Handler for identity service relation."""

    interface: "trusted_dashboard.TrustedDashboardProvider"

    def setup_event_handler(self):
        """Configure event handlers for the trusted dashboard relation."""
        logger.debug("Setting up trusted dashboard event handler")
        import charms.horizon_k8s.v0.trusted_dashboard as trusted_dashboard

        dashboard = trusted_dashboard.TrustedDashboardProvider(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            dashboard.on.providers_changed,
            self._on_providers_changed,
        )
        return dashboard

    def set_provider_info(self, trusted_dashboard: str) -> None:
        """Set the provider information for the trusted dashboard."""
        self.interface.set_provider_info(trusted_dashboard)

    def _on_providers_changed(self, event) -> None:
        if self.interface.fid_providers:
            self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True

    def context(self) -> dict:
        """Return context for the trusted dashboard relation."""
        return {
            "fid_providers": self.interface.fid_providers,
        }


@sunbeam_tracing.trace_type
class CORSOriginProvidesHandler(RelationHandler):
    """Handler for the cors-origin relation on the provider side."""

    interface: "cors_origin.CORSOriginProvider"

    def setup_event_handler(self):
        """Configure event handlers for the cors-origin relation."""
        logger.debug("Setting up cors-origin event handler")
        import charms.horizon_k8s.v0.cors_origin as cors_origin

        cors = cors_origin.CORSOriginProvider(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            self.charm.on[self.relation_name].relation_joined,
            self._on_cors_origin_joined,
        )
        return cors

    def _on_cors_origin_joined(self, event) -> None:
        self.callback_f(event)

    def set_provider_info(self, origin: str) -> None:
        """Publish the public origin to the cors-origin relation."""
        self.interface.set_provider_info(origin)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True


@sunbeam_tracing.trace_type
class CORSOriginRequiresHandler(RelationHandler):
    """Handler for the cors-origin relation on the requirer side."""

    interface: "cors_origin.CORSOriginRequirer"

    def setup_event_handler(self):
        """Configure event handlers for the cors-origin relation."""
        logger.debug("Setting up cors-origin event handler")
        import charms.horizon_k8s.v0.cors_origin as cors_origin

        cors = cors_origin.CORSOriginRequirer(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            cors.on.cors_origin_changed,
            self._on_cors_origin_changed,
        )
        return cors

    def _on_cors_origin_changed(self, event) -> None:
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True

    def context(self) -> dict:
        """Return context for rendering the cors section in template."""
        return {"allowed_origin": self.interface.get_horizon_origin() or ""}
