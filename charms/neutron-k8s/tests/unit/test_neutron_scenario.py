#!/usr/bin/env python3

# Copyright 2025 Canonical Ltd.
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

"""Scenario (ops.testing state-transition) tests for neutron-k8s."""

from dataclasses import (
    replace,
)
from pathlib import (
    Path,
)

import pytest
from ops import (
    testing,
)
from ops.pebble import (
    ServiceStatus,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_contains,
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    mandatory_relations_from_charmcraft,
)

CHARM_ROOT = Path(__file__).parents[2]
MANDATORY_RELATIONS = mandatory_relations_from_charmcraft(CHARM_ROOT)


class TestAllRelations:
    """With all relations complete the charm reaches active and configures the service."""

    def test_active_with_all_relations(self, ctx, complete_state):
        """Config-changed with all relations → ActiveStatus."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert state_out.unit_status == testing.ActiveStatus("")

    def test_config_file_written(self, ctx, complete_state):
        """Render neutron.conf with the shared database recycle interval."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "neutron-server",
            "/etc/neutron/neutron.conf",
            ["connection_recycle_time = 60"],
        )

    @pytest.mark.parametrize("enabled", [False, True])
    @pytest.mark.parametrize("legacy_enabled", [False, True])
    def test_ovn_bgp_plugin(
        self, ctx, complete_state, enabled, legacy_enabled
    ):
        """Render each BGP service plugin when its own setting is enabled."""
        state = replace(
            complete_state,
            config={
                **complete_state.config,
                "enable-ovn-bgp": enabled,
                "enable-dynamic-routing": legacy_enabled,
            },
        )
        state_out = ctx.run(ctx.on.config_changed(), state)
        assert state_out.unit_status == testing.ActiveStatus("")
        config = assert_config_file_exists(
            state_out, ctx, "neutron-server", "/etc/neutron/neutron.conf"
        ).read_text()
        plugins = next(
            line.split("=", 1)[1].strip().split(",")
            for line in config.splitlines()
            if line.startswith("service_plugins =")
        )
        assert "ovn-router" in plugins
        assert ("ovn-bgp" in plugins) is enabled
        assert ("bgp" in plugins) is legacy_enabled

    @pytest.mark.parametrize("enabled", [False, True])
    def test_dynamic_routing_plugin(self, ctx, complete_state, enabled):
        """Opt-in renders BGP and the static scheduler with the OVN plugin."""
        state = replace(
            complete_state,
            config={
                **complete_state.config,
                "enable-dynamic-routing": enabled,
            },
        )
        state_out = ctx.run(ctx.on.config_changed(), state)
        config = assert_config_file_exists(
            state_out, ctx, "neutron-server", "/etc/neutron/neutron.conf"
        ).read_text()
        plugins = next(
            line.split("=", 1)[1].strip().split(",")
            for line in config.splitlines()
            if line.startswith("service_plugins =")
        )
        assert "ovn-router" in plugins
        assert ("bgp" in plugins) is enabled
        assert ("bgp_drscheduler_driver =" in config) is enabled
        assert any(
            command.command[-2:] == ["upgrade", "head"]
            and "neutron-dynamic-routing" in command.command
            for command in ctx.exec_history["neutron-server"]
        )
        if enabled:
            assert "bgp_dragent_scheduler.StaticScheduler" in config

    def test_ml2_config_file_written(self, ctx, complete_state):
        """All relations present → ml2_conf.ini is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out,
            ctx,
            "neutron-server",
            "/etc/neutron/plugins/ml2/ml2_conf.ini",
        )

    def test_neutron_conf_sets_nova_region(self, ctx, complete_state):
        """neutron.conf pins the Nova client to the configured region."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "neutron-server",
            "/etc/neutron/neutron.conf",
            ["[nova]", "region_name = RegionOne"],
        )

    def test_neutron_conf_sets_placement(self, ctx, complete_state):
        """neutron.conf renders the placement section with keystone auth."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "neutron-server",
            "/etc/neutron/neutron.conf",
            ["[placement]", "auth_type = password", "region_name = RegionOne"],
        )

    def test_neutron_conf_enables_qos_service_plugin(
        self, ctx, complete_state
    ):
        """The qos service plugin is registered so the QoS API is served."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        config_path = assert_config_file_exists(
            state_out, ctx, "neutron-server", "/etc/neutron/neutron.conf"
        )
        for line in config_path.read_text().splitlines():
            if line.startswith("service_plugins ="):
                service_plugins = [
                    plugin.strip()
                    for plugin in line.split("=", maxsplit=1)[1].split(",")
                ]
                assert "qos" in service_plugins
                break
        else:
            pytest.fail("service_plugins is missing from neutron.conf")


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the neutron-server service."""
        container = complete_state.get_container("neutron-server")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("neutron-server")
        assert "neutron-server" in out_container.layers
        layer = out_container.layers["neutron-server"]
        assert "wsgi-neutron-api" in layer.to_dict().get("services", {})

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        container = testing.Container(
            name="neutron-server",
            can_connect=True,
            execs=[
                testing.Exec(command_prefix=["a2dissite"], return_code=0),
                testing.Exec(command_prefix=["a2ensite"], return_code=0),
                testing.Exec(command_prefix=["sudo"], return_code=0),
            ],
        )
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        container = testing.Container(name="neutron-server", can_connect=False)
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert_unit_status(state_out, "blocked", "integration missing")


class TestBlockedWhenEachRelationMissing:
    """Parametrized: removing each mandatory relation one at a time → blocked/waiting."""

    @pytest.mark.parametrize(
        "missing_rel",
        sorted(MANDATORY_RELATIONS),
    )
    def test_blocked_when_relation_missing(
        self, ctx, complete_relations, complete_secrets, container, missing_rel
    ):
        """Charm should be blocked/waiting when a mandatory relation is removed."""
        remaining = [
            r for r in complete_relations if r.endpoint != missing_rel
        ]
        state_in = testing.State(
            leader=True,
            relations=remaining,
            containers=[container],
            secrets=complete_secrets,
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status.name in ("blocked", "waiting"), (
            f"Expected blocked/waiting when '{missing_rel}' missing, "
            f"got {state_out.unit_status}"
        )


class TestOvsdbCmsAbsentDoesNotStartWorkload:
    """The neutron workload must not run before ovsdb-cms is ready."""

    def test_workload_not_started_when_ovsdb_cms_absent(
        self, ctx, complete_relations, complete_secrets, container
    ):
        """With ovsdb-cms absent, the neutron-server services stay stopped."""
        remaining = [
            r for r in complete_relations if r.endpoint != "ovsdb-cms"
        ]
        state_in = testing.State(
            leader=True,
            relations=remaining,
            containers=[container],
            secrets=complete_secrets,
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert_unit_status(state_out, "blocked", "integration missing")

        service_statuses = (
            state_out.get_container("neutron-server").service_statuses or {}
        )
        for service in (
            "wsgi-neutron-api",
            "neutron-rpc-server",
            "neutron-periodic-workers",
        ):
            assert (
                service_statuses.get(service) is not ServiceStatus.ACTIVE
            ), f"{service} must not be active when ovsdb-cms is absent"


class TestWaitingNonLeader:
    """Non-leader with all relations should wait for leader readiness."""

    def test_waiting_non_leader(
        self, ctx, complete_relations, complete_secrets, container
    ):
        """Non-leader unit waits for leader to bootstrap."""
        state_in = testing.State(
            leader=False,
            relations=complete_relations,
            containers=[container],
            secrets=complete_secrets,
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert isinstance(state_out.unit_status, testing.WaitingStatus)
        assert "Leader not ready" in state_out.unit_status.message


class TestContainerDisconnectBlocksOrWaits:
    """Config-changed with disconnected containers → blocked/waiting."""

    def test_container_disconnect(self, ctx, complete_state):
        """Charm should block/wait when containers cannot connect."""
        assert_container_disconnect_causes_waiting_or_blocked(
            ctx, complete_state
        )


class TestRelationBrokenBlocksOrWaits:
    """Breaking each mandatory relation → blocked/waiting."""

    @pytest.mark.parametrize(
        "relation_endpoint",
        sorted(MANDATORY_RELATIONS),
    )
    def test_relation_broken(self, ctx, complete_state, relation_endpoint):
        """Charm should block/wait when a mandatory relation is broken."""
        assert_relation_broken_causes_blocked_or_waiting(
            ctx, complete_state, relation_endpoint
        )
