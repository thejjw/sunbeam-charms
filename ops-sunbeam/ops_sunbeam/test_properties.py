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

from collections.abc import (
    Callable,
    Mapping,
    Sequence,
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
    overload,
)

import jinja2
import ops
import pytest
from ops import (
    pebble,
    testing,
)
from ops_sunbeam.charm import (
    OSBaseOperatorCharmK8S,
)
from ops_sunbeam.test_utils_scenario import (
    cleanup_database_requires_events,
)

Context = testing.Context[ops.CharmBase]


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

    def bind(self, charm: ops.CharmBase) -> None:
        """Read declarations from the fixture's charm before its first hook."""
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

    def active(self, state: testing.State) -> object:
        """Require a healthy unit before comparing workload observations."""
        assert state.unit_status.name == "active", state.unit_status
        return self.observe(state)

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
