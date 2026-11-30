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

"""Scenario tests for nova-k8s charm.

Nova is the most complex K8s charm: 4 containers, 3 databases, placement
relation, traefik-route relations, and multi-step db-sync commands.
"""

import configparser
import dataclasses
import json
from pathlib import (
    Path,
)

import charm
import pytest
from ops import pebble as ops_pebble
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    amqp_relation_complete,
    assert_config_file_contains,
    assert_config_file_exists,
    assert_config_file_not_contains,
    db_credentials_secret,
    db_relation_complete,
    identity_service_relation_complete,
    identity_service_secret,
    ingress_relation_complete,
    mandatory_relations_from_charmcraft,
    peer_relation,
    traefik_route_relation_complete,
    valkey_credentials_secret,
    valkey_relation_complete,
)

CHARM_ROOT = Path(__file__).parents[2]
MANDATORY_RELATIONS = mandatory_relations_from_charmcraft(CHARM_ROOT)

# ---------------------------------------------------------------------------
# Secret IDs – one per database + one for identity-service
# ---------------------------------------------------------------------------
DB_SECRET_ID = "secret:db-creds"
API_DB_SECRET_ID = "secret:api-db-creds"
CELL_DB_SECRET_ID = "secret:cell-db-creds"
ID_SECRET_ID = "secret:id-svc-creds"
METADATA_SECRET_ID = "secret:metadata-proxy"

# ---------------------------------------------------------------------------
# Mandatory relations (non-optional requires from charmcraft.yaml)
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Container names
# ---------------------------------------------------------------------------
CONTAINERS = [
    "nova-api",
    "nova-scheduler",
    "nova-conductor",
    "nova-spiceproxy",
]


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------


def _nova_api_container(can_connect: bool = True) -> testing.Container:
    """Nova API container with exec mocks for a2ensite, a2dissite, db-sync."""
    return testing.Container(
        name="nova-api",
        can_connect=can_connect,
        execs=[
            testing.Exec(command_prefix=["a2dissite"], return_code=0),
            testing.Exec(command_prefix=["a2ensite"], return_code=0),
            testing.Exec(command_prefix=["sudo"], return_code=0),
            testing.Exec(
                command_prefix=["/root/cell_create_wrapper.sh"],
                return_code=0,
            ),
        ],
    )


def _service_container(
    name: str, can_connect: bool = True
) -> testing.Container:
    """Non-WSGI service container (scheduler, conductor, spiceproxy)."""
    return testing.Container(name=name, can_connect=can_connect)


def _all_containers(can_connect: bool = True) -> list[testing.Container]:
    return [
        _nova_api_container(can_connect=can_connect),
        _service_container("nova-scheduler", can_connect=can_connect),
        _service_container("nova-conductor", can_connect=can_connect),
        _service_container("nova-spiceproxy", can_connect=can_connect),
    ]


# CheckInfo for the nova-conductor alive check.
# startup=UNSET mirrors the plan (no 'startup' key in the layer dict).
_CONDUCTOR_CHECK_INFO = testing.CheckInfo(
    "nova-conductor-alive",
    level=ops_pebble.CheckLevel.ALIVE,
    threshold=3,
    startup=ops_pebble.CheckStartup.UNSET,
)

# Pebble layer that includes the alive check, added to the container so that
# the scenario consistency checker can validate check events.
_CONDUCTOR_CHECK_LAYER = ops_pebble.Layer(
    {
        "checks": {
            "nova-conductor-alive": {
                "override": "replace",
                "level": "alive",
                "exec": {"command": "pgrep -f nova-conductor"},
                "period": "10s",
                "threshold": 3,
            }
        }
    }
)


def _conductor_container_with_check(
    can_connect: bool = True,
) -> testing.Container:
    """Nova conductor container pre-populated with the alive check layer."""
    return testing.Container(
        name="nova-conductor",
        can_connect=can_connect,
        layers={"nova-conductor-check": _CONDUCTOR_CHECK_LAYER},
        check_infos={_CONDUCTOR_CHECK_INFO},
    )


def _all_containers_with_conductor_check(
    can_connect: bool = True,
) -> list[testing.Container]:
    """All containers; nova-conductor includes the alive check."""
    return [
        _nova_api_container(can_connect=can_connect),
        _service_container("nova-scheduler", can_connect=can_connect),
        _conductor_container_with_check(can_connect=can_connect),
        _service_container("nova-spiceproxy", can_connect=can_connect),
    ]


