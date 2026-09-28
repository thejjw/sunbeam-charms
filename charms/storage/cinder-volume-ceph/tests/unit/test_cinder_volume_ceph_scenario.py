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

"""ops.testing (state-transition) tests for cinder-volume-ceph.

This charm is a subordinate charm.  The mandatory relations are:
ceph (requires) and cinder-volume (requires, container scope).
"""

import dataclasses
import json
import subprocess
import types
import uuid
from unittest.mock import (
    Mock,
)

import charm
import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    peer_relation,
)

from .conftest import (
    ceph_relation_complete,
    ceph_relation_no_broker,
    cinder_volume_relation,
)


class TestAllRelations:
    """Config-changed with all mandatory relations present."""

    def test_all_relations(self, ctx, complete_state):
        """With all mandatory relations, charm should proceed past relation checks."""
        state_out = ctx.run(ctx.on.config_changed(), complete_state)

        status = state_out.unit_status
        if status.name == "blocked":
            assert "integration missing" not in status.message, (
                f"Charm blocked on missing integration despite all "
                f"mandatory relations present: {status.message}"
            )


class TestCephAccess:
    """Test charm provides secret via ceph-access."""

    def test_ceph_access(self, ctx, complete_relations, mock_snap):
        """Ceph-access relation should receive secret credentials."""
        ceph_access_rel = testing.Relation(
            endpoint="ceph-access",
            remote_app_name="openstack-hypervisor",
            remote_units_data={0: {"oui": "non"}},
        )
        cinder_volume_rel = [
            r for r in complete_relations if r.endpoint == "cinder-volume"
        ][0]
        state_in = testing.State(
            leader=True,
            relations=[
                *complete_relations,
                peer_relation(),
                ceph_access_rel,
            ],
        )
        # Trigger cinder-volume relation-changed so the volume_ready
        # callback fires, which then drives configure_charm end-to-end.
        state_out = ctx.run(
            ctx.on.relation_changed(cinder_volume_rel), state_in
        )

        # Check mandatory relations are all ready
        status = state_out.unit_status
        if status.name == "blocked":
            assert "integration missing" not in status.message

        # Verify snap settings were applied with correct backend config
        settings = _backend_settings(mock_snap)
        secret_uuid = settings.pop("rbd-secret-uuid")
        assert str(uuid.UUID(secret_uuid)) == secret_uuid
        assert settings == {
            "volume-backend-name": "cinder-volume-ceph",
            "mon-hosts": "192.0.2.2",
            "rbd-pool": "cinder-volume-ceph",
            "rbd-user": "cinder-volume-ceph",
            "rbd-key": "AQBUfpVeNl7CHxAA8/f6WTcYFxW2dJ5VyvWmJg==",
            "auth": "cephx",
        }

        # Verify ceph-access relation data contains the secret reference
        out_rel = state_out.get_relation(ceph_access_rel.id)
        assert out_rel.local_app_data.get("access-credentials", "").startswith(
            "secret:"
        )

    def test_volume_dd_blocksize(self, ctx, complete_relations, mock_snap):
        """volume-dd-blocksize config flows into the snap backend config."""
        cinder_volume_rel = next(
            r for r in complete_relations if r.endpoint == "cinder-volume"
        )
        state_in = testing.State(
            leader=True,
            relations=[*complete_relations, peer_relation()],
            config={"volume-dd-blocksize": 512},
        )
        # Trigger cinder-volume relation-changed so the volume_ready
        # callback fires, which then drives configure_charm end-to-end.
        ctx.run(ctx.on.relation_changed(cinder_volume_rel), state_in)

        assert _backend_settings(mock_snap)["volume-dd-blocksize"] == 512


BACKEND_KEY = "ceph.cinder-volume-ceph"
CEPH_KEY = "AQBUfpVeNl7CHxAA8/f6WTcYFxW2dJ5VyvWmJg=="
FSID_A = "11111111-2222-3333-4444-555555555555"
FSID_B = "66666666-7777-8888-9999-000000000000"
REQUIRED_SETTINGS = ("rbd-pool", "rbd-user", "mon-hosts", "rbd-key")


def _cinder_volume_unit_data(state_out) -> dict:
    """Local unit data on the cinder-volume relation (set_ready writes here)."""
    rel = [r for r in state_out.relations if r.endpoint == "cinder-volume"][0]
    return dict(rel.local_unit_data)


