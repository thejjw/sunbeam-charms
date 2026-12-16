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

"""Scenario (ops.testing state-transition) tests for horizon-k8s."""

import ast
from pathlib import (
    Path,
)

import pytest
from charms.horizon_k8s.v0.cors_origin import (
    CORSOriginRequirer,
)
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
        """All relations present → local_settings.py is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out,
            ctx,
            "horizon",
            "/etc/openstack-dashboard/local_settings.py",
        )

    def test_wsgi_site_config_written(self, ctx, complete_state):
        """Apache WSGI site config is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out,
            ctx,
            "horizon",
            "/etc/apache2/sites-available/wsgi-horizon.conf",
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the WSGI service."""
        container = complete_state.get_container("horizon")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("horizon")
        assert "horizon" in out_container.layers
        layer = out_container.layers["horizon"]
        assert "wsgi-horizon" in layer.to_dict().get("services", {})

        assert out_container.service_statuses.get("wsgi-horizon") == (
            testing.pebble.ServiceStatus.ACTIVE
        )

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        container = k8s_api_container(
            "horizon",
            extra_execs=[
                testing.Exec(command_prefix=["a2disconf"], return_code=0),
                testing.Exec(command_prefix=["python3"], return_code=0),
                testing.Exec(
                    command_prefix=[
                        "/usr/share/openstack-dashboard/manage.py"
                    ],
                    return_code=0,
                ),
            ],
        )
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        container = k8s_api_container("horizon", can_connect=False)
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


class TestActions:
    """Action tests for horizon-k8s."""

    def test_get_dashboard_url_action(self, ctx, complete_state):
        """Test the get-dashboard-url action returns the correct URL."""
        ctx.run(ctx.on.action("get-dashboard-url"), complete_state)
        assert ctx.action_results == {"url": "http://public-url:80/"}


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


class TestDirectUploadMode:
    """Horizon uses direct image upload mode."""

    def test_direct_upload_mode_in_config(self, ctx, complete_state):
        """local_settings.py should set HORIZON_IMAGES_UPLOAD_MODE to direct."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "horizon",
            "/etc/openstack-dashboard/local_settings.py",
            ["HORIZON_IMAGES_UPLOAD_MODE = 'direct'"],
        )


class TestCORSOriginRelation:
    """Horizon publishes its public origin over the cors-origin relation."""

    def test_origin_published_on_relation_joined(
        self, ctx, complete_relations, complete_secrets, container
    ):
        """When a requirer joins, Horizon writes its origin to the relation databag."""
        cors_relation = testing.Relation(
            endpoint="cors-origin",
            remote_app_name="glance",
        )
        state_in = testing.State(
            leader=True,
            relations=complete_relations + [cors_relation],
            containers=[container],
            secrets=complete_secrets,
        )
        state_out = ctx.run(ctx.on.relation_joined(cors_relation), state_in)

        out_relation = state_out.get_relation(cors_relation.id)
        origin = out_relation.local_app_data.get("origin")
        assert origin is not None
        assert origin.startswith("http")


class TestScenarioProperties(ScenarioProperties):
    """Check horizon-k8s across repeated Scenario events."""

    def assert_publication(self, relation, state):
        """The CORS consumer can read Horizon's origin."""
        if relation.endpoint != "cors-origin":
            return
        with self.consumer(relation, state, CORSOriginRequirer) as consumer:
            assert consumer.get_horizon_origin()

    def database_settings(self, unit):
        """Read Django's default database without executing the settings file."""
        path = assert_config_file_exists(
            unit.state,
            unit.ctx,
            self.workload[0],
            self.config_file,
        )
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "DATABASES"
                for t in node.targets
            ):
                db = ast.literal_eval(node.value)["default"]
                return (
                    db["HOST"],
                    int(db["PORT"]),
                    db["USER"],
                    db["PASSWORD"],
                    db["NAME"],
                )
        raise AssertionError("Missing Django DATABASES setting")
