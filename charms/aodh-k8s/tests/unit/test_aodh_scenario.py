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

"""Scenario (ops.testing state-transition) tests for aodh-k8s."""

import configparser
import dataclasses
from pathlib import (
    Path,
)
from urllib.parse import (
    parse_qs,
    urlparse,
)

import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    k8s_api_container,
    k8s_container,
    mandatory_relations_from_charmcraft,
    missing_relation_combinations,
    valkey_credentials_secret,
    valkey_relation_complete,
)

CHARM_ROOT = Path(__file__).parents[2]
MANDATORY_RELATIONS = mandatory_relations_from_charmcraft(CHARM_ROOT)

WORKER_CONTAINERS = [
    "aodh-evaluator",
    "aodh-notifier",
    "aodh-listener",
    "aodh-expirer",
]


def _all_containers_disconnected():
    """All containers in can_connect=False state."""
    containers = [
        k8s_api_container(
            "aodh-api",
            can_connect=False,
            extra_execs=[
                testing.Exec(command_prefix=["aodh-dbsync"], return_code=0),
            ],
        )
    ]
    for name in WORKER_CONTAINERS:
        containers.append(
            k8s_container(
                name,
                can_connect=False,
                execs=[testing.Exec(command_prefix=["sudo"], return_code=0)],
            )
        )
    return containers


class TestAllRelations:
    """With all relations complete the charm reaches active and configures the service."""

    def test_active_with_all_relations(self, ctx, complete_state):
        """Config-changed with all relations → ActiveStatus."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert state_out.unit_status == testing.ActiveStatus("")

    def test_config_file_written(self, ctx, complete_state):
        """All relations present → aodh.conf is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "aodh-api", "/etc/aodh/aodh.conf"
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the WSGI service."""
        container = complete_state.get_container("aodh-api")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

    def test_pebble_ready_without_relations_blocked(self, ctx, all_containers):
        """Pebble-ready but no relations → blocked."""
        container_obj = None
        for c in all_containers:
            if c.name == "aodh-api":
                container_obj = c
                break
        state_in = testing.State(leader=True, containers=all_containers)
        state_out = ctx.run(ctx.on.pebble_ready(container_obj), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        containers = _all_containers_disconnected()
        state_in = testing.State(leader=True, containers=containers)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert_unit_status(state_out, "blocked", "integration missing")


class TestBlockedWhenEachRelationMissing:
    """Parametrized: removing each mandatory relation one at a time → blocked/waiting."""

    @pytest.fixture()
    def _relation_combos(self, complete_relations):
        return missing_relation_combinations(
            MANDATORY_RELATIONS, complete_relations
        )

    @pytest.mark.parametrize(
        "missing_rel",
        sorted(MANDATORY_RELATIONS),
    )
    def test_blocked_when_relation_missing(
        self,
        ctx,
        complete_relations,
        complete_secrets,
        all_containers,
        missing_rel,
    ):
        """Charm should be blocked/waiting when a mandatory relation is removed."""
        remaining = [
            r for r in complete_relations if r.endpoint != missing_rel
        ]
        state_in = testing.State(
            leader=True,
            relations=remaining,
            containers=all_containers,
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
        self, ctx, complete_relations, complete_secrets, all_containers
    ):
        """Non-leader unit waits for leader to bootstrap."""
        state_in = testing.State(
            leader=False,
            relations=complete_relations,
            containers=all_containers,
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


COORDINATION_CA = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBvalkeytestca\n"
    "-----END CERTIFICATE-----"
)


def _coordination_section(state_out, ctx) -> dict:
    """Return the [coordination] section of the rendered aodh.conf."""
    path = assert_config_file_exists(
        state_out, ctx, "aodh-evaluator", "/etc/aodh/aodh.conf"
    )
    parser = configparser.RawConfigParser(
        strict=False, default_section="__unused__"
    )
    parser.read_string(path.read_text())
    if not parser.has_section("coordination"):
        return {}
    return dict(parser["coordination"])


def _coordination_ca(state_out, ctx) -> str:
    """Return the content of the rendered Valkey CA file."""
    path = assert_config_file_exists(
        state_out, ctx, "aodh-evaluator", "/etc/aodh/coordination-ca.pem"
    )
    return path.read_text().strip()


def _with_coordination(state, relation):
    """Return a copy of state with the coordination relation and secret."""
    return dataclasses.replace(
        state,
        relations=[*state.relations, relation],
        secrets=[*state.secrets, valkey_credentials_secret()],
    )


class TestCoordination:
    """Optional coordination (Valkey) relation renders [coordination]."""

    def test_no_relation_no_coordination(self, ctx, complete_state):
        """Without the relation no [coordination] section is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _coordination_section(state_out, ctx) == {}
        assert _coordination_ca(state_out, ctx) == ""

    def test_relation_tls_off_direct(self, ctx, complete_state):
        """Client TLS off: tooz connects to the primary Service."""
        relation = valkey_relation_complete(endpoint="coordination")
        state_in = _with_coordination(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _coordination_section(state_out, ctx) == {
            "backend_url": (
                "redis://relation-5-abc:s3cret@"
                "valkey-primary.m.svc.cluster.local:6379"
                f"?namespace={ctx.app_name}"
            )
        }
        assert _coordination_ca(state_out, ctx) == ""

    def test_relation_tls_on_sentinel(self, ctx, complete_state):
        """Client TLS on: Sentinel discovery over TLS with the Valkey CA."""
        relation = valkey_relation_complete(
            endpoint="coordination", tls=True, tls_ca=COORDINATION_CA
        )
        state_in = _with_coordination(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        url = urlparse(_coordination_section(state_out, ctx)["backend_url"])
        query = parse_qs(url.query)
        assert url.hostname == "valkey-0.valkey-endpoints.m.svc.cluster.local"
        assert url.port == 26380
        assert query["sentinel"] == ["primary"]
        assert len(query["sentinel_fallback"]) == 2
        assert query["ssl"] == ["true"]
        assert query["sentinel_ssl"] == ["true"]
        assert query["ssl_ca_certs"] == ["/etc/aodh/coordination-ca.pem"]
        assert query["namespace"] == [ctx.app_name]
        assert _coordination_ca(state_out, ctx) == COORDINATION_CA

    def test_requests_namespace_keys(self, ctx, complete_state):
        """Leader requests the keys of the app's tooz namespace."""
        relation = testing.Relation(
            endpoint="coordination", remote_app_name="valkey"
        )
        state_in = dataclasses.replace(
            complete_state, relations=[*complete_state.relations, relation]
        )
        state_out = ctx.run(ctx.on.relation_created(relation), state_in)

        data = state_out.get_relation(relation.id).local_app_data
        assert data["database"] == "*aodh-k8s*"

    def test_relation_broken_removes_coordination(self, ctx, complete_state):
        """Removing the optional relation drops the section, stays active."""
        relation = valkey_relation_complete(endpoint="coordination")
        state_in = _with_coordination(complete_state, relation)
        state_out = ctx.run(ctx.on.relation_broken(relation), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _coordination_section(state_out, ctx) == {}