def _run_volume_ready(ctx, ceph_rel, config=None, peer_app_data=None):
    """Drive configure_charm end-to-end via cinder-volume relation-changed."""
    cinder_volume_rel = cinder_volume_relation()
    peer = peer_relation()
    if peer_app_data:
        peer = dataclasses.replace(peer, local_app_data=peer_app_data)
    state_in = testing.State(
        leader=True,
        config=config or {},
        relations=[ceph_rel, cinder_volume_rel, peer],
    )
    return ctx.run(ctx.on.relation_changed(cinder_volume_rel), state_in)


def _stored(state_out) -> dict:
    """The charm's _state after a run."""
    return state_out.get_stored_state(
        "_state", owner_path="CinderVolumeCephOperatorCharm"
    ).content


def _backend_settings(mock_snap) -> dict:
    """The backend's settings as snapd would hold them after every write."""
    config = mock_snap.SnapCache.return_value["cinder-volume"].config
    try:
        return config.get(BACKEND_KEY)
    except KeyError:
        return {}


def _seed_backend(mock_snap, settings: dict) -> None:
    """Settings already in the snap before the hook runs."""
    mock_snap.SnapCache.return_value["cinder-volume"].config.set(
        {BACKEND_KEY: settings}
    )


def _sent_ops(state_out, ceph_rel) -> list | None:
    """Ops of the broker request we sent, or None if none was sent."""
    raw = state_out.get_relation(ceph_rel.id).local_unit_data.get("broker_req")
    return None if raw is None else json.loads(raw)["ops"]


def _peer_app_data(state_out) -> dict:
    rel = [r for r in state_out.relations if r.endpoint == "peers"][0]
    return dict(rel.local_app_data)


@pytest.fixture()
def check_outcome(monkeypatch):
    """Set what ceph-check returns for a test."""

    def _set(rc=charm.CephCheckResult.OK, fsid=None):
        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm,
            "_run_ceph_check",
            lambda self: charm.CephCheckOutcome(rc, fsid),
        )

    return _set


class TestCreatePoolOptOut:
    """create-pool=false: request a key only, never a pool."""

    def test_default_requests_pool_on_join(self, ctx):
        """Baseline: create-pool=true asks for a pool."""
        ceph_rel = ceph_relation_no_broker()
        state_in = testing.State(leader=True, relations=[ceph_rel])
        state_out = ctx.run(
            ctx.on.relation_joined(ceph_rel, remote_unit=0), state_in
        )
        assert _sent_ops(state_out, ceph_rel)

    def test_empty_request_on_join(self, ctx):
        """create-pool=false sends a request with no ops."""
        ceph_rel = ceph_relation_no_broker()
        state_in = testing.State(
            leader=True, config={"create-pool": False}, relations=[ceph_rel]
        )
        state_out = ctx.run(
            ctx.on.relation_joined(ceph_rel, remote_unit=0), state_in
        )
        assert _sent_ops(state_out, ceph_rel) == []

    def test_switching_off_replaces_pool_request(self, ctx):
        """A pool request sent earlier is replaced by an empty one."""
        from charmhelpers.contrib.storage.linux.ceph import (
            CephBrokerRq,
        )

        old = CephBrokerRq(api_version=1)
        old.add_op_create_replicated_pool(name="cinder-volume-ceph")
        ceph_rel = dataclasses.replace(
            ceph_relation_no_broker(),
            local_unit_data={"broker_req": old.request},
        )
        state_in = testing.State(
            leader=True, config={"create-pool": False}, relations=[ceph_rel]
        )
        state_out = ctx.run(
            ctx.on.relation_joined(ceph_rel, remote_unit=0), state_in
        )
        assert _sent_ops(state_out, ceph_rel) == []

    def test_waits_for_broker_response(self, ctx, mock_snap):
        """Key and monitors alone are not enough: wait for the response."""
        state_out = _run_volume_ready(
            ctx, ceph_relation_no_broker(), config={"create-pool": False}
        )
        assert not _backend_settings(mock_snap)
        assert state_out.unit_status.name == "waiting"

    def test_ready_once_response_arrives(self, ctx, mock_snap):
        """The empty request's response makes the backend configurable."""
        _run_volume_ready(
            ctx, ceph_relation_complete(), config={"create-pool": False}
        )
        assert _backend_settings(mock_snap).get("rbd-key") == CEPH_KEY