def _placement_relation() -> testing.Relation:
    """Placement service-readiness relation (complete)."""
    return testing.Relation(
        endpoint="placement",
        remote_app_name="placement",
        remote_app_data={"ready": "true"},
        remote_units_data={0: {}},
    )


def _nova_service_relation() -> testing.Relation:
    """Nova service relation to a hypervisor requirer."""
    return testing.Relation(
        endpoint="nova-service",
        remote_app_name="hypervisor",
        remote_units_data={0: {}},
    )


def _all_secrets() -> list[testing.Secret]:
    return [
        db_credentials_secret(secret_id=DB_SECRET_ID),
        db_credentials_secret(secret_id=API_DB_SECRET_ID),
        db_credentials_secret(secret_id=CELL_DB_SECRET_ID),
        identity_service_secret(secret_id=ID_SECRET_ID),
    ]


def _metadata_secret() -> testing.Secret:
    return testing.Secret(
        {"metadata-proxy-shared-secret": "fake-uuid"},
        id=METADATA_SECRET_ID,
        label="shared-metadata-secret",
        owner="app",
    )


def _all_relations() -> list:
    return [
        db_relation_complete(endpoint="database", secret_id=DB_SECRET_ID),
        db_relation_complete(
            endpoint="api-database", secret_id=API_DB_SECRET_ID
        ),
        db_relation_complete(
            endpoint="cell-database", secret_id=CELL_DB_SECRET_ID
        ),
        amqp_relation_complete(),
        identity_service_relation_complete(secret_id=ID_SECRET_ID),
        ingress_relation_complete(endpoint="ingress-internal"),
        ingress_relation_complete(
            endpoint="ingress-metadata",
            url="http://internal-url/test-model-nova-k8s-metadata",
        ),
        traefik_route_relation_complete(endpoint="traefik-route-internal"),
        traefik_route_relation_complete(endpoint="traefik-route-public"),
        _placement_relation(),
        peer_relation(),
    ]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture()
