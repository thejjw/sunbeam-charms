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

"""Scenario (ops.testing state-transition) tests for openstack-images-sync-k8s."""

from pathlib import (
    Path,
)

import pytest
import yaml
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ConfigurationChanges,
    ScenarioProperties,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    k8s_container,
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
        """All relations present → config.yaml is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out,
            ctx,
            "openstack-images-sync",
            "/etc/openstack-images-sync/config.yaml",
        )

    def test_http_sync_conf_written(self, ctx, complete_state):
        """All relations present → http-sync.conf is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out,
            ctx,
            "openstack-images-sync",
            "/etc/apache2/sites-enabled/http-sync.conf",
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts services."""
        container = complete_state.get_container("openstack-images-sync")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("openstack-images-sync")
        assert "openstack-images-sync" in out_container.layers
        layer = out_container.layers["openstack-images-sync"]
        assert "images-sync" in layer.to_dict().get("services", {})

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        container = k8s_container(
            "openstack-images-sync",
            execs=[
                testing.Exec(command_prefix=["a2dissite"], return_code=0),
            ],
        )
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        container = k8s_container("openstack-images-sync", can_connect=False)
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


class TestWaitingNonLeader:
    """Non-leader behaviour without peer relation."""

    def test_waiting_non_leader(
        self, ctx, complete_relations, complete_secrets, container
    ):
        """Non-leader unit waits for leader to bootstrap.

        This charm has no peer relation, so is_leader_ready() always
        returns True.  However configure_app_non_leader checks
        self.bootstrapped() which requires unit_bootstrapped to have
        been set in a *previous* run.  On the very first run,
        unit_bootstrapped is set by configure_unit before
        configure_app runs, so the non-leader should reach active.
        """
        state_in = testing.State(
            leader=False,
            relations=complete_relations,
            containers=[container],
            secrets=complete_secrets,
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        # Without a peer relation the non-leader is not gated on leader
        # readiness, so it proceeds to active.
        assert state_out.unit_status == testing.ActiveStatus("")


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


class TestScenarioProperties(ConfigurationChanges, ScenarioProperties):
    """Check openstack-images-sync-k8s across repeated Scenario events."""

    option = "max-items"
    values = (100, 2)
    endpoint = "identity-service"
    workload = ("openstack-images-sync", "images-sync")

    def configured_value(self, unit):
        """Read the effective max-items setting."""
        path = assert_config_file_exists(
            unit.state,
            unit.ctx,
            self.workload[0],
            self.config_file,
        )
        return yaml.safe_load(path.read_text())["mirrors"][0]["max_items"]

    def assert_identity_endpoints(self, unit, internal, public):
        """The generated image index uses the public Keystone endpoint."""
        service = unit.state.get_container(self.workload[0]).plan.services[
            "images-sync"
        ]
        assert service.environment["OS_AUTH_URL"] == public