class TestReadiness:
    """Readiness: set_ready() needs the real secret uuid first.

    Without pool creation it also needs a verified cluster.
    """

    def test_secret_uuid_written_before_ready(self, ctx, mock_snap):
        """The first write already carries the real uuid, never 'unknown'."""
        _run_volume_ready(ctx, ceph_relation_complete())
        secret_uuid = _backend_settings(mock_snap)["rbd-secret-uuid"]
        assert str(uuid.UUID(secret_uuid)) == secret_uuid

    def test_existing_pool_needs_ceph_check(self, ctx):
        """create-pool=false and a snap without ceph-check: blocked, not ready."""
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete(), config={"create-pool": False}
        )
        assert state_out.unit_status.name == "blocked"
        assert "needs ceph-check" in state_out.unit_status.message
        assert "backend" not in _cinder_volume_unit_data(state_out)

    def test_existing_pool_needs_fsid(self, ctx, check_outcome):
        """create-pool=false and OK without an fsid: blocked, not ready."""
        check_outcome(fsid=None)
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete(), config={"create-pool": False}
        )
        assert state_out.unit_status.name == "blocked"
        assert "no cluster fsid" in state_out.unit_status.message
        assert "backend" not in _cinder_volume_unit_data(state_out)

    def test_existing_pool_ready_when_verified(self, ctx, check_outcome):
        """Verified pool and cluster: the backend is signalled ready."""
        check_outcome(fsid=FSID_A)
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete(), config={"create-pool": False}
        )
        assert _cinder_volume_unit_data(state_out)["backend"] == BACKEND_KEY


class TestClientName:
    """rbd-user follows the provider's client-name when it sends one (P8)."""

    def test_default_is_app_name(self, ctx, mock_snap):
        """Without a provider client-name, rbd-user is the app name."""
        _run_volume_ready(ctx, ceph_relation_complete())
        assert _backend_settings(mock_snap)["rbd-user"] == "cinder-volume-ceph"

    def test_provider_client_name_used(self, ctx, mock_snap):
        """A client-name from the provider becomes rbd-user."""
        _run_volume_ready(
            ctx, ceph_relation_complete({"client-name": "cinder"})
        )
        assert _backend_settings(mock_snap)["rbd-user"] == "cinder"

    def test_permission_message_names_client(self, ctx, check_outcome):
        """The pool check reports the identity actually in use."""
        check_outcome(charm.CephCheckResult.PERMISSION_DENIED)
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete({"client-name": "cinder"})
        )
        assert "client.cinder not authorized" in state_out.unit_status.message


class TestBrokerRejected:
    """A failed broker response blocks with the provider's message (P14)."""

    def test_rejection_blocks(self, ctx, mock_snap):
        """A failed broker response blocks and writes no setting."""
        stderr = "ceph-integrator cannot create pools"
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete(
                rsp_extra={"exit-code": 1, "stderr": stderr}
            ),
        )
        assert state_out.unit_status.name == "blocked"
        assert (
            f"ceph provider rejected request: {stderr}"
            in state_out.unit_status.message
        )
        assert not _backend_settings(mock_snap)

    def test_rejection_without_stderr(self, ctx):
        """No stderr in response: the message gives the exit code."""
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete(rsp_extra={"exit-code": 2})
        )
        assert "exit-code 2" in state_out.unit_status.message

    def test_stale_rejection_ignored(self, ctx):
        """A failure for an older request id is not reported."""
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete(
                rsp_extra={"exit-code": 1, "request-id": "old", "stderr": "x"}
            ),
        )
        assert state_out.unit_status.name != "blocked"