def ctx():
    """Ctx."""
    return testing.Context(
        charm.NovaOperatorCharm,
        charm_root=CHARM_ROOT,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestBlockedWhenNoRelations:
    """Config-changed with missing mandatory relations → blocked."""

    def test_blocked_when_no_relations(self, ctx):
        """Test blocked when no relations."""
        state_in = testing.State(
            leader=True,
            containers=_all_containers(can_connect=False),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert isinstance(state_out.unit_status, testing.BlockedStatus)
        assert "integration missing" in state_out.unit_status.message


class TestPebbleReady:
    """Pebble-ready fires for each of the 4 containers."""

    @pytest.mark.parametrize("container_name", CONTAINERS)
    def test_pebble_ready_handler(self, ctx, container_name):
        """Each container's pebble-ready event fires without error."""
        containers = _all_containers()
        target = [c for c in containers if c.name == container_name][0]
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=containers,
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.pebble_ready(target), state_in)

        # Should reach active once all relations are present
        assert state_out.unit_status == testing.ActiveStatus("")


class TestAllRelations:
    """Config-changed with all required relations complete → active."""

    def test_all_relations(self, ctx):
        """Test all relations."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations() + [_nova_service_relation()],
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")

        # Verify nova-api container got configured with pebble layer
        out_container = state_out.get_container("nova-api")
        assert "nova-api" in out_container.layers
        layer = out_container.layers["nova-api"]
        assert "wsgi-nova-api" in layer.to_dict().get("services", {})

    def test_config_files_written(self, ctx):
        """Config files are rendered into the nova-api container."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations() + [_nova_service_relation()],
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("nova-api")
        fs = out_container.get_filesystem(ctx)
        nova_conf = fs / "etc" / "nova" / "nova.conf"
        assert nova_conf.exists(), "nova.conf not written to container"

    def test_nova_conf_contains_admin_cinder_client(self, ctx):
        """nova.conf renders an explicit admin Cinder client section."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert_config_file_contains(
            state_out,
            ctx,
            "nova-api",
            "/etc/nova/nova.conf",
            [
                "[cinder]",
                "catalog_info = volumev3:cinderv3:adminURL",
                "os_region_name = RegionOne",
            ],
        )

    def test_wsgi_nova_conf_contains_heartbeat_in_pthread(self, ctx):
        """nova-api should render heartbeat_in_pthread."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert_config_file_contains(
            state_out,
            ctx,
            "nova-api",
            "/etc/nova/nova.conf",
            ["heartbeat_in_pthread = True"],
        )

    def test_non_wsgi_nova_confs_omit_heartbeat_in_pthread(self, ctx):
        """Non-WSGI Nova services should not render heartbeat_in_pthread."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        for container_name in [
            "nova-scheduler",
            "nova-conductor",
            "nova-spiceproxy",
        ]:
            assert_config_file_not_contains(
                state_out,
                ctx,
                container_name,
                "/etc/nova/nova.conf",
                ["heartbeat_in_pthread"],
            )


class TestBlockedWhenEachRelationMissing:
    """Parametrized: removing each mandatory relation → blocked/waiting."""

    @pytest.mark.parametrize("missing_rel", sorted(MANDATORY_RELATIONS))
    def test_blocked_when_relation_missing(self, ctx, missing_rel):
        """Test blocked when relation missing."""
        remaining = [r for r in _all_relations() if r.endpoint != missing_rel]
        state_in = testing.State(
            leader=True,
            relations=remaining,
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status.name in ("blocked", "waiting"), (
            f"Expected blocked/waiting when '{missing_rel}' missing, "
            f"got {state_out.unit_status}"
        )


class TestWaitingNonLeader:
    """Non-leader with all relations should wait for leader readiness."""

    def test_waiting_non_leader_no_metadata_secret(self, ctx):
        """Non-leader without metadata secret returns early (maintenance)."""
        state_in = testing.State(
            leader=False,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        # Non-leader returns before configure_charm runs fully because
        # the shared metadata secret is not yet in peer app data.
        assert state_out.unit_status.name in ("maintenance", "waiting")

    def test_waiting_non_leader_with_metadata_secret(self, ctx):
        """Non-leader with metadata secret but no leader_ready → waiting."""
        # Build peer relation with metadata secret set (as leader would)
        peers = testing.PeerRelation(
            endpoint="peers",
            local_app_data={"shared-metadata-secret": METADATA_SECRET_ID},
        )
        relations = [r for r in _all_relations() if r.endpoint != "peers"] + [
            peers
        ]

        state_in = testing.State(
            leader=False,
            relations=relations,
            containers=_all_containers(),
            secrets=_all_secrets() + [_metadata_secret()],
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert isinstance(state_out.unit_status, testing.WaitingStatus)
        assert "Leader not ready" in state_out.unit_status.message


class TestNovaMetadataEndpoint:
    """Nova metadata endpoint publication."""

    def test_opens_metadata_port(self, ctx):
        """The K8s service exposes the metadata API port."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert testing.TCPPort(8775) in state_out.opened_ports

    def test_nova_conf_contains_metadata_proxy_secret(self, ctx):
        """nova.conf renders the metadata proxy shared secret."""
        peers = testing.PeerRelation(
            endpoint="peers",
            local_app_data={"shared-metadata-secret": METADATA_SECRET_ID},
        )
        relations = [r for r in _all_relations() if r.endpoint != "peers"] + [
            peers
        ]
        state_in = testing.State(
            leader=True,
            relations=relations,
            containers=_all_containers(),
            secrets=_all_secrets() + [_metadata_secret()],
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        assert_config_file_contains(
            state_out,
            ctx,
            "nova-api",
            "/etc/nova/nova.conf",
            [
                "service_metadata_proxy = True",
                "metadata_proxy_shared_secret = fake-uuid",
            ],
        )

    def test_metadata_ingress_uses_distinct_app_name(self, ctx):
        """ingress-metadata publishes a metadata-specific app name."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        relation = next(
            rel
            for rel in state_out.relations
            if rel.endpoint == "ingress-metadata"
        )

        assert json.loads(relation.local_app_data["name"]) == (
            "nova-k8s-metadata"
        )
        assert json.loads(relation.local_app_data["host"])
        assert json.loads(relation.local_app_data["port"]) == 8775
        assert json.loads(relation.local_app_data["strip-prefix"]) is True

    def test_nova_service_relation_includes_metadata_endpoint(self, ctx):
        """nova-service relation publishes URL and secret for metadata."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations() + [_nova_service_relation()],
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        relation = next(
            rel
            for rel in state_out.relations
            if rel.endpoint == "nova-service"
        )

        assert (
            relation.local_app_data["metadata-url"]
            == "http://internal-url/test-model-nova-k8s-metadata"
        )
        secret_id = relation.local_app_data["metadata-proxy-shared-secret-id"]
        assert secret_id
        secret = state_out.get_secret(id=secret_id)
        assert secret.latest_content["metadata-proxy-shared-secret"]


class TestNovaConductorCheckRecovered:
    """nova_conductor_pebble_check_recovered retriggers configure_charm.

    When nova-conductor crashes at startup (e.g. placement endpoint not yet
    serving) pebble will restart it with exponential backoff.  Once the
    service is stable the alive check recovers and fires this event, allowing
    nova to complete its bootstrap without waiting for update-status.
    """

    @pytest.fixture(autouse=True)
    def _fix_scenario_check_normalisation(self, monkeypatch):
        """Work around ops-scenario 8.6.0 bug with pebble_check_recovered.

        ``check_containers_consistency`` builds ``all_checks`` from raw
        container names (``"nova-conductor"``) but compares them against
        the normalised event name prefix (``"nova_conductor"``).  The two
        never match, so every pebble_check_recovered on a hyphenated
        container name fails with a spurious InconsistentScenarioError.
        Filter that specific false-positive so tests remain strict for all
        other consistency errors.
        """
        import scenario._consistency_checker as _cc

        orig = _cc.check_containers_consistency

        def _fixed(**kwargs):
            result = orig(**kwargs)
            cleaned = [
                e
                for e in result.errors
                if "but that check is not in the" not in e
            ]
            return type(result)(cleaned, result.warnings)

        monkeypatch.setattr(_cc, "check_containers_consistency", _fixed)

    def test_conductor_check_recovered_reaches_active(self, ctx):
        """Recovered check with all relations ready → ActiveStatus."""
        # Use the same container object in both the event and state so the
        # scenario consistency checker can resolve them.
        nova_conductor = _conductor_container_with_check()
        containers = [
            _nova_api_container(),
            _service_container("nova-scheduler"),
            nova_conductor,
            _service_container("nova-spiceproxy"),
        ]
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=containers,
            secrets=_all_secrets(),
        )
        state_out = ctx.run(
            ctx.on.pebble_check_recovered(
                nova_conductor, _CONDUCTOR_CHECK_INFO
            ),
            state_in,
        )
        assert state_out.unit_status == testing.ActiveStatus("")

    def test_conductor_check_recovered_without_relations_waits(self, ctx):
        """Recovered check with incomplete relations stays waiting/blocked."""
        nova_conductor = _conductor_container_with_check()
        containers = [
            _nova_api_container(),
            _service_container("nova-scheduler"),
            nova_conductor,
            _service_container("nova-spiceproxy"),
        ]
        state_in = testing.State(
            leader=True,
            containers=containers,
        )
        state_out = ctx.run(
            ctx.on.pebble_check_recovered(
                nova_conductor, _CONDUCTOR_CHECK_INFO
            ),
            state_in,
        )
        assert state_out.unit_status.name in ("blocked", "waiting")

    def test_conductor_check_has_alive_level_in_layer(self, ctx):
        """The nova-conductor alive check is present after config-changed."""
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=_all_containers(),
            secrets=_all_secrets(),
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)
        conductor = state_out.get_container("nova-conductor")
        plan = conductor.plan
        assert "nova-conductor-alive" in plan.checks
        assert (
            plan.checks["nova-conductor-alive"].level
            == ops_pebble.CheckLevel.ALIVE
        )


