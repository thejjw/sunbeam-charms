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

"""Scenario (ops.testing state-transition) tests for cloudkitty-k8s."""

from pathlib import (
    Path,
)
from unittest.mock import (
    MagicMock,
)

import charm
import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ScenarioProperties,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_contains,
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    k8s_api_container,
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
        """All relations present → cloudkitty.conf is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "cloudkitty", "/etc/cloudkitty/cloudkitty.conf"
        )

    def test_cloudkitty_gnocchi_clients_use_admin_interface(
        self, ctx, complete_state
    ):
        """cloudkitty.conf renders admin interfaces for Gnocchi clients."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "cloudkitty",
            "/etc/cloudkitty/cloudkitty.conf",
            [
                "[fetcher_gnocchi]",
                "interface = admin",
                "[collector_gnocchi]",
            ],
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the WSGI service."""
        container = complete_state.get_container("cloudkitty")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("cloudkitty")
        assert "cloudkitty" in out_container.layers
        layer = out_container.layers["cloudkitty"]
        assert "wsgi-cloudkitty-api" in layer.to_dict().get("services", {})

        assert out_container.service_statuses.get("wsgi-cloudkitty-api") == (
            testing.pebble.ServiceStatus.ACTIVE
        )

    def test_pebble_ready_healthchecks(self, ctx, complete_state):
        """The online check probes the API's /healthcheck over HTTP."""
        container = complete_state.get_container("cloudkitty")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        checks = state_out.get_container("cloudkitty").plan.checks
        assert checks["online"].http == {
            "url": "http://localhost:8889/healthcheck"
        }
        assert checks["up"].exec == {"command": "service apache2 status"}

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        container = k8s_api_container("cloudkitty")
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        container = k8s_api_container("cloudkitty", can_connect=False)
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


class TestWSGISiteHandling:
    """The packaged cloudkitty-api site collides on port 8889 with our own."""

    @pytest.fixture()
    def handler(self):
        """Build the WSGI handler without running its ops constructor."""
        handler = charm.CloudkittyWSGIPebbleHandler.__new__(
            charm.CloudkittyWSGIPebbleHandler
        )
        handler.service_name = "cloudkitty"
        handler.write_config = MagicMock()
        handler.start_wsgi = MagicMock()
        handler.execute = MagicMock()
        return handler

    def test_init_service_disables_packaged_site(self, handler):
        """init_service disables cloudkitty-api before enabling wsgi-cloudkitty."""
        handler.init_service(None)

        commands = [call.args[0] for call in handler.execute.call_args_list]
        assert ["a2dissite", "cloudkitty-api"] in commands
        assert commands.index(
            ["a2dissite", "cloudkitty-api"]
        ) < commands.index(["a2ensite", "wsgi-cloudkitty"])


class TestScenarioProperties(ScenarioProperties):
    """Check cloudkitty-k8s across repeated Scenario events."""

    # CloudKitty consumes Loki endpoints directly in its configuration.
    pebble_log_forwarding = False