class TestFsid:
    """The backend stays pinned to one cluster."""

    def test_leader_pins_and_sends_fsid(self, ctx, mock_snap, check_outcome):
        """The leader pins the cluster fsid and sends it to the snap."""
        check_outcome(fsid=FSID_A)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert _peer_app_data(state_out)[charm.FSID_PEER_KEY] == FSID_A
        assert _backend_settings(mock_snap)["fsid"] == FSID_A
        assert state_out.unit_status.name != "blocked"

    def test_changed_fsid_blocks(self, ctx, check_outcome):
        """A cluster other than the pinned one blocks."""
        check_outcome(fsid=FSID_B)
        cinder_volume_rel = cinder_volume_relation()
        state_in = testing.State(
            leader=True,
            relations=[
                ceph_relation_complete(),
                cinder_volume_rel,
                testing.PeerRelation(
                    endpoint="peers",
                    local_app_data={charm.FSID_PEER_KEY: FSID_A},
                ),
            ],
        )
        state_out = ctx.run(
            ctx.on.relation_changed(cinder_volume_rel), state_in
        )
        assert state_out.unit_status.name == "blocked"
        assert (
            f"ceph cluster fsid changed (expected {FSID_A}, got {FSID_B})"
            in state_out.unit_status.message
        )

    def test_provider_fsid_mismatch_blocks(self, ctx, check_outcome):
        """Provider and cluster disagree on the fsid: block, pin nothing."""
        check_outcome(fsid=FSID_B)
        state_out = _run_volume_ready(
            ctx, ceph_relation_complete({"fsid": FSID_A})
        )
        assert state_out.unit_status.name == "blocked"
        assert (
            f"ceph fsid mismatch (provider {FSID_A}, cluster {FSID_B})"
            in state_out.unit_status.message
        )
        assert charm.FSID_PEER_KEY not in _peer_app_data(state_out)

    def test_provider_fsid_sent_before_check(self, ctx, mock_snap):
        """With no pin yet, the provider's fsid goes to the snap."""
        _run_volume_ready(ctx, ceph_relation_complete({"fsid": FSID_A}))
        assert _backend_settings(mock_snap)["fsid"] == FSID_A

    def test_non_leader_does_not_pin(self, ctx, check_outcome):
        """Only the leader writes the fsid pin."""
        check_outcome(fsid=FSID_A)
        cinder_volume_rel = cinder_volume_relation()
        state_in = testing.State(
            leader=False,
            relations=[
                ceph_relation_complete(),
                cinder_volume_rel,
                peer_relation(),
            ],
        )
        state_out = ctx.run(
            ctx.on.relation_changed(cinder_volume_rel), state_in
        )
        assert charm.FSID_PEER_KEY not in _peer_app_data(state_out)

    def test_no_fsid_from_old_snap(self, ctx, check_outcome):
        """Exit 0 without and fsid: nothing pinned, not blocked."""
        check_outcome(fsid=None)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert charm.FSID_PEER_KEY not in _peer_app_data(state_out)
        assert state_out.unit_status.name != "blocked"

    def test_relation_broken_keeps_pin(self, ctx):
        """The backend identity outlives the relation, so its pin does too."""
        ceph_rel = ceph_relation_complete()
        state_in = testing.State(
            leader=True,
            relations=[
                ceph_rel,
                cinder_volume_relation(),
                testing.PeerRelation(
                    endpoint="peers",
                    local_app_data={charm.FSID_PEER_KEY: FSID_A},
                ),
            ],
        )
        state_out = ctx.run(ctx.on.relation_broken(ceph_rel), state_in)
        assert _peer_app_data(state_out)[charm.FSID_PEER_KEY] == FSID_A

    def test_fsid_write_keeps_other_settings(
        self, ctx, mock_snap, check_outcome
    ):
        """Pinning the fsid must not wipe the backend's settings."""
        check_outcome(fsid=FSID_A)
        _run_volume_ready(ctx, ceph_relation_complete())
        settings = _backend_settings(mock_snap)
        assert settings["fsid"] == FSID_A
        for key in REQUIRED_SETTINGS:
            assert settings.get(key), key

    def test_provider_cluster_change_blocks_before_writing(
        self, ctx, mock_snap, check_outcome
    ):
        """A provider on another cluster is refused before any write."""
        check_outcome(fsid=FSID_B)
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete({"fsid": FSID_B}),
            peer_app_data={charm.FSID_PEER_KEY: FSID_A},
        )
        assert state_out.unit_status.name == "blocked"
        assert (
            f"ceph cluster fsid changed (expected {FSID_A}, got {FSID_B})"
            in state_out.unit_status.message
        )
        assert not _backend_settings(mock_snap)

    def test_cluster_change_restores_previous_settings(
        self, ctx, mock_snap, check_outcome
    ):
        """No provider fsid, the probe finds another cluster: undo."""
        previous = {
            "volume-backend-name": "cinder-volume-ceph",
            "mon-hosts": "192.0.2.9",
            "rbd-pool": "cinder-volume-ceph",
            "rbd-user": "cinder-volume-ceph",
            "rbd-key": CEPH_KEY,
            "auth": "cephx",
            "fsid": FSID_A,
        }
        _seed_backend(mock_snap, previous)
        check_outcome(fsid=FSID_B)
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete(),
            peer_app_data={charm.FSID_PEER_KEY: FSID_A},
        )
        assert state_out.unit_status.name == "blocked"
        settings = _backend_settings(mock_snap)
        settings.pop("rbd-secret-uuid", None)
        assert settings == previous
        assert "backend" not in _cinder_volume_unit_data(state_out)

    def test_failed_restore_keeps_cluster_block(
        self, ctx, mock_snap, check_outcome
    ):
        """Snapd refusing the restore still blocks on the cluster change."""
        _seed_backend(
            mock_snap, {"rbd-pool": "cinder-volume-ceph", "fsid": FSID_A}
        )
        snap = mock_snap.SnapCache.return_value["cinder-volume"]
        writes = []

        def set_then_fail(config, typed=False):
            writes.append(config)
            if len(writes) > 1:
                raise mock_snap.SnapError("snapd change in progress")
            snap.config.set(config, typed)

        snap.set.side_effect = set_then_fail
        check_outcome(fsid=FSID_B)
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete(),
            peer_app_data={charm.FSID_PEER_KEY: FSID_A},
        )
        assert len(writes) == 2
        assert state_out.unit_status.name == "blocked"
        assert (
            f"ceph cluster fsid changed (expected {FSID_A}, got {FSID_B})"
            in state_out.unit_status.message
        )


