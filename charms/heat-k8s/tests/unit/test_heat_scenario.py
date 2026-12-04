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

"""Scenario (ops.testing state-transition) tests for heat-k8s."""

import configparser
import dataclasses
from pathlib import (
    Path,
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
    k8s_container,
    mandatory_relations_from_charmcraft,
    valkey_credentials_secret,
    valkey_relation_complete,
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
        """All relations present → heat.conf is rendered in heat-api."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "heat-api", "/etc/heat/heat.conf"
        )

    def test_cfn_config_file_written(self, ctx, complete_state):
        """All relations present → heat-api-cfn.conf is rendered in heat-api-cfn."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "heat-api-cfn", "/etc/heat/heat-api-cfn.conf"
        )


class TestPebbleReady:
    """Pebble-ready event with all relations → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready on heat-api adds a layer and starts the service."""
        container = complete_state.get_container("heat-api")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("heat-api")
        assert "heat-api" in out_container.layers
        layer = out_container.layers["heat-api"]
        assert "wsgi-heat-api" in layer.to_dict().get("services", {})

        assert out_container.service_statuses.get("wsgi-heat-api") == (
            testing.pebble.ServiceStatus.ACTIVE
        )

    def test_pebble_ready_stops_legacy_service(self, ctx, complete_state):
        """The standalone heat-api service from earlier revisions is stopped."""
        legacy_layer = testing.pebble.Layer(
            {
                "services": {
                    "heat-api": {
                        "override": "replace",
                        "command": "heat-api",
                    }
                }
            }
        )
        container = dataclasses.replace(
            complete_state.get_container("heat-api"),
            layers={"heat-api": legacy_layer},
            service_statuses={
                "heat-api": testing.pebble.ServiceStatus.ACTIVE,
            },
        )
        containers = [
            container if c.name == "heat-api" else c
            for c in complete_state.containers
        ]
        state_in = dataclasses.replace(complete_state, containers=containers)
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        statuses = state_out.get_container("heat-api").service_statuses
        assert statuses["wsgi-heat-api"] == testing.pebble.ServiceStatus.ACTIVE
        assert statuses["heat-api"] != testing.pebble.ServiceStatus.ACTIVE

    def test_pebble_ready_without_relations_blocked(self, ctx):
        """Pebble-ready but no relations → blocked."""
        containers = [
            k8s_container(
                "heat-api",
                execs=[
                    testing.Exec(command_prefix=["a2dissite"], return_code=0),
                    testing.Exec(command_prefix=["a2ensite"], return_code=0),
                    testing.Exec(
                        command_prefix=["heat-manage"], return_code=0
                    ),
                ],
            ),
            k8s_container(
                "heat-api-cfn",
                execs=[
                    testing.Exec(command_prefix=["a2dissite"], return_code=0),
                    testing.Exec(command_prefix=["a2ensite"], return_code=0),
                ],
            ),
            k8s_container("heat-engine"),
        ]
        state_in = testing.State(leader=True, containers=containers)
        container = state_in.get_container("heat-api")
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """No relations at all → blocked with 'integration missing'."""
        containers = [
            k8s_container("heat-api", can_connect=False),
            k8s_container("heat-api-cfn", can_connect=False),
            k8s_container("heat-engine", can_connect=False),
        ]
        state_in = testing.State(leader=True, containers=containers)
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


# heat-engine is the cache consumer. heat-api gets the same [cache] section
# because both read heat.conf; heat-api-cfn has its own conf file and does
# not use the cache.
HEAT_CONFS = {
    "heat-api": "/etc/heat/heat.conf",
    "heat-engine": "/etc/heat/heat.conf",
}
HEAT_CFN_CONF = "/etc/heat/heat-api-cfn.conf"
VALKEY_CA_FILE = "/etc/heat/distributed-cache-ca.pem"
VALKEY_CA = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBvalkeytestca\n"
    "-----END CERTIFICATE-----"
)


def _cache_section(state_out, ctx, container: str) -> dict:
    """Return the [cache] section of the conf file rendered in a container."""
    path = assert_config_file_exists(
        state_out, ctx, container, HEAT_CONFS[container]
    )
    # Keep [DEFAULT] keys out of the section so "not in" checks stay exact.
    parser = configparser.RawConfigParser(
        strict=False, default_section="__unused__"
    )
    parser.read_string(path.read_text())
    return dict(parser["cache"])


def _ca_file(state_out, ctx, container: str) -> str:
    """Return the Valkey CA file rendered in a container."""
    path = assert_config_file_exists(state_out, ctx, container, VALKEY_CA_FILE)
    return path.read_text().strip()


def _with_valkey(state, relation, secrets=(valkey_credentials_secret(),)):
    """Return a copy of state with the Valkey relation and secrets added."""
    return dataclasses.replace(
        state,
        relations=[*state.relations, relation],
        secrets=[*state.secrets, *secrets],
    )


