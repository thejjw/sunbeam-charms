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

"""Scenario (ops.testing state-transition) tests for designate-bind-k8s."""

from dataclasses import (
    replace,
)
from unittest.mock import (
    patch,
)

import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_properties import (
    ProviderConsistency,
)
from ops_sunbeam.test_utils_scenario import (
    assert_config_file_contains,
    assert_config_file_exists,
    k8s_container,
    peer_relation,
)


class TestAllRelations:
    """With peer relation and container the charm reaches active."""

    def test_active_with_peers(self, ctx, complete_state):
        """Config-changed with peers and container → ActiveStatus."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert state_out.unit_status == testing.ActiveStatus("")

    def test_config_file_named_conf(self, ctx, complete_state):
        """Peer relation present → named.conf is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_contains(
            state_out,
            ctx,
            "designate-bind",
            "/etc/bind/named.conf",
            ['include "/etc/bind/named.conf.root-hints";'],
        )

        config_path = assert_config_file_exists(
            state_out, ctx, "designate-bind", "/etc/bind/named.conf"
        )
        assert "named.conf.default-zones" not in config_path.read_text()

    def test_config_file_named_conf_options(self, ctx, complete_state):
        """Peer relation present → named.conf.options is rendered."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert_config_file_exists(
            state_out, ctx, "designate-bind", "/etc/bind/named.conf.options"
        )

    def test_opens_dns_and_rndc_ports(self, ctx, complete_state):
        """Charm declares DNS (UDP+TCP 53) and RNDC (TCP 953) ports."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)
        assert state_out.opened_ports == {
            testing.UDPPort(53),
            testing.TCPPort(53),
            testing.TCPPort(953),
        }


class TestPebbleReady:
    """Pebble-ready event with peers → container configured."""

    def test_pebble_ready_configures_container(self, ctx, complete_state):
        """Pebble-ready adds a layer and starts the bind service."""
        container = complete_state.get_container("designate-bind")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        assert state_out.unit_status == testing.ActiveStatus("")

        out_container = state_out.get_container("designate-bind")
        assert "dns-server" in out_container.layers
        layer = out_container.layers["dns-server"]
        service = layer.to_dict()["services"]["dns-server"]
        assert service["command"] == "/usr/sbin/named -g -u bind"
        assert "user" not in service
        assert "group" not in service

        plan = out_container.plan.to_dict()
        assert list(plan["services"]) == ["dns-server"]

        assert out_container.service_statuses.get("dns-server") == (
            testing.pebble.ServiceStatus.ACTIVE
        )

    def test_pebble_ready_prepares_restart_safe_state(
        self, ctx, complete_state
    ):
        """First start prepares dynamic state once and preserves it later."""
        container = complete_state.get_container("designate-bind")
        state_out = ctx.run(ctx.on.pebble_ready(container), complete_state)

        out_container = state_out.get_container("designate-bind")
        filesystem = out_container.get_filesystem(ctx)
        assert (filesystem / "run/named").is_dir()
        assert (filesystem / "var/cache/bind").is_dir()
        assert (filesystem / "run/designate-bind-charm-prepared").is_file()

        dynamic_zones = filesystem / "var/cache/bind/_default.nzd"
        assert dynamic_zones.read_text() == "root-owned"
        assert dynamic_zones.stat().st_mode & 0o777 == 0o660
        dynamic_zones.write_text("preserved")
        state_out = ctx.run(ctx.on.config_changed(), state_out)
        assert dynamic_zones.read_text() == "preserved"

    def test_pebble_ready_active_without_explicit_peers(self, ctx):
        """Pebble-ready without explicit peer relation still goes active."""
        container = k8s_container("designate-bind")
        state_in = testing.State(leader=True, containers=[container])
        state_out = ctx.run(ctx.on.pebble_ready(container), state_in)

        assert state_out.unit_status == testing.ActiveStatus("")


class TestBlockedWithoutContainer:
    """Config-changed without connectable container → blocked/waiting."""

    def test_blocked_when_no_container(self, ctx):
        """No connectable container → blocked/waiting status."""
        container = k8s_container("designate-bind", can_connect=False)
        state_in = testing.State(
            leader=True,
            relations=[peer_relation()],
            containers=[container],
        )
        state_out = ctx.run(ctx.on.config_changed(), state_in)

        assert state_out.unit_status.name in (
            "blocked",
            "waiting",
        ), f"Expected blocked/waiting, got {state_out.unit_status}"


FAKE_FQDN = "bind-0.bind-endpoints.openstack.svc.cluster.local"


class TestPerUnitHostPublication:
    """Headless hostname publication on dns-backend relation."""

    def test_leader_publishes_unit_host(
        self, ctx, complete_state_with_dns_backend
    ):
        """Leader unit publishes headless hostname."""
        with patch("socket.getfqdn", return_value=FAKE_FQDN):
            state_out = ctx.run(
                ctx.on.config_changed(),
                complete_state_with_dns_backend,
            )

        relation = next(
            r for r in state_out.relations if r.endpoint == "dns-backend"
        )

        assert relation.local_unit_data["host"] == FAKE_FQDN

    def test_non_leader_publishes_unit_host(
        self, ctx, non_leader_state_with_dns_backend
    ):
        """Non-leader unit publishes headless hostname."""
        relation = next(
            r
            for r in non_leader_state_with_dns_backend.relations
            if r.endpoint == "dns-backend"
        )

        with patch("socket.getfqdn", return_value=FAKE_FQDN):
            state_out = ctx.run(
                ctx.on.relation_changed(relation),
                non_leader_state_with_dns_backend,
            )

        out_relation = next(
            r for r in state_out.relations if r.endpoint == "dns-backend"
        )

        assert out_relation.local_unit_data["host"] == FAKE_FQDN


class TestScenarioProperties(ProviderConsistency):
    """Check designate-bind-k8s across repeated Scenario events."""

    endpoint = "dns-backend"

    @pytest.fixture()
    def provider_state(self, complete_state_with_dns_backend):
        """Give the DNS service and its unit distinct addresses."""
        network = testing.Network(
            self.endpoint, ingress_addresses=["192.0.2.23"]
        )
        with patch("socket.getfqdn", return_value=FAKE_FQDN):
            yield replace(complete_state_with_dns_backend, networks=[network])

    def publication(self, state):
        """Designate receives both the service address and the unit hostname."""
        (relation,) = state.get_relations(self.endpoint)
        assert relation.local_app_data["host"] == "192.0.2.23"
        assert relation.local_unit_data["host"] == FAKE_FQDN
        return (
            relation.local_app_data["host"],
            relation.local_unit_data["host"],
        )

    def test_dns_binding_changes(self, ctx, complete_state_with_dns_backend):
        """Keep the per-unit address distinct from changes to the service IP."""
        with patch("socket.getfqdn", return_value=FAKE_FQDN):
            state = complete_state_with_dns_backend
            for octet in (42, 43):
                ip = f"192.0.2.{octet}"
                network = testing.Network(
                    self.endpoint, ingress_addresses=[ip]
                )
                state = replace(state, networks=[network])
                state = ctx.run(ctx.on.config_changed(), state)
                (relation,) = state.get_relations(self.endpoint)
                assert relation.local_app_data["host"] == ip
                assert relation.local_unit_data["host"] == FAKE_FQDN