class TestPoolCheck:
    """Pool verification through the snap's ceph-check."""

    @pytest.fixture()
    def check_rc(self, monkeypatch):
        """Set the ceph-check return code for a test."""

        def _set(rc):
            monkeypatch.setattr(
                charm.CinderVolumeCephOperatorCharm,
                "_run_ceph_check",
                lambda self: charm.CephCheckOutcome(rc),
            )

        return _set

    def test_pool_ok(self, ctx, check_rc):
        """Exit 0: not blocked."""
        check_rc(charm.CephCheckResult.OK)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name != "blocked"
        assert _cinder_volume_unit_data(state_out)["backend"] == BACKEND_KEY

    def test_pool_missing_blocks(self, ctx, check_rc):
        """Missing pool: blocked, message names the pool."""
        check_rc(charm.CephCheckResult.POOL_MISSING)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "blocked"
        assert (
            "pool 'cinder-volume-ceph' does not exist"
            in state_out.unit_status.message
        )

    def test_permission_denied_blocks(self, ctx, check_rc):
        """Unauthorized identity: blocked, message names identity and pool."""
        check_rc(charm.CephCheckResult.PERMISSION_DENIED)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "blocked"
        assert (
            "client.cinder-volume-ceph not authorized for pool "
            "'cinder-volume-ceph'" in state_out.unit_status.message
        )

    def test_unreachable_blocks(self, ctx, check_rc):
        """Unreachable cluster is reported distinctly."""
        check_rc(charm.CephCheckResult.UNREACHABLE)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "blocked"
        assert "ceph cluster unreachable" in state_out.unit_status.message

    def test_unknown_rc_maps_to_error(self):
        """Codes outside the contract never raise; they become ERROR."""
        assert charm.CephCheckResult(99) is charm.CephCheckResult.ERROR

    def test_unknown_rc_blocks(self, ctx, check_rc):
        """A code the charm does not know still blocks."""
        check_rc(charm.CephCheckResult(99))
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "blocked"
        assert "ceph pool check failed" in state_out.unit_status.message

    def test_failed_check_does_not_signal_ready(self, ctx, check_rc):
        """The principal is not told the backend is ready on failure."""
        check_rc(charm.CephCheckResult.POOL_MISSING)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert "backend" not in _cinder_volume_unit_data(state_out)

    def test_old_snap_skips_check(self, ctx):
        """No ceph-check in the snap (default fixture): not blocked."""
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name != "blocked"

    def test_update_status_rechecks(self, ctx, monkeypatch):
        """update-status re-runs the check while the backend is unverified."""
        calls = []

        def _record(self):
            calls.append(True)
            return charm.CephCheckOutcome(charm.CephCheckResult.OK)

        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm, "_run_ceph_check", _record
        )
        state_in = testing.State(
            leader=True,
            relations=[
                ceph_relation_complete(),
                cinder_volume_relation(),
                peer_relation(),
            ],
            stored_states=[
                testing.StoredState(
                    owner_path="CinderVolumeCephOperatorCharm",
                    name="_state",
                    content={"volume_ready": True, "ceph_check_pending": True},
                )
            ],
        )
        ctx.run(ctx.on.update_status(), state_in)
        assert calls

    def test_update_status_skips_verified_backend(
        self, ctx, monkeypatch, mock_snap
    ):
        """A verified backend: update-status runs no check and writes nothing."""
        calls = []
        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm,
            "_run_ceph_check",
            lambda self: calls.append(True),
        )
        state_in = testing.State(
            leader=True,
            relations=[
                ceph_relation_complete(),
                cinder_volume_relation(),
                peer_relation(),
            ],
            stored_states=[
                testing.StoredState(
                    owner_path="CinderVolumeCephOperatorCharm",
                    name="_state",
                    content={
                        "volume_ready": True,
                        "ceph_check_pending": False,
                    },
                )
            ],
        )
        ctx.run(ctx.on.update_status(), state_in)
        assert not calls
        mock_snap.SnapCache.return_value[
            "cinder-volume"
        ].set.assert_not_called()

    def test_failed_check_keeps_recheck_pending(self, ctx, check_rc):
        """A blocked check leaves the backend for update-status to retry."""
        check_rc(charm.CephCheckResult.POOL_MISSING)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert _stored(state_out)["ceph_check_pending"] is True

    def test_passed_check_clears_recheck(self, ctx, check_rc):
        """Once ready, update-status stops re-checking."""
        check_rc(charm.CephCheckResult.OK)
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert _stored(state_out)["ceph_check_pending"] is False

    def test_codes_match_snap_contract(self):
        """Mirrors snap-cinder-volume's ceph_check.Result; never renumber."""
        assert {r.name: int(r) for r in charm.CephCheckResult} == {
            "OK": 0,
            "ERROR": 1,
            "USAGE": 2,
            "POOL_MISSING": 3,
            "PERMISSION_DENIED": 4,
            "UNREACHABLE": 5,
            "NOT_RENDERED": 6,
        }


