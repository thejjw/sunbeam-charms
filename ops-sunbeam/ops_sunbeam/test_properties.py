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

"""Shared Scenario properties for reconciliation and provider recovery."""

import json
from collections.abc import (
    Callable,
    Iterator,
    Mapping,
    Sequence,
)
from configparser import (
    ConfigParser,
)
from contextlib import (
    closing,
    contextmanager,
)
from dataclasses import (
    replace,
)
from functools import (
    partial,
)
from pathlib import (
    Path,
)
from typing import (
    TypedDict,
    TypeVar,
    overload,
)
from urllib.parse import (
    urlsplit,
)

import jinja2
import ops
import pytest
import yaml
from ops import (
    pebble,
    testing,
)
from ops_sunbeam.charm import (
    OSBaseOperatorCharmK8S,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_exists,
    certificate_transfer_relation_complete,
    cleanup_database_requires_events,
    ingress_relation_complete,
    logging_relation_complete,
    tracing_relation_complete,
)

Consumer = TypeVar("Consumer")
Context = testing.Context[ops.CharmBase]

Check = Callable[["ReconciliationStability", Context, testing.State], None]
Cases = Iterator[tuple[str, Check]]
Connection = tuple[str, int, str, str, str]


class Metadata(TypedDict, total=False):
    """The parts of charmcraft.yaml used for test collection."""

    containers: Mapping[str, object]
    requires: Mapping[str, Mapping[str, object]]
    provides: Mapping[str, Mapping[str, object]]
    peers: Mapping[str, Mapping[str, object]]


def _app_data(relation: testing.RelationBase) -> Mapping[str, str]:
    """Expose the relation application data as a read-only mapping."""
    return relation.local_app_data


class _ConfiguredUnit:
    """Pass the output of each configuration event to the next."""

    def __init__(self, ctx: Context, state: testing.State) -> None:
        self.ctx = ctx
        self.on_start: Callable[[ops.CharmBase], None] | None = None
        self.state = state
        self.has_database = bool(state.get_relations("database"))

    def start(self) -> None:
        """Apply the initial configuration."""
        self.reconcile()

    def _run(self, event: testing.Event) -> None:
        """Pass the output of each hook to the next."""
        try:
            with self.ctx(event, self.state) as manager:
                if self.on_start is not None:
                    self.on_start(manager.charm)
                    self.on_start = None
                self.state = manager.run()
        finally:
            # The database library registers per-relation events on its class.
            if self.has_database:
                cleanup_database_requires_events()

    def reconcile(self) -> None:
        """Reapply the current configuration."""
        self._run(self.ctx.on.config_changed())

    def update_relation(self, updated: testing.RelationBase) -> None:
        """Change one relation without disturbing other integrations."""
        self.state = replace(
            self.state,
            relations=frozenset(
                updated if r.id == updated.id else r
                for r in self.state.relations
            ),
        )

    def remove_relation(self, relation_id: int) -> None:
        """Drop a relation without disturbing other consumers."""
        self.state = replace(
            self.state,
            relations=frozenset(
                r for r in self.state.relations if r.id != relation_id
            ),
        )

    def provider_changed(self, endpoint: str, data: dict[str, str]) -> None:
        """Publish changed keys on an established relation and run its hook."""
        (relation,) = self.state.get_relations(endpoint)
        assert isinstance(relation, testing.Relation)
        updated = replace(
            relation, remote_app_data={**relation.remote_app_data, **data}
        )
        self.update_relation(updated)
        self._run(self.ctx.on.relation_changed(updated))


