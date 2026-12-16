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

"""Shared fixtures for openstack-hypervisor unit tests (ops.testing)."""

import os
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
from ops_sunbeam.test_utils_scenario import (
    amqp_relation_complete,
    identity_credentials_relation_complete,
    identity_credentials_secret,
)

CHARM_ROOT = Path(__file__).parents[2]
_REAL_PATH_EXISTS = os.path.exists
_ABSENT_HOST_PATHS = {
    "/usr/bin/ovs-dpctl",
    charm.DPDK_CONFIG_OVERRIDE_PATH,
}

# ---- relation / secret builders for hypervisor-specific endpoints ----


def nova_service_relation() -> testing.Relation:
    """nova-service relation with spice-proxy-url."""
    return testing.Relation(
        endpoint="nova-service",
        remote_app_name="nova",
        remote_app_data={
            "spice-proxy-url": "http://INGRESS_IP/nova-spiceproxy/spice_auto.html",
        },
        remote_units_data={0: {"ingress-address": "10.0.0.50"}},
    )


# ---- Mandatory relations (non-optional requires from charmcraft.yaml) ----
# amqp, identity-credentials, nova-service


def _all_mandatory_relations() -> list:
    return [
        amqp_relation_complete(),
        identity_credentials_relation_complete(),
        nova_service_relation(),
    ]


def _all_secrets() -> list:
    return [identity_credentials_secret()]


# ---- Fixtures ----


@pytest.fixture()
def _mock_heavy_externals(monkeypatch):
    """Patch external modules that cannot run in a unit-test environment.

    This replaces the heavy mock.patch list from the harness tests:
    socket, snap, get_local_ip_by_default_route, subprocess,
    ConsulNotifyRequirer, epa_client.
    """
    # snap module
    mock_snap = MagicMock()
    mock_snap.SnapError = Exception
    mock_snap.SnapNotFoundError = Exception
    mock_snap.SnapState.Latest = "latest"
    hypervisor_snap = MagicMock()
    hypervisor_snap.present = False
    hypervisor_snap.get.return_value = {}
    epa_orchestrator_snap = MagicMock()
    epa_orchestrator_snap.present = False
    microovn_snap = MagicMock()
    microovn_snap.present = False
    mock_snap.SnapCache.return_value = {
        "openstack-hypervisor": hypervisor_snap,
        "epa-orchestrator": epa_orchestrator_snap,
        "microovn": microovn_snap,
    }
    mock_snap.SnapClient.return_value.get_installed_snaps.return_value = []
    monkeypatch.setattr(charm, "snap", mock_snap)

    # socket module
    mock_socket = MagicMock()
    mock_socket.getfqdn.return_value = "test.local"
    mock_socket.gethostname.return_value = "test"
    monkeypatch.setattr(charm, "socket", mock_socket)

    # subprocess
    monkeypatch.setattr(
        charm.utils, "get_systemd_unit_status", lambda name: None
    )
    mock_subprocess = MagicMock()
    monkeypatch.setattr(charm, "subprocess", mock_subprocess)

    # get_local_ip_by_default_route
    monkeypatch.setattr(
        charm, "get_local_ip_by_default_route", lambda: "10.0.0.10"
    )

    # epa_client
    mock_epa = MagicMock()
    mock_epa.EPAClient.return_value.is_available.return_value = False
    monkeypatch.setattr(charm, "epa_client", mock_epa)

    # os.system / os.path.exists used for OVS cleanup
    monkeypatch.setattr(charm.os, "system", lambda *a, **kw: 0)

    def path_exists(path):
        if os.fspath(path) in _ABSENT_HOST_PATHS:
            return False
        return _REAL_PATH_EXISTS(path)

    monkeypatch.setattr(charm.os.path, "exists", path_exists)


class _TestableHypervisorCharm(charm.HypervisorOperatorCharm):
    """Charm subclass that skips consul_notify observer registration.

    The ConsulNotifyRequirer mock does not provide real BoundEvents,
    so we intercept framework.observe to skip those handlers.
    """

    def __init__(self, framework):
        self.seen_events = []
        original_observe = framework.observe

        def patched_observe(event, handler):
            if (
                hasattr(handler, "__name__")
                and "consul_notify" in handler.__name__
            ):
                return
            return original_observe(event, handler)

        framework.observe = patched_observe
        super().__init__(framework)
        framework.observe = original_observe


@pytest.fixture()
def harness(_mock_heavy_externals, monkeypatch):
    """Provide an ops.testing.Harness with all heavy externals mocked.

    Uses the shared ``_mock_heavy_externals`` fixture from conftest,
    then adds ConsulNotifyRequirer mocking and uses test_utils.get_harness
    for the proper model backend (network_get, etc.).
    """
    import ops_sunbeam.test_utils as test_utils

    consul_mock = MagicMock()
    monkeypatch.setattr(charm, "ConsulNotifyRequirer", consul_mock)
    cos_agent_mock = MagicMock()
    monkeypatch.setattr(charm, "COSAgentProvider", cos_agent_mock)

    h = test_utils.get_harness(_TestableHypervisorCharm)
    yield h
    h.cleanup()


@pytest.fixture()
def ctx(_mock_heavy_externals):
    """Create a testing.Context for HypervisorOperatorCharm."""
    return testing.Context(
        charm.HypervisorOperatorCharm,
        charm_root=CHARM_ROOT,
    )


@pytest.fixture()
def complete_relations():
    """All mandatory relations needed to reach active status."""
    return _all_mandatory_relations()


@pytest.fixture()
def complete_secrets():
    """All secrets needed by complete relations."""
    return _all_secrets()


@pytest.fixture()
def complete_state(complete_relations, complete_secrets):
    """Full state with leader and all mandatory relations + secrets."""
    return testing.State(
        leader=True,
        relations=complete_relations,
        secrets=complete_secrets,
    )