class TestRpcCacheRefresh:
    """rpc-cache-refresh action SIGHUPs nova-conductor in its container."""

    def _conductor_container(self, pkill_return_code: int = 0):
        """Nova-conductor container with a mock for `pkill -HUP nova-conductor`."""
        return testing.Container(
            name="nova-conductor",
            can_connect=True,
            execs=[
                testing.Exec(
                    command_prefix=["pkill", "-HUP", "-f", "nova-conductor"],
                    return_code=pkill_return_code,
                ),
            ],
        )

    def _state(self, pkill_return_code: int = 0):
        return testing.State(
            leader=True,
            relations=_all_relations(),
            containers=[
                _nova_api_container(),
                _service_container("nova-scheduler"),
                self._conductor_container(pkill_return_code),
                _service_container("nova-spiceproxy"),
            ],
            secrets=_all_secrets(),
        )

    def test_rpc_cache_refresh_sighups_conductor(self, ctx):
        """Successful action runs pkill -HUP on nova-conductor."""
        ctx.run(ctx.on.action("rpc-cache-refresh"), self._state())
        assert ctx.action_results == {
            "result": "nova-conductor RPC cache refreshed"
        }

    def test_rpc_cache_refresh_container_not_ready(self, ctx):
        """Action fails when the nova-conductor container cannot connect."""
        containers = [
            _nova_api_container(),
            _service_container("nova-scheduler"),
            testing.Container(name="nova-conductor", can_connect=False),
            _service_container("nova-spiceproxy"),
        ]
        state_in = testing.State(
            leader=True,
            relations=_all_relations(),
            containers=containers,
            secrets=_all_secrets(),
        )
        with pytest.raises(testing.ActionFailed):
            ctx.run(ctx.on.action("rpc-cache-refresh"), state_in)


