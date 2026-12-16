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

"""Scenario (ops.testing state-transition) tests for gnocchi-k8s."""

from pathlib import (
    Path,
)

import pytest
from charms.gnocchi_k8s.v0.gnocchi_service import (
    GnocchiServiceRequires,
)
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ScenarioProperties,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    k8s_api_container,
    k8s_container,
    mandatory_relations_from_charmcraft,
    sudo_exec,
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
        """All relations present → gnocchi.conf is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "gnocchi-api", "/etc/gnocchi/gnocchi.conf"
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the WSGI service."""
        container = complete_state.get_container("gnocchi-api")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("gnocchi-api")
        assert "gnocchi-api" in out_container.layers
        layer = out_container.layers["gnocchi-api"]
        assert "wsgi-gnocchi-api" in layer.to_dict().get("services", {})

        assert out_container.service_statuses.get("wsgi-gnocchi-api") == (
            testing.pebble.ServiceStatus.ACTIVE
        )

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        api_container = k8s_api_container("gnocchi-api")
        metricd_container = k8s_container(
            "gnocchi-metricd", execs=[sudo_exec()]
        )
        state_in = testing.State(
            leader=True, containers=[api_container, metricd_container]
        )
        state_out = ctx.run(ctx.on.pebble_ready(api_container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        api_container = k8s_api_container("gnocchi-api", can_connect=False)
        metricd_container = k8s_container(
            "gnocchi-metricd", can_connect=False, execs=[sudo_exec()]
        )
        state_in = testing.State(
            leader=True, containers=[api_container, metricd_container]
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert_unit_status(state_out, "blocked", "integration missing")


class TestBlockedWhenEachRelationMissing:
    """Parametrized: removing each mandatory relation one at a time → blocked/waiting."""

    @pytest.mark.parametrize(
        "missing_rel",
        sorted(MANDATORY_RELATIONS),
    )
    def test_blocked_when_relation_missing(
        self,
        ctx,
        complete_relations,
        complete_secrets,
        containers,
        missing_rel,
    ):
        """Charm should be blocked/waiting when a mandatory relation is removed."""
        remaining = [
            r for r in complete_relations if r.endpoint != missing_rel
        ]
        state_in = testing.State(
            leader=True,
            relations=remaining,
            containers=containers,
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
        self, ctx, complete_relations, complete_secrets, containers
    ):
        """Non-leader unit waits for leader to bootstrap."""
        state_in = testing.State(
            leader=False,
            relations=complete_relations,
            containers=containers,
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


class TestS3Backend:
    """S3 backend: charm reaches active and renders S3 driver config."""

    def test_active_with_s3_credentials(self, ctx, complete_state_s3):
        """Config-changed with S3 relation → ActiveStatus."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state_s3)
        assert state_out.unit_status == testing.ActiveStatus("")

    def test_s3_config_file_written(self, ctx, complete_state_s3):
        """S3 relation present → gnocchi.conf is rendered with S3 driver."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state_s3)
        assert_config_file_exists(
            state_out, ctx, "gnocchi-api", "/etc/gnocchi/gnocchi.conf"
        )
        container = state_out.get_container("gnocchi-api")
        fs = container.get_filesystem(ctx)
        content = (fs / "etc/gnocchi/gnocchi.conf").read_text()
        assert "driver = s3" in content
        assert "driver = ceph" not in content
        assert "s3_endpoint_url = http://s3.example.com:9000" in content
        assert "s3_region_name" not in content

    def test_s3_non_default_region_config_file_written(
        self, ctx, complete_state_s3_non_default_region
    ):
        """Non-default S3 regions are rendered in gnocchi.conf."""
        state_out = ctx.run(
            ctx.on.config_changed(), complete_state_s3_non_default_region
        )
        assert_config_file_exists(
            state_out, ctx, "gnocchi-api", "/etc/gnocchi/gnocchi.conf"
        )
        container = state_out.get_container("gnocchi-api")
        fs = container.get_filesystem(ctx)
        content = (fs / "etc/gnocchi/gnocchi.conf").read_text()
        assert "s3_region_name = us-east-2" in content

    def test_blocked_when_neither_ceph_nor_s3(
        self, ctx, state_no_storage_backend
    ):
        """All mandatory relations present but no storage backend → blocked."""
        state_out = ctx.run(ctx.on.config_changed(), state_no_storage_backend)
        assert isinstance(state_out.unit_status, testing.BlockedStatus)
        assert "s3-credentials or ceph" in state_out.unit_status.message


class TestScenarioProperties(ScenarioProperties):
    """Check gnocchi-k8s across repeated Scenario events."""

    def assert_publication(self, relation, state):
        """The Gnocchi client sees a ready service."""
        with self.consumer(
            relation, state, GnocchiServiceRequires
        ) as consumer:
            assert consumer.service_ready is True

    database_section = "indexer"
    database_option = "url"