class ScenarioUnit(_ConfiguredUnit):
    """One unit over successive Scenario hooks and replacement relations."""

    def __init__(
        self,
        ctx: Context,
        state: testing.State,
        endpoint: str,
        *,
        connected: bool = False,
        template: testing.Relation | None = None,
    ) -> None:
        super().__init__(ctx, state)
        if template is None:
            (current,) = state.get_relations(endpoint)
            assert isinstance(current, testing.Relation)
            template = current
            if not connected:
                self.remove_relation(template.id)
        self.select_provider(template)

    def select_provider(self, template: testing.Relation) -> None:
        """Select a relation for subsequent hooks without changing unit state."""
        self.template = template
        self.connected_id = template.id

    def start(self) -> None:
        """Start with a connected remote unit."""
        self.connect()

    def remote_app_data(self, relation: testing.Relation) -> Mapping[str, str]:
        """Supply data after the local unit has written its request."""
        return self.template.remote_app_data

    def connect(self, *, delayed: bool = False) -> None:
        """Deliver created once and joined then changed for each remote unit."""
        relation = testing.Relation(
            endpoint=self.template.endpoint,
            remote_app_name=self.template.remote_app_name,
            remote_units_data={},
        )
        self.state = replace(
            self.state, relations=frozenset([*self.state.relations, relation])
        )
        self._run(self.ctx.on.relation_created(relation))
        for remote, data in sorted(self.template.remote_units_data.items()):
            current = self.state.get_relation(relation)
            joined = replace(
                current,
                remote_units_data={**current.remote_units_data, remote: {}},
            )
            self.update_relation(joined)
            self._run(self.ctx.on.relation_joined(joined, remote_unit=remote))
            if delayed:
                # The first changed hook is guaranteed, complete data is not.
                self._run(
                    self.ctx.on.relation_changed(
                        self.state.get_relation(relation), remote_unit=remote
                    )
                )
            current = self.state.get_relation(relation)
            ready = replace(
                current,
                remote_app_data=self.remote_app_data(current),
                remote_units_data={**current.remote_units_data, remote: data},
            )
            self.update_relation(ready)
            self._run(self.ctx.on.relation_changed(ready, remote_unit=remote))
        self.connected_id = relation.id

    def disconnect(self) -> None:
        """Keep departing units visible until their respective hooks finish."""
        relation = self.state.get_relation(self.connected_id)
        assert isinstance(relation, testing.Relation)
        for remote in sorted(relation.remote_units_data, reverse=True):
            self._run(
                self.ctx.on.relation_departed(
                    relation, remote_unit=remote, departing_unit=remote
                )
            )
            current = self.state.get_relation(relation)
            remaining = dict(current.remote_units_data)
            del remaining[remote]
            relation = replace(current, remote_units_data=remaining)
            self.update_relation(relation)
        broken = replace(relation, remote_app_data={})
        self.update_relation(broken)
        self._run(self.ctx.on.relation_broken(broken))
        self.remove_relation(broken.id)

    def assert_unavailable(self) -> None:
        """A missing mandatory provider must be visible to the operator."""
        status = self.state.unit_status
        assert status.name in {"blocked", "waiting"}, status


def _primary_workload(charm: OSBaseOperatorCharmK8S) -> tuple[str, str]:
    """Resolve the primary service independently of the running Pebble plan."""
    wsgi = getattr(charm, "wsgi_container_name", None)
    container = wsgi or charm.service_name
    services = [
        getattr(handler, "wsgi_service_name") if wsgi else handler.service_name
        for handler in charm.pebble_handlers
        if handler.container_name == container
        and (not wsgi or hasattr(handler, "wsgi_service_name"))
    ]
    assert (
        len(services) == 1
    ), f"Set workload explicitly for {container!r}, found {services!r}"
    return container, services[0]