class TestRunCephCheck:
    """_run_ceph_check: detection, return codes, fsid parsing."""

    @staticmethod
    def _self():
        return types.SimpleNamespace(
            snap_name="cinder-volume",
            model=types.SimpleNamespace(
                app=types.SimpleNamespace(name="cinder-volume-ceph")
            ),
        )

    @staticmethod
    def _run(self_):
        return charm.CinderVolumeCephOperatorCharm._run_ceph_check(self_)

    @staticmethod
    def _fake_run(monkeypatch, rc=0, stdout="", calls=None):
        def _run(cmd, **kwargs):
            if calls is not None:
                calls.append(cmd)
            return subprocess.CompletedProcess(
                cmd, rc, stdout=stdout, stderr=""
            )

        monkeypatch.setattr(charm.subprocess, "run", _run)

    def test_missing_command_returns_none(self, monkeypatch):
        """No wrapper in /snap/bin: skipped, nothing is run."""
        calls = []
        self._fake_run(monkeypatch, calls=calls)
        assert self._run(self._self()) is None
        assert calls == []

    def test_present_command_runs_and_parses_fsid(self, snap_bin, monkeypatch):
        """An installed wrapper is run and its fsid parsed."""
        (snap_bin / "cinder-volume.ceph-check").touch()
        calls = []
        self._fake_run(monkeypatch, stdout='{"fsid": "f-1"}', calls=calls)
        outcome = self._run(self._self())
        assert calls == [
            ["snap", "run", "cinder-volume.ceph-check", "cinder-volume-ceph"]
        ]
        assert outcome == charm.CephCheckOutcome(
            charm.CephCheckResult.OK, "f-1"
        )

    def test_failure_code_maps_to_result(self, snap_bin, monkeypatch):
        """A failure exit code maps to its result, with no fsid."""
        (snap_bin / "cinder-volume.ceph-check").touch()
        self._fake_run(monkeypatch, rc=3)
        outcome = self._run(self._self())
        assert outcome.rc == charm.CephCheckResult.POOL_MISSING
        assert outcome.fsid is None

    def test_timeout_is_unreachable(self, snap_bin, monkeypatch):
        """A ceph-check timeout counts as an unreachable cluster."""
        (snap_bin / "cinder-volume.ceph-check").touch()

        def _timeout(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, charm.CEPH_CHECK_TIMEOUT)

        monkeypatch.setattr(charm.subprocess, "run", _timeout)
        outcome = self._run(self._self())
        assert outcome.rc == charm.CephCheckResult.UNREACHABLE

    def test_unparseable_stdout_keeps_ok_without_fsid(
        self, snap_bin, monkeypatch
    ):
        """Output that is not JSON keeps OK, without an fsid."""
        (snap_bin / "cinder-volume.ceph-check").touch()
        self._fake_run(monkeypatch, stdout="not json")
        outcome = self._run(self._self())
        assert outcome == charm.CephCheckOutcome(
            charm.CephCheckResult.OK, None
        )


