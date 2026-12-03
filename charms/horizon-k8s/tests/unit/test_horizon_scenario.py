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
import dataclasses
from pathlib import (
    Path,
)

import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_contains,
    assert_config_file_exists,
    assert_container_disconnect_causes_waiting_or_blocked,
    assert_relation_broken_causes_blocked_or_waiting,
    assert_unit_status,
    cleanup_database_requires_events,
    k8s_api_container,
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


LOCAL_SETTINGS = "/etc/openstack-dashboard/local_settings.py"
VALKEY_CA_FILE = "/etc/openstack-dashboard/distributed-cache-ca.pem"
VALKEY_CA = (
    "-----BEGIN CERTIFICATE-----\n"
    "MIIBvalkeytestca\n"
    "-----END CERTIFICATE-----"
)
DUMMY_CACHE = {"BACKEND": "django.core.cache.backends.dummy.DummyCache"}


def _settings(state_out, ctx) -> dict:
    """Return the literal assignments of the rendered local_settings.py."""
    path = assert_config_file_exists(state_out, ctx, "horizon", LOCAL_SETTINGS)
    settings = {}
    for node in ast.parse(path.read_text()).body:
        if not isinstance(node, ast.Assign):
            continue
        try:
            settings[node.targets[0].id] = ast.literal_eval(node.value)
        except (AttributeError, ValueError):
            continue
    return settings


def _cache(state_out, ctx) -> dict:
    """Return the default cache of the rendered local_settings.py."""
    return _settings(state_out, ctx)["CACHES"]["default"]


def _ca_file(state_out, ctx) -> str:
    """Return the content of the rendered Valkey CA file."""
    path = assert_config_file_exists(state_out, ctx, "horizon", VALKEY_CA_FILE)
    return path.read_text().strip()


def _with_valkey(state, relation, secret=None):
    """Return a copy of state with the Valkey relation and secret added."""
    secret = secret or valkey_credentials_secret()
    return dataclasses.replace(
        state,
        relations=[*state.relations, relation],
        secrets=[*state.secrets, secret],
    )


class TestDistributedCache:
    """Optional distributed-cache (Valkey) relation renders CACHES."""

    def test_no_relation_dummy_cache(self, ctx, complete_state):
        """Without the relation caching stays disabled."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _cache(state_out, ctx) == DUMMY_CACHE
        assert _ca_file(state_out, ctx) == ""

    def test_relation_tls_off(self, ctx, complete_state):
        """Client TLS off → plain connection, sessions stay in cached_db."""
        state_in = _with_valkey(complete_state, valkey_relation_complete())
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _cache(state_out, ctx) == {
            "BACKEND": "django.core.cache.backends.redis.RedisCache",
            "LOCATION": "redis://valkey-primary.m.svc.cluster.local:6379",
            "KEY_PREFIX": "horizon-k8s",
            "OPTIONS": {
                "username": "relation-5-abc",
                "password": "s3cret",
                "socket_connect_timeout": 1,
                "socket_timeout": 1,
            },
        }
        assert (
            _settings(state_out, ctx)["SESSION_ENGINE"]
            == "django.contrib.sessions.backends.cached_db"
        )
        assert _ca_file(state_out, ctx) == ""

    def test_relation_tls_on(self, ctx, complete_state):
        """Client TLS on → TLS to the primary Service, not Sentinel."""
        relation = valkey_relation_complete(tls=True, tls_ca=VALKEY_CA)
        state_in = _with_valkey(complete_state, relation)
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        cache = _cache(state_out, ctx)
        assert (
            cache["LOCATION"]
            == "rediss://valkey-primary.m.svc.cluster.local:6380"
        )
        assert cache["OPTIONS"]["ssl_ca_certs"] == VALKEY_CA_FILE
        assert _ca_file(state_out, ctx) == VALKEY_CA

    def test_password_is_escaped(self, ctx, complete_state):
        """Quotes and backslashes in the password survive rendering."""
        password = "a'b\"c\\d<&"
        secret = dataclasses.replace(
            valkey_credentials_secret(),
            tracked_content={
                "username": "relation-5-abc",
                "password": password,
            },
            latest_content={
                "username": "relation-5-abc",
                "password": password,
            },
        )
        state_in = _with_valkey(
            complete_state, valkey_relation_complete(), secret
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert _cache(state_out, ctx)["OPTIONS"]["password"] == password

    def test_requests_acl_key_pattern(self, ctx, complete_state):
        """Leader requests only the keys under Horizon's prefix."""
        relation = testing.Relation(
            endpoint="distributed-cache", remote_app_name="valkey"
        )
        state_in = dataclasses.replace(
            complete_state, relations=[*complete_state.relations, relation]
        )
        state_out = ctx.run(ctx.on.relation_created(relation), state_in)

        data = state_out.get_relation(relation.id).local_app_data
        # The app name defaults to the charm name in the test context.
        assert data["database"] == "horizon-k8s:*"
        assert "requested-secrets" in data

    def test_relation_without_credentials_waits(self, ctx, complete_state):
        """Endpoints without credentials → waiting, cache stays disabled."""
        relation = valkey_relation_complete()
        data = dict(relation.remote_app_data)
        del data["secret-user"]
        relation = dataclasses.replace(relation, remote_app_data=data)
        state_in = dataclasses.replace(
            complete_state, relations=[*complete_state.relations, relation]
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status == testing.WaitingStatus(
            "(distributed-cache) integration incomplete"
        )
        assert _cache(state_out, ctx) == DUMMY_CACHE

    def test_relation_changed_rerenders(self, ctx, complete_state):
        """Relation data changing from TLS off to on re-renders settings."""
        state_in = _with_valkey(complete_state, valkey_relation_complete())
        state_mid = ctx.run(ctx.on.config_changed(), state_in)
        # The database library defines its events per run; reset them
        # before running the charm a second time in the same test.
        cleanup_database_requires_events()

        old = state_mid.get_relations("distributed-cache")[0]
        relation = dataclasses.replace(
            old,
            remote_app_data=valkey_relation_complete(
                tls=True, tls_ca=VALKEY_CA
            ).remote_app_data,
        )
        state_tls = dataclasses.replace(
            state_mid,
            relations=[r for r in state_mid.relations if r.id != old.id]
            + [relation],
        )
        state_out = ctx.run(ctx.on.relation_changed(relation), state_tls)

        assert _cache(state_out, ctx)["LOCATION"].startswith("rediss://")
        assert _ca_file(state_out, ctx) == VALKEY_CA

    def test_relation_broken_removes_cache(self, ctx, complete_state):
        """Removing the relation disables caching, unit stays active."""
        relation = valkey_relation_complete()
        state_in = _with_valkey(complete_state, relation)
        state_out = ctx.run(ctx.on.relation_broken(relation), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")
        assert _cache(state_out, ctx) == DUMMY_CACHE

    def test_distributed_cache_is_optional(self):
        """The relation must never be treated as mandatory."""
        assert "distributed-cache" not in MANDATORY_RELATIONS