def _cache_templates(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Reuse compiled templates across hook invocations in one test."""
    cache = jinja2.FileSystemBytecodeCache(str(tmp_path))
    monkeypatch.setattr(
        jinja2,
        "Environment",
        partial(jinja2.Environment, bytecode_cache=cache),
    )


class ReconciliationStability:
    """Repeated configuration on an active unit preserves its workload."""

    @pytest.fixture(autouse=True)
    def cache_templates(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """Render every hook with its own inputs and a test-local bytecode cache."""
        _cache_templates(monkeypatch, tmp_path)

    @property
    def dependency(self) -> str | None:
        """Return the endpoint exercised during recovery, if any."""
        return None

    workload: tuple[str, str]

    pebble_log_forwarding = True
    config_file: str

    def workload_config(self, unit: _ConfiguredUnit) -> ConfigParser:
        """Read the INI file rendered for this workload."""
        path = assert_config_file_exists(
            unit.state, unit.ctx, self.workload[0], self.config_file
        )
        config = ConfigParser(interpolation=None, strict=False)
        config.read_string(path.read_text())
        return config

    def bind(self, charm: ops.CharmBase) -> None:
        """Read declarations from the fixture's charm before its first hook."""
        self.meta = charm.meta
        self.mandatory_relations: set[str] = getattr(
            charm, "mandatory_relations", set()
        )
        if isinstance(charm, OSBaseOperatorCharmK8S):
            if not hasattr(self, "workload"):
                self.workload = _primary_workload(charm)
            path = getattr(charm, "service_conf", None)
            if not hasattr(self, "config_file") and isinstance(path, str):
                self.config_file = path

    @overload
    def unit(
        self, ctx: Context, state: testing.State, endpoint: str
    ) -> ScenarioUnit:
        ...  # fmt: skip

    @overload
    def unit(
        self, ctx: Context, state: testing.State, endpoint: str | None = None
    ) -> _ConfiguredUnit:
        ...  # fmt: skip

    def unit(
        self, ctx: Context, state: testing.State, endpoint: str | None = None
    ) -> _ConfiguredUnit:
        """Use the fixture's context for the entire hook history."""
        state = self.initial_state(state)
        if endpoint is None:
            unit = _ConfiguredUnit(ctx, state)
        else:
            unit = ScenarioUnit(ctx, state, endpoint)
        unit.on_start = self.bind
        return unit

    def initial_state(self, state: testing.State) -> testing.State:
        """Supply any additional state required by this charm."""
        return state

    def observe(self, state: testing.State) -> object:
        """Check that the configured Pebble service is running."""
        container, service = self.workload
        workload = state.get_container(container)
        assert (
            workload.service_statuses[service] == pebble.ServiceStatus.ACTIVE
        )
        return workload.plan.services[service].to_dict()

    def assert_stopped(self, state: testing.State) -> None:
        """Check that the primary Pebble service has stopped."""
        container, service = self.workload
        assert (
            state.get_container(container).service_statuses[service]
            == pebble.ServiceStatus.INACTIVE
        )

    def active(self, state: testing.State) -> object:
        """Require a healthy unit before comparing workload observations."""
        assert state.unit_status.name == "active", state.unit_status
        return self.observe(state)

    @classmethod
    def consumer_cases(cls, metadata: Metadata) -> Cases:
        """Use a dedicated workload check when the charm can observe it."""
        pebble = bool(metadata.get("containers"))
        for name, spec in metadata.get("requires", {}).items():
            if spec.get("scope") == "container":
                yield f"subordinate-{name}", partial(
                    cls.check_lifecycle, role="subordinate", endpoint=name
                )
                continue
            interface = spec["interface"]
            required = not spec.get("optional", False)
            if (
                interface == "rabbitmq"
                and required
                and (
                    pebble
                    or cls.assert_stopped
                    is not ReconciliationStability.assert_stopped
                )
            ):
                yield f"{name}-removal", partial(
                    cls.check_amqp_removal, endpoint=name
                )
                continue
            # Only the primary database uses the service's main connection.
            if (
                interface == "mysql_client"
                and name == "database"
                and (
                    pebble
                    or cls.database_settings
                    is not ReconciliationStability.database_settings
                )
            ):
                yield "database-handoff", cls.check_database_handoff
                continue
            if interface == "keystone" and pebble:
                for first, port in (("internal", 8443), ("public", 5000)):
                    yield f"identity-endpoints-{first}", partial(
                        cls.check_identity_endpoint_changes,
                        endpoint=name,
                        first=first,
                        port=port,
                    )
                continue
            if (
                interface == "loki_push_api"
                and pebble
                and cls.pebble_log_forwarding
            ):
                yield "log-target", partial(
                    cls.check_log_target, endpoint=name
                )
            if name != getattr(cls, "endpoint", None):
                role = "requires" if required else "optional"
                yield f"{role}-{name}", partial(
                    cls.check_lifecycle, role=role, endpoint=name
                )

    @classmethod
    def relation_cases(cls, metadata: Metadata) -> Cases:
        """Collect consumer, provider and peer checks from charm metadata."""
        yield from cls.consumer_cases(metadata)
        for role, endpoints in (
            ("provides", metadata.get("provides", {})),
            ("peers", metadata.get("peers", {})),
        ):
            for name, spec in endpoints.items():
                kind = role
                if spec.get("scope") == "container":
                    kind = "subordinate"
                elif name == getattr(cls, "endpoint", None):
                    if not issubclass(cls, ScenarioProperties):
                        continue
                    kind = "requires"
                yield f"{kind}-{name}", partial(
                    cls.check_lifecycle, role=kind, endpoint=name
                )

    @classmethod
    def pytest_generate_tests(cls, metafunc: pytest.Metafunc) -> None:
        """Collect one named case for each applicable relation check."""
        if "relation_check" not in metafunc.fixturenames:
            return
        assert metafunc.module.__file__ is not None
        root = Path(metafunc.module.__file__).parents[2]
        metadata = yaml.safe_load((root / "charmcraft.yaml").read_text())
        metafunc.parametrize(
            "relation_check",
            [
                pytest.param(check, id=name)
                for name, check in cls.relation_cases(metadata)
            ],
        )

    def test_relation_lifecycle(
        self,
        ctx: Context,
        complete_state: testing.State,
        relation_check: Check,
    ) -> None:
        """Exercise the selected contract against an isolated unit."""
        relation_check(self, ctx, complete_state)

    def check_lifecycle(
        self,
        ctx: Context,
        complete_state: testing.State,
        role: str,
        endpoint: str,
    ) -> None:
        """Keep a working unit through changes to one integration at a time."""
        unit = self.unit(ctx, complete_state, self.dependency)
        unit.start()
        self.active(unit.state)
        if role == "peers":
            self.check_peer(unit, endpoint)
        elif role == "subordinate":
            # Removing the principal would remove the subordinate itself.
            (principal,) = unit.state.get_relations(endpoint)
            unit._run(unit.ctx.on.relation_changed(principal))
            unit.reconcile()
            self.active(unit.state)
        else:
            self.check_relation(unit, endpoint, role)

    def check_peer(self, unit: _ConfiguredUnit, endpoint: str) -> None:
        """Preserve the application data when a peer departs and leadership changes."""
        (peer,) = unit.state.get_relations(endpoint)
        assert isinstance(peer, testing.PeerRelation)
        published = dict(_app_data(peer))
        remote = max(peer.peers_data, default=0) + 1
        joined = replace(peer, peers_data={**peer.peers_data, remote: {}})
        unit.update_relation(joined)
        unit._run(unit.ctx.on.relation_joined(joined, remote_unit=remote))
        current = unit.state.get_relation(peer)
        unit._run(unit.ctx.on.relation_changed(current, remote_unit=remote))
        current = unit.state.get_relation(peer)
        unit._run(
            unit.ctx.on.relation_departed(
                current, remote_unit=remote, departing_unit=remote
            )
        )
        current = unit.state.get_relation(peer)
        remaining = dict(current.peers_data)
        del remaining[remote]
        unit.update_relation(replace(current, peers_data=remaining))
        unit.reconcile()
        self.active(unit.state)
        assert (
            published.items()
            <= _app_data(unit.state.get_relation(peer)).items()
        )

        unit.state = replace(unit.state, leader=False)
        unit.reconcile()
        assert unit.state.unit_status.name == "active"
        assert _app_data(unit.state.get_relation(peer)) == _app_data(current)
        unit.state = replace(unit.state, leader=True)
        unit._run(unit.ctx.on.leader_elected())
        unit.reconcile()
        unit.reconcile()
        self.active(unit.state)

    def check_relation(
        self, unit: _ConfiguredUnit, endpoint: str, role: str
    ) -> None:
        """Restore an established relation or withdraw a newly attached one."""
        interface = self.meta.relations[endpoint].interface_name
        assert interface, endpoint
        if endpoint in self.mandatory_relations:
            role = "requires"
        existing = unit.state.get_relations(endpoint)
        if existing:
            other = ScenarioUnit(
                unit.ctx, unit.state, endpoint, connected=True
            )
        else:
            assert role != "requires", endpoint
            factory = (
                {
                    "loki_push_api": logging_relation_complete,
                    "tracing": tracing_relation_complete,
                    "ingress": ingress_relation_complete,
                    "certificate_transfer": certificate_transfer_relation_complete,
                }.get(interface, testing.Relation)
                if role == "optional"
                else testing.Relation
            )
            other = ScenarioUnit(
                unit.ctx,
                unit.state,
                endpoint,
                template=factory(endpoint=endpoint),
            )
            other.connect()
        (relation,) = other.state.get_relations(endpoint)
        if interface == "tracing":
            assert "otlp_http" in json.loads(_app_data(relation)["receivers"])
        if role == "provides":
            assert isinstance(relation, testing.Relation)
            self.assert_publication(relation, other.state)
        other.disconnect()
        if role == "requires":
            other.assert_unavailable()
            if interface == "rabbitmq" and (
                hasattr(self, "workload")
                or type(self).assert_stopped
                is not ReconciliationStability.assert_stopped
            ):
                self.assert_stopped(other.state)
        if existing:
            other.connect(delayed=True)
        else:
            other.reconcile()
        self.active(other.state)

    def assert_publication(
        self, relation: testing.Relation, state: testing.State
    ) -> None:
        """Check any provider-specific promises before the consumer departs."""

    @contextmanager
    def consumer(
        self,
        relation: testing.Relation,
        state: testing.State,
        requires: Callable[[ops.CharmBase, str], Consumer],
    ) -> Iterator[Consumer]:
        """Read the provider's application data through the real requirer."""
        endpoint = relation.endpoint
        interface = self.meta.provides[endpoint].interface_name
        meta = {
            "name": relation.remote_app_name,
            "requires": {endpoint: {"interface": interface}},
        }
        remote = testing.Relation(
            endpoint,
            remote_app_name=self.meta.name,
            remote_app_data=dict(relation.local_app_data),
        )
        grants = [
            testing.Secret(
                id=secret.id, tracked_content=secret.tracked_content
            )
            for secret in state.secrets
            if relation.remote_app_name
            in secret.remote_grants.get(relation.id, ())
        ]
        with closing(testing.Context(ops.CharmBase, meta=meta)) as ctx:
            with ctx(
                ctx.on.relation_changed(remote),
                testing.State(relations=[remote], secrets=grants),
            ) as event:
                consumer = requires(event.charm, endpoint)
                event.run()
                yield consumer

    database_section = "database"
    database_option = "connection"

    def database_settings(self, unit: ScenarioUnit) -> Connection:
        """Read the connection from the workload's configuration file."""
        config = self.workload_config(unit)
        connection = config[self.database_section][self.database_option]
        return self.parse_connection(connection)

    @staticmethod
    def parse_connection(connection: str) -> Connection:
        """Return the endpoint and credentials consumed by the SQL driver."""
        url = urlsplit(connection)
        assert url.scheme == "mysql+pymysql"
        assert url.path.strip("/")
        assert url.hostname and url.port is not None
        assert url.username is not None and url.password is not None
        return (
            url.hostname,
            url.port,
            url.username,
            url.password,
            url.path.lstrip("/"),
        )

    def check_database_handoff(
        self, ctx: Context, complete_state: testing.State
    ) -> None:
        """A replacement provider may change both its address and its secret."""
        unit = self.unit(ctx, complete_state, "database")
        providers = [
            ("192.0.2.42", 13306, "user1", "pass1"),
            ("192.0.2.43", 13307, "user2", "pass2"),
        ]
        for address, port, user, password in providers:
            if unit.state.get_relations("database"):
                unit.disconnect()
            secret = testing.Secret(
                tracked_content={
                    "username": user,
                    "password": password,
                }
            )
            unit.state = replace(
                unit.state, secrets=unit.state.secrets | {secret}
            )
            unit.template = replace(
                unit.template,
                remote_app_data={
                    **unit.template.remote_app_data,
                    "endpoints": f"{address}:{port}",
                    "secret-user": secret.id,
                },
            )
            unit.connect()
            self.active(unit.state)
            (relation,) = unit.state.get_relations("database")
            name = _app_data(relation)["database"]
            assert self.database_settings(unit) == (
                address,
                port,
                user,
                password,
                name,
            )

    def assert_identity_endpoints(
        self, unit: _ConfiguredUnit, internal: str, public: str
    ) -> None:
        """Check the middleware settings read by the OpenStack service."""
        config = self.workload_config(unit)
        middleware = config["keystone_authtoken"]
        assert middleware["auth_url"] == internal
        assert middleware["www_authenticate_uri"] == public

    def check_identity_endpoint_changes(
        self,
        ctx: Context,
        complete_state: testing.State,
        endpoint: str,
        first: str,
        port: int,
    ) -> None:
        """Ingress changes do not replace the identity-service relation."""
        unit = self.unit(ctx, complete_state)
        unit.reconcile()
        self.active(unit.state)
        urls = {
            "internal": "https://internal.example/v3",
            "public": "https://public.example/v3",
        }
        second = "public" if first == "internal" else "internal"
        for index, route in enumerate((first, second, first, None)):
            if route is None:
                # Without public ingress Keystone publishes its internal URL.
                urls["public"] = urls["internal"]
            else:
                urls[route] = (
                    f"https://{route}.example:{port}/cloud-{index}/v3"
                )
            internal = urlsplit(urls["internal"])
            assert internal.hostname is not None
            unit.provider_changed(
                endpoint,
                {
                    "internal-host": internal.hostname,
                    "internal-port": str(internal.port or 443),
                    "internal-protocol": internal.scheme,
                    "internal-auth-url": urls["internal"],
                    "admin-auth-url": urls["internal"],
                    "public-auth-url": urls["public"],
                },
            )
            self.active(unit.state)
            self.assert_identity_endpoints(
                unit, urls["internal"], urls["public"]
            )

    def check_amqp_removal(
        self, ctx: Context, complete_state: testing.State, endpoint: str
    ) -> None:
        """Stop the workload on broker loss and restart it on recovery."""
        unit = self.unit(ctx, complete_state, endpoint)
        unit.connect()
        self.active(unit.state)
        unit.disconnect()
        unit.assert_unavailable()
        self.assert_stopped(unit.state)
        unit.connect(delayed=True)
        self.active(unit.state)

    def check_log_target(
        self, ctx: Context, complete_state: testing.State, endpoint: str
    ) -> None:
        """Forward to the requested URL when the relation is ready."""
        url = "http://loki.example:3100/loki/api/v1/push"
        unit = self.unit(ctx, complete_state, self.dependency)
        unit.start()
        self.active(unit.state)
        other = ScenarioUnit(
            unit.ctx,
            unit.state,
            endpoint,
            template=logging_relation_complete(endpoint=endpoint, url=url),
        )
        other.connect()
        containers = [c.name for c in other.state.containers if c.can_connect]
        assert containers
        for name in containers:
            targets = other.state.get_container(name).plan.to_dict()[
                "log-targets"
            ]
            assert targets["loki/0"]["location"] == url
            assert "all" in targets["loki/0"]["services"]

    def test_reconciliation_stable(
        self, ctx: Context, complete_state: testing.State
    ) -> None:
        """Compare every reconciliation with the first successful one."""
        unit = self.unit(ctx, complete_state, self.dependency)
        unit.start()
        expected = self.active(unit.state)
        for _ in range(4):
            unit.reconcile()
            assert self.active(unit.state) == expected


class ScenarioProperties(ReconciliationStability):
    """Check one mandatory endpoint with one remote unit.

    Supply ctx and complete_state fixtures. Override
    endpoint for a dependency other than database, workload for a
    custom Pebble service, and observe for non-Pebble charms.
    The same provider returns with fresh relation IDs and unchanged data.
    """

    endpoint = "database"

    @property
    def dependency(self) -> str:
        """The relation replaced during recovery tests."""
        return self.endpoint

    @pytest.mark.parametrize(
        "outages",
        [
            pytest.param([(0, True), (1, False)], id="delayed-then-retry"),
            pytest.param([(0, False), (2, True)], id="repeat-with-retries"),
            pytest.param([(1, False), (0, True)], id="retry-then-delay"),
        ],
    )
    def test_dependency_recovers(
        self,
        ctx: Context,
        complete_state: testing.State,
        outages: Sequence[tuple[int, bool]],
    ) -> None:
        """Break a working relation and retry before each replacement."""
        unit = self.unit(ctx, complete_state, self.dependency)
        unit.connect()
        expected = self.active(unit.state)
        for retries, delayed in outages:
            unit.disconnect()
            unit.assert_unavailable()
            for _ in range(retries):
                unit.reconcile()
                unit.assert_unavailable()
            unit.connect(delayed=delayed)
            assert self.active(unit.state) == expected

    @pytest.mark.parametrize("attempts", [1, 3])
    def test_unavailable_until_ready(
        self, ctx: Context, complete_state: testing.State, attempts: int
    ) -> None:
        """Check startup before and after the provider arrives."""
        unit = self.unit(ctx, complete_state, self.dependency)
        for _ in range(attempts):
            unit.reconcile()
            unit.assert_unavailable()
        unit.connect()
        self.active(unit.state)


class ReadyServiceProvider(ScenarioProperties):
    """The service is ready from a related application's perspective."""

    def assert_publication(
        self, relation: testing.Relation, state: testing.State
    ) -> None:
        """Decode the readiness signal as the consumer does."""
        from charms.sunbeam_libs.v0.service_readiness import (
            ServiceReadinessRequirer,
        )

        with self.consumer(
            relation, state, ServiceReadinessRequirer
        ) as service:
            assert service.service_ready is True


class ProviderConsistency(ReconciliationStability):
    """Republish equivalent data to each new consumer of an unchanged provider."""

    endpoint: str

    @pytest.fixture()
    def provider_state(self, complete_state: testing.State) -> testing.State:
        """Include a consumer relation as the template for new connections."""
        return complete_state

    def publication(self, state: testing.State) -> object:
        """Validate and return the consumer-visible part of the state."""
        return self.observe(state)

    @pytest.mark.parametrize("gaps", [[0, 2], [2, 0]])
    def test_consumer_reconnects(
        self, ctx: Context, provider_state: testing.State, gaps: Sequence[int]
    ) -> None:
        """A new consumer must not need a subsequent config change to get data."""
        unit = self.unit(ctx, provider_state, self.endpoint)
        unit.reconcile()
        unit.connect()
        expected = self.publication(unit.state)
        for repeats in gaps:
            unit.disconnect()
            for _ in range(repeats):
                unit.reconcile()
            unit.connect()
            assert self.publication(unit.state) == expected


class ConfigurationChanges(ReconciliationStability):
    """Check the workload after setting, changing and clearing a Juju option."""

    option: str
    values: tuple[str | int | float | bool, ...]

    def configured_value(self, unit: _ConfiguredUnit) -> object:
        """Read the effective value from the workload or the consumer."""
        raise NotImplementedError

    def test_configuration_round_trip(
        self, ctx: Context, complete_state: testing.State
    ) -> None:
        """Removing an override restores the original value on the same unit."""
        unit = self.unit(ctx, complete_state)
        original = unit.state.config
        for value in [None, *self.values, None]:
            config = dict(original)
            if value is not None:
                config[self.option] = value
            unit.state = replace(unit.state, config=config)
            unit.reconcile()
            assert (
                unit.state.unit_status.name == "active"
            ), unit.state.unit_status
            expected = (
                original.get(
                    self.option, self.meta.config[self.option].default
                )
                if value is None
                else value
            )
            assert self.configured_value(unit) == expected


class SwitchConfigProvider(ProviderConsistency):
    """Check that the configured secret reference reaches an existing consumer."""

    endpoint = "switch-config"

    @pytest.fixture()
    def complete_state(self, valid_state: testing.State) -> testing.State:
        """Start with an established switch consumer."""
        return valid_state

    def observe(self, state: testing.State) -> Mapping[str, str]:
        """Publish the configured secret reference to Neutron."""
        (relation,) = state.get_relations(self.endpoint)
        data = _app_data(relation)
        assert data["switch-config"] == state.config["conf-secrets"]
        return data

    @pytest.mark.parametrize(
        "rollbacks", [[True, False], [False, False, True]]
    )
    def test_secret_replacement(
        self,
        ctx: Context,
        complete_state: testing.State,
        rollbacks: Sequence[bool],
    ) -> None:
        """Switch between valid references without changing the relation."""
        initial = complete_state.config["conf-secrets"]
        assert isinstance(initial, str)
        original = complete_state.get_secret(id=initial)
        unit = self.unit(ctx, complete_state)
        unit.reconcile()
        self.active(unit.state)
        for rollback in rollbacks:
            replacement = testing.Secret(
                tracked_content=original.tracked_content, owner="app"
            )
            unit.state = replace(
                unit.state, secrets=unit.state.secrets | {replacement}
            )
            for ref in (
                [replacement.id, initial] if rollback else [replacement.id]
            ):
                unit.state = replace(
                    unit.state,
                    config={
                        **unit.state.config,
                        "conf-secrets": ref,
                    },
                )
                unit.reconcile()
                self.active(unit.state)