NOVA_CONF = "/etc/nova/nova.conf"
VALKEY_CA_FILE = "/etc/nova/distributed-cache-ca.pem"
VALKEY_CA = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBvalkeytestca\n"
    "-----END CERTIFICATE-----"
)


def _cache_section(state_out, ctx, container: str) -> dict:
    """Return the [cache] section of nova.conf rendered in a container."""
    path = assert_config_file_exists(state_out, ctx, container, NOVA_CONF)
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


def _complete_state(*extra_relations, extra_secrets=()) -> testing.State:
    return testing.State(
        leader=True,
        relations=_all_relations() + list(extra_relations),
        containers=_all_containers(),
        secrets=_all_secrets() + list(extra_secrets),
    )


class TestDistributedCache:
    """Optional distributed-cache (Valkey) relation renders oslo.cache."""

    def test_no_relation_no_cache_backend(self, ctx):
        """Without the relation no cache backend is configured."""
        state_out = ctx.run(ctx.on.config_changed(), _complete_state())

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in CONTAINERS:
            cache = _cache_section(state_out, ctx, container)
            assert "backend" not in cache
            assert "enabled" not in cache
            assert _ca_file(state_out, ctx, container) == ""

    def test_relation_tls_off_direct_backend(self, ctx):
        """Client TLS off → direct connection to the primary Service."""
        state_in = _complete_state(
            valkey_relation_complete(),
            extra_secrets=[valkey_credentials_secret()],
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in CONTAINERS:
            cache = _cache_section(state_out, ctx, container)
            assert cache["enabled"] == "true"
            assert cache["backend"] == "dogpile.cache.redis"
            assert (
                cache["redis_server"]
                == "valkey-primary.m.svc.cluster.local:6379"
            )
            assert cache["username"] == "relation-5-abc"
            assert cache["password"] == "s3cret"
            assert "redis_sentinels" not in cache
            assert "tls_enabled" not in cache
            assert _ca_file(state_out, ctx, container) == ""

    def test_relation_tls_on_sentinel_backend(self, ctx):
        """Client TLS on → Sentinel discovery and the CA in every container."""
        state_in = _complete_state(
            valkey_relation_complete(tls=True, tls_ca=VALKEY_CA),
            extra_secrets=[valkey_credentials_secret()],
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        for container in CONTAINERS:
            cache = _cache_section(state_out, ctx, container)
            assert cache["backend"] == "dogpile.cache.redis_sentinel"
            assert cache["redis_sentinels"] == ",".join(
                f"valkey-{i}.valkey-endpoints.m.svc.cluster.local:26380"
                for i in range(3)
            )
            assert cache["redis_sentinel_service_name"] == "primary"
            assert cache["tls_enabled"] == "true"
            assert cache["tls_cafile"] == VALKEY_CA_FILE
            assert "redis_server" not in cache
            assert _ca_file(state_out, ctx, container) == VALKEY_CA

    def test_requests_acl_key_pattern(self, ctx):
        """Leader requests the app-scoped ACL key pattern and secrets."""
        relation = testing.Relation(
            endpoint="distributed-cache", remote_app_name="valkey"
        )
        state_in = _complete_state(relation)
        state_out = ctx.run(ctx.on.relation_created(relation), state_in)

        data = state_out.get_relation(relation.id).local_app_data
        # The app name defaults to the charm name in the test context.
        assert data["database"] == "nova-k8s:*"
        assert "requested-secrets" in data

    def test_relation_without_credentials_waits(self, ctx):
        """Endpoints without credentials → waiting, no backend rendered."""
        relation = valkey_relation_complete()
        data = dict(relation.remote_app_data)
        del data["secret-user"]
        relation = dataclasses.replace(relation, remote_app_data=data)
        state_out = ctx.run(ctx.on.config_changed(), _complete_state(relation))

        assert state_out.unit_status == testing.WaitingStatus(
            "(distributed-cache) integration incomplete"
        )