def _without(relation, key):
    """Return a copy of the relation with a remote app data key removed."""
    data = dict(relation.remote_app_data)
    del data[key]
    return dataclasses.replace(relation, remote_app_data=data)


class TestDistributedCache:
    """Optional distributed-cache (Valkey) relation renders oslo.cache."""

    def test_no_relation_no_cache_backend(self, ctx, complete_state):
        """Without the relation no cache backend is configured."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in HEAT_CONFS:
            assert _cache_section(state_out, ctx, container) == {}
            assert _ca_file(state_out, ctx, container) == ""

    def test_relation_tls_off_direct_backend(self, ctx, complete_state):
        """Client TLS off → direct connection to the primary Service."""
        state_in = _with_valkey(complete_state, valkey_relation_complete())
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in HEAT_CONFS:
            assert _cache_section(state_out, ctx, container) == {
                "enabled": "true",
                "backend": "dogpile.cache.redis",
                "redis_server": "valkey-primary.m.svc.cluster.local:6379",
                "username": "relation-5-abc",
                "password": "s3cret",
            }
            assert _ca_file(state_out, ctx, container) == ""

    def test_relation_tls_on_sentinel_backend(self, ctx, complete_state):
        """Client TLS on → Sentinel discovery and the CA next to heat.conf."""
        relation = valkey_relation_complete(tls=True, tls_ca=VALKEY_CA)
        state_in = _with_valkey(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in HEAT_CONFS:
            assert _cache_section(state_out, ctx, container) == {
                "enabled": "true",
                "backend": "dogpile.cache.redis_sentinel",
                "redis_sentinels": ",".join(
                    f"valkey-{i}.valkey-endpoints.m.svc.cluster.local:26380"
                    for i in range(3)
                ),
                "redis_sentinel_service_name": "primary",
                "username": "relation-5-abc",
                "password": "s3cret",
                "tls_enabled": "true",
                "tls_cafile": VALKEY_CA_FILE,
            }
            assert _ca_file(state_out, ctx, container) == VALKEY_CA

    def test_cfn_gets_no_cache_config(self, ctx, complete_state):
        """heat-api-cfn does not use the cache: no [cache], no CA file."""
        relation = valkey_relation_complete(tls=True, tls_ca=VALKEY_CA)
        state_in = _with_valkey(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        conf = assert_config_file_exists(
            state_out, ctx, "heat-api-cfn", HEAT_CFN_CONF
        )
        assert "[cache]" not in conf.read_text()
        fs = state_out.get_container("heat-api-cfn").get_filesystem(ctx)
        assert not (fs / VALKEY_CA_FILE.lstrip("/")).exists()

    def test_requests_acl_key_pattern(self, ctx, complete_state):
        """Leader requests the whole keyspace and the secrets.

        oslo.cache hashes its keys, so a per-app prefix cannot match.
        """
        relation = testing.Relation(
            endpoint="distributed-cache", remote_app_name="valkey"
        )
        state_in = dataclasses.replace(
            complete_state, relations=[*complete_state.relations, relation]
        )
        state_out = ctx.run(ctx.on.relation_created(relation), state_in)

        data = state_out.get_relation(relation.id).local_app_data
        assert data["database"] == "*"
        assert "requested-secrets" in data

    @pytest.mark.parametrize("missing", ["secret-user", "endpoints"])
    def test_relation_incomplete_waits(self, ctx, complete_state, missing):
        """Endpoints or credentials not published → waiting, no backend."""
        relation = _without(valkey_relation_complete(), missing)
        state_in = _with_valkey(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.WaitingStatus(
            "(distributed-cache) integration incomplete"
        )
        for container in HEAT_CONFS:
            assert _cache_section(state_out, ctx, container) == {}

    @pytest.mark.parametrize(
        "secrets",
        [
            pytest.param((), id="secret-not-found"),
            pytest.param(
                (
                    dataclasses.replace(
                        valkey_credentials_secret(),
                        latest_content={"username": "relation-5-abc"},
                    ),
                ),
                id="password-missing",
            ),
        ],
    )
    def test_unreadable_credentials_no_backend(
        self, ctx, complete_state, secrets
    ):
        """Credentials secret missing or incomplete → waiting, no backend."""
        state_in = _with_valkey(
            complete_state, valkey_relation_complete(), secrets
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        # The handler is not ready until the credentials can be read.
        assert state_out.unit_status == testing.WaitingStatus(
            "(distributed-cache) integration incomplete"
        )
        for container in HEAT_CONFS:
            assert _cache_section(state_out, ctx, container) == {}

    def test_distributed_cache_is_optional(self):
        """The relation must never be treated as mandatory."""
        assert "distributed-cache" not in MANDATORY_RELATIONS