class TestNotRendered:
    """NOT_RENDERED: supply the fsid and retry once, then block."""

    @staticmethod
    def _sequence(monkeypatch, mock_snap, outcomes):
        """Scripted ceph-check that, like the real one, reads the snap settings."""
        it = iter(outcomes)

        def _check(self):
            settings = _backend_settings(mock_snap)
            if not all(settings.get(key) for key in REQUIRED_SETTINGS):
                return charm.CephCheckOutcome(charm.CephCheckResult.USAGE)
            return next(it)

        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm, "_run_ceph_check", _check
        )

    def test_fsid_unblocks_rendering(self, ctx, mock_snap, monkeypatch):
        """Same pool name on another cluster: first NOT_RENDERED, then OK."""
        self._sequence(
            monkeypatch,
            mock_snap,
            [
                charm.CephCheckOutcome(
                    charm.CephCheckResult.NOT_RENDERED, "f-ext"
                ),
                charm.CephCheckOutcome(charm.CephCheckResult.OK, "f-ext"),
            ],
        )
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "active"
        assert _peer_app_data(state_out)[charm.FSID_PEER_KEY] == "f-ext"

    def test_still_not_rendered_blocks(self, ctx, mock_snap, monkeypatch):
        """Real duplicate: still refused after the fsid is supplied."""
        self._sequence(
            monkeypatch,
            mock_snap,
            [
                charm.CephCheckOutcome(
                    charm.CephCheckResult.NOT_RENDERED, "f-ext"
                ),
                charm.CephCheckOutcome(
                    charm.CephCheckResult.NOT_RENDERED, "f-ext"
                ),
            ],
        )
        state_out = _run_volume_ready(ctx, ceph_relation_complete())
        assert state_out.unit_status.name == "blocked"
        assert "rejected backend" in state_out.unit_status.message

    def test_not_rendered_with_fsid_already_set_blocks_without_retry(
        self, ctx, monkeypatch
    ):
        """The fsid already in the snap: no retry, block straight away."""
        calls = []

        def _once(self):
            calls.append(1)
            return charm.CephCheckOutcome(
                charm.CephCheckResult.NOT_RENDERED, "f-ext"
            )

        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm, "_run_ceph_check", _once
        )
        state_out = _run_volume_ready(
            ctx,
            ceph_relation_complete(),
            peer_app_data={charm.FSID_PEER_KEY: "f-ext"},
        )
        assert state_out.unit_status.name == "blocked"
        assert len(calls) == 1


class TestCleanupOnRemoval:
    """Removal drops the backend's snap settings."""

    def test_remove_unsets_backend(self, ctx, monkeypatch):
        """Never-ready backend still removes its snap settings."""
        snap_mock = Mock()
        monkeypatch.setattr(
            charm.CinderVolumeCephOperatorCharm,
            "get_snap",
            Mock(return_value=snap_mock),
        )
        ctx.run(ctx.on.remove(), testing.State(leader=True))
        snap_mock.unset.assert_called_once_with("ceph.cinder-volume-ceph")

    def test_snap_name_falls_back_to_stored(self, ctx):
        """Without the relation, snap_name comes from stored state."""
        state = testing.State(
            leader=True,
            stored_states={
                testing.StoredState(
                    owner_path="CinderVolumeCephOperatorCharm",
                    name="_state",
                    content={"snap_name": "cinder-volume"},
                )
            },
        )
        with ctx(ctx.on.update_status(), state) as mgr:
            assert mgr.charm.snap_name == "cinder-volume"
