#!/usr/bin/env python3

#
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

"""Cinder Ceph Operator Charm.

This charm provide Cinder <-> Ceph integration as part
of an OpenStack deployment
"""

import dataclasses
import enum
import json
import logging
import subprocess
import uuid
from pathlib import (
    Path,
)
from typing import (
    Callable,
    Mapping,
)

import charms.cinder_volume_ceph.v0.ceph_access as sunbeam_ceph_access  # noqa
import charms.operator_libs_linux.v2.snap as snap
import ops
import ops.charm
import ops_sunbeam.charm as charm
import ops_sunbeam.config_contexts as config_contexts
import ops_sunbeam.guard as sunbeam_guard
import ops_sunbeam.relation_handlers as relation_handlers
import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.tracing as sunbeam_tracing
from ops.model import (
    BlockedStatus,
    Relation,
    SecretRotate,
)
from ops_sunbeam import (
    compound_status,
)

CEPH_CHECK_TIMEOUT = 60
FSID_PEER_KEY = "ceph-fsid"

SNAP_BIN = Path("/snap/bin")

logger = logging.getLogger(__name__)


class CephCheckResult(enum.IntEnum):
    """Exit code of `<snap>.ceph-check <backend>`.

    Mirrors ``Result`` in snap-cinder-volume's cinder_volume/ceph_check.py.
    Both sides pin the values in a unit test; unknown codes map to ERROR.
    """

    OK = 0
    ERROR = 1
    USAGE = 2
    POOL_MISSING = 3
    PERMISSION_DENIED = 4
    UNREACHABLE = 5
    NOT_RENDERED = 6

    @classmethod
    def _missing_(cls, value):
        return cls.ERROR


@dataclasses.dataclass(frozen=True)
class CephCheckOutcome:
    """Result of `<snap>.ceph-check backend`.

    ``fsid`` is set when the snap connected (OK or NOT_RENDERED) and printed the
    fsid; older snaps do not.
    """

    rc: CephCheckResult
    fsid: str | None = None


@sunbeam_tracing.trace_type
class CinderCephConfigurationContext(config_contexts.ConfigContext):
    """Configuration context for cinder parameters."""

    charm: "CinderVolumeCephOperatorCharm"

    def context(self) -> dict:
        """Generate context information for cinder config."""
        config = self.charm.model.config.get
        data_pool_name = config("rbd-pool-name") or self.charm.app.name
        if config("pool-type") == sunbeam_rhandlers.ERASURE_CODED:
            pool_name = (
                config("ec-rbd-metadata-pool") or f"{data_pool_name}-metadata"
            )
        else:
            pool_name = data_pool_name
        backend_name = config("volume-backend-name") or self.charm.app.name
        return {
            "rbd_pool": pool_name,
            "rbd_user": self.charm.ceph.client_name or self.charm.app.name,
            "backend_name": backend_name,
            "backend_availability_zone": config("backend-availability-zone"),
            "volume_dd_blocksize": config("volume-dd-blocksize"),
            "secret_uuid": self.charm.get_secret_uuid() or "unknown",
        }


@sunbeam_tracing.trace_type
class CephAccessProvidesHandler(sunbeam_rhandlers.RelationHandler):
    """Handler for identity service relation."""

    interface: sunbeam_ceph_access.CephAccessProvides

    def __init__(
        self,
        charm: charm.OSBaseOperatorCharm,
        relation_name: str,
        callback_f: Callable,
    ):
        super().__init__(charm, relation_name, callback_f)

    def setup_event_handler(self):
        """Configure event handlers for an Identity service relation."""
        logger.debug("Setting up Ceph Access event handler")
        ceph_access_svc = sunbeam_tracing.trace_type(
            sunbeam_ceph_access.CephAccessProvides
        )(
            self.charm,
            self.relation_name,
        )
        self.framework.observe(
            ceph_access_svc.on.ready_ceph_access_clients,
            self._on_ceph_access_ready,
        )
        return ceph_access_svc

    def _on_ceph_access_ready(self, event) -> None:
        """Handles AMQP change events."""
        # Ready is only emitted when the interface considers
        # that the relation is complete.
        self.callback_f(event)

    @property
    def ready(self) -> bool:
        """Report if relation is ready."""
        return True


@sunbeam_tracing.trace_type
class CinderVolumeCephClientHandler(sunbeam_rhandlers.CephClientHandler):
    """Ceph-client handler that can consume an existing pool."""

    @property
    def create_pool(self) -> bool:
        """Whether pool creation should be requested from the provider."""
        return bool(self.model.config.get("create-pool", True))

    def request_pools(self, event: ops.framework.EventBase) -> None:
        """Request pools, or only a key when create-pool is false."""
        if self.create_pool:
            super().request_pools(event)
            return
        relations = self.model.relations[self.relation_name]
        if not relations:
            return
        rq = self.interface.new_request
        # The ceph-client interface has no public call for a request without
        # operations: send_request_if_needed compares against an empty
        # CephBrokerRq() when no request was sent before, so it mistakes ours
        # for one already sent. Store and publish it directly, the way the
        # interface's own _handle_broker_request stores it
        # (existing_request_complete reads the stored ops). Re-check this
        # behavior if/when the interface library is updated.
        self.interface._stored.broker_req = rq.request
        for relation in relations:
            unit_data = relation.data[self.model.unit]
            if unit_data.get("broker_req") != rq.request:
                unit_data["broker_req"] = rq.request

    def _remote_unit_value(self, field: str) -> str | None:
        """Value of *field* from the first remote unit that published a key."""
        for relation in self.model.relations[self.relation_name]:
            for unit in relation.units:
                data = relation.data[unit]
                if data.get("key") and data.get(field):
                    return data[field]
        return None

    @property
    def client_name(self) -> str | None:
        """Name of the CephX client published by provider, if any."""
        return self._remote_unit_value("client-name")

    @property
    def provider_fsid(self) -> str | None:
        """Cluster FSID published by provider, if any."""
        return self._remote_unit_value("fsid")

    @property
    def broker_error(self) -> str | None:
        """Provider's error for our current broker request, if it failed."""
        rsp_key = "broker-rsp-" + self.model.unit.name.replace("/", "-")
        for relation in self.model.relations[self.relation_name]:
            try:
                sent = json.loads(
                    relation.data[self.model.unit].get("broker_req") or "{}"
                )
            except ValueError:
                continue
            request_id = sent.get("request-id")
            if not request_id:
                continue
            for unit in relation.units:
                try:
                    rsp = json.loads(relation.data[unit].get(rsp_key) or "{}")
                except ValueError:
                    continue
                if rsp.get("request-id") == request_id and rsp.get(
                    "exit-code"
                ):
                    exit_code = rsp["exit-code"]
                    return rsp.get("stderr") or f"exit-code {exit_code}"
        return None

    def set_status(self, status: compound_status.Status) -> None:
        """Report a rejected broker request instead of waiting."""
        error = self.broker_error
        if error:
            status.set(
                BlockedStatus(f"ceph provider rejected request: {error}")
            )
            return
        super().set_status(status)


@sunbeam_tracing.trace_sunbeam_charm
class CinderVolumeCephOperatorCharm(charm.OSCinderVolumeDriverOperatorCharm):
    """Cinder/Ceph Operator charm."""

    service_name = "cinder-volume-ceph"

    client_secret_key = "secret-uuid"

    ceph_access_relation_name = "ceph-access"

    def __init__(self, framework: ops.Framework):
        super().__init__(framework)
        self._state.set_default(snap_name=None, ceph_check_pending=False)
        self.framework.observe(self.on.update_status, self._on_update_status)
        self.framework.observe(self.on.remove, self._on_remove)
        self.framework.observe(
            self.on["ceph"].relation_broken, self._on_ceph_relation_broken
        )

    def _on_update_status(self, event: ops.UpdateStatusEvent) -> None:
        """Re-verify a backend that has not passed ceph-check yet.

        Creating a missing pool, granting caps or bringing the cluster back
        happens outside Juju and raises no event, so update-status is the
        only point where a blocked backend can notice and return to active.
        A verified backend is left alone: configure_charm re-sends every
        backend setting to the snap, and ceph-check can take up to a minute.
        """
        if self._state.ceph_check_pending:
            self.configure_charm(event)

    def _on_ceph_relation_broken(self, event: ops.RelationBrokenEvent) -> None:
        """Keep the pinned cluster: the backend and its secret outlive the relation."""
        self.configure_charm(event)

    def _on_remove(self, event: ops.RemoveEvent) -> None:
        """Drop the backend's snap settings, even if it never reported ready."""
        try:
            self.get_snap().unset(self.backend_key)
        except (snap.SnapError, sunbeam_guard.WaitingExceptionError) as e:
            logger.warning(f"could not unset {self.backend_key}: {e}")

    def configure_charm(self, event: ops.EventBase):
        """Catchall handler to configure charm services."""
        super().configure_charm(event)
        if self.has_ceph_relation() and self.ceph.ready:
            logger.info("CONFIG changed and ceph ready: calling request pools")
            self.ceph.request_pools(event)

    @property
    def backend_key(self) -> str:
        """Return the backend key."""
        return "ceph." + self.model.app.name

    @property
    def snap_name(self) -> str:
        """Principal's snap name, persisted so teardown can still reach the snap."""
        try:
            name = super().snap_name
        except sunbeam_guard.WaitingExceptionError:
            if self._state.snap_name:
                return self._state.snap_name
            raise
        if self._state.snap_name != name:
            self._state.snap_name = name
        return name

    def get_relation_handlers(
        self, handlers: list[relation_handlers.RelationHandler] | None = None
    ) -> list[relation_handlers.RelationHandler]:
        """Relation handlers for the service."""
        handlers = handlers or []
        self.ceph = CinderVolumeCephClientHandler(
            self,
            "ceph",
            self.configure_charm,
            allow_ec_overwrites=True,
            app_name="rbd",
            mandatory="ceph" in self.mandatory_relations,
        )
        handlers.append(self.ceph)
        self.ceph_access = CephAccessProvidesHandler(
            self,
            "ceph-access",
            self.process_ceph_access_client_event,
        )  # type: ignore
        handlers.append(self.ceph_access)
        return super().get_relation_handlers(handlers)

    def has_ceph_relation(self) -> bool:
        """Returns whether or not the application has been related to Ceph.

        :return: True if the ceph relation has been made, False otherwise.
        """
        return self.model.get_relation("ceph") is not None

    def get_backend_configuration(self) -> Mapping:
        """Return the backend configuration."""
        try:
            contexts = self.contexts()
            return {
                "volume-backend-name": contexts.cinder_ceph.backend_name,
                "backend-availability-zone": contexts.cinder_ceph.backend_availability_zone,
                "volume-dd-blocksize": contexts.cinder_ceph.volume_dd_blocksize,
                "mon-hosts": contexts.ceph.mon_hosts,
                "rbd-pool": contexts.cinder_ceph.rbd_pool,
                "rbd-user": contexts.cinder_ceph.rbd_user,
                "rbd-secret-uuid": contexts.cinder_ceph.secret_uuid,
                "rbd-key": contexts.ceph.key,
                "auth": contexts.ceph.auth,
                "fsid": (
                    self.peers.get_app_data(FSID_PEER_KEY)
                    or self.ceph.provider_fsid
                ),
            }
        except AttributeError as e:
            raise sunbeam_guard.WaitingExceptionError(
                "Data missing: {}".format(e.name)
            )

    @property
    def config_contexts(self) -> list[config_contexts.ConfigContext]:
        """Configuration contexts for the operator."""
        return [CinderCephConfigurationContext(self, "cinder_ceph")]

    def _set_or_update_rbd_secret(
        self,
        ceph_key: str,
        scope: dict = {},
        rotate: SecretRotate = SecretRotate.NEVER,
    ) -> str:
        """Create ceph access secret or update it.

        Create ceph access secret or if it already exists check the contents
        and update them if needed.
        """
        rbd_secret_uuid_id = self.peers.get_app_data(self.client_secret_key)
        if rbd_secret_uuid_id:
            secret = self.model.get_secret(id=rbd_secret_uuid_id)
            secret_data = secret.get_content(refresh=True)
            if secret_data.get("key") != ceph_key:
                secret_data["key"] = ceph_key
                secret.set_content(secret_data)
        else:
            secret = self.model.app.add_secret(
                {
                    "uuid": str(uuid.uuid4()),
                    "key": ceph_key,
                },
                label=self.client_secret_key,
                rotate=rotate,
            )
            self.peers.set_app_data(
                {
                    self.client_secret_key: secret.id,
                }
            )
        if "relation" in scope:
            secret.grant(scope["relation"])

        return secret.id

    def get_secret_uuid(self) -> str | None:
        """Get the secret uuid."""
        uuid = None
        rbd_secret_uuid_id = self.peers.get_app_data(self.client_secret_key)
        if rbd_secret_uuid_id:
            secret = self.model.get_secret(id=rbd_secret_uuid_id)
            secret_data = secret.get_content(refresh=True)
            uuid = secret_data["uuid"]
        return uuid

    def configure_app_leader(self, event: ops.framework.EventBase):
        """Run global app setup.

        These are tasks that should only be run once per application and only
        the leader runs them.
        """
        if self.ceph.ready:
            self._set_or_update_rbd_secret(self.ceph.key)
            self.set_leader_ready()
            self.broadcast_ceph_access_credentials()
        else:
            raise sunbeam_guard.WaitingExceptionError(
                "Ceph relation not ready"
            )

    def can_service_requests(self) -> bool:
        """Check if unit can process client requests."""
        if self.bootstrapped() and self.unit.is_leader():
            logger.debug("Can service client requests")
            return True
        else:
            logger.debug(
                "Cannot service client requests. Bootstrapped: {} Leader {}".format(
                    self.bootstrapped(), self.unit.is_leader()
                )
            )
            return False

    def send_ceph_access_credentials(self, relation: Relation):
        """Send clients a link to the secret and grant them access."""
        rbd_secret_uuid_id = self.peers.get_app_data(self.client_secret_key)
        secret = self.model.get_secret(id=rbd_secret_uuid_id)
        secret.grant(relation)
        self.ceph_access.interface.set_ceph_access_credentials(
            self.ceph_access_relation_name, relation.id, rbd_secret_uuid_id
        )

    def process_ceph_access_client_event(self, event: ops.framework.EventBase):
        """Inform a single client of the access data."""
        self.broadcast_ceph_access_credentials(relation_id=event.relation.id)

    def broadcast_ceph_access_credentials(
        self, relation_id: str | None = None
    ) -> None:
        """Send ceph access data to clients."""
        logger.debug("Checking for outstanding client requests")
        if not self.can_service_requests():
            return
        for relation in self.framework.model.relations[
            self.ceph_access_relation_name
        ]:
            if relation_id and relation.id == relation_id:
                self.send_ceph_access_credentials(relation)
            elif not relation_id:
                self.send_ceph_access_credentials(relation)

    def configure_snap(self, event: ops.EventBase) -> None:
        """Configure the backend, then verify its pool before going ready."""
        if not bool(self._state.volume_ready):
            raise sunbeam_guard.WaitingExceptionError("Volume not ready")
        self._ensure_secret_uuid()
        self._check_provider_cluster()
        backend_context = self.get_backend_configuration()
        previous = self._backend_snap_settings()
        self.set_snap_data(backend_context, namespace=self.backend_key)
        # Cleared below once verified; until the update-status rechecks
        self._state.ceph_check_pending = True
        outcome = self.check_pool(backend_context)
        if outcome and outcome.fsid:
            try:
                self.check_fsid(outcome.fsid)
            except sunbeam_guard.BlockedExceptionError:
                # Another cluster behind the same backend: put the old settings
                # back, then block with the reason
                self._restore_backend_settings(previous)
                raise
            if backend_context.get("fsid") != outcome.fsid:
                self._set_backend_fsid(outcome.fsid)
                if outcome.rc == CephCheckResult.NOT_RENDERED:
                    outcome = self.check_pool(backend_context)
        if outcome and outcome.rc == CephCheckResult.NOT_RENDERED:
            raise sunbeam_guard.BlockedExceptionError(
                f"cinder-volume rejected backend: pool '{backend_context['rbd-pool']}' "
                "already used on this cluster? see cinder-volume snap logs"
            )
        if not self.ceph.create_pool:
            self._check_verified(outcome)
        self.cinder_volume.interface.set_ready()
        self._state.ceph_check_pending = False

    def _ensure_secret_uuid(self) -> None:
        """Create the backend's libvirt secret before its uuid goes to the snap."""
        if self.get_secret_uuid():
            return
        if self.unit.is_leader():
            self._set_or_update_rbd_secret(self.ceph.key)
            return
        raise sunbeam_guard.WaitingExceptionError(
            "Waiting on the backend secret"
        )

    def _check_provider_cluster(self) -> None:
        """Block a different cluster before any of its settings are written."""
        provider = self.ceph.provider_fsid
        pinned = self.peers.get_app_data(FSID_PEER_KEY)
        if provider and pinned and provider != pinned:
            raise sunbeam_guard.BlockedExceptionError(
                f"ceph cluster fsid changed (expected {pinned}, got {provider})"
            )

    def _backend_snap_settings(self) -> dict:
        """The backend's current snap settings, or {} if it has none yet."""
        try:
            return dict(self.get_snap().get(self.backend_key, typed=True))
        except self.snap_module.SnapError:
            return {}

    def _restore_backend_settings(self, previous: Mapping) -> None:
        """Write back an earlier set of backend settings, key by key."""
        if not previous:
            return
        current = self._backend_snap_settings()
        restore: dict = {
            f"{self.backend_key}.{key}": None
            for key in current
            if key not in previous
        }
        restore.update(
            {
                f"{self.backend_key}.{key}": value
                for key, value in previous.items()
            }
        )
        try:
            self.get_snap().set(restore, typed=True)
        except self.snap_module.SnapError:
            logger.exception(
                "Could not restore the previous %s settings", self.backend_key
            )

    def _set_backend_fsid(self, fsid: str) -> None:
        """Set only the fsid: a leaf key keeps the backend's other settings."""
        self.get_snap().set({f"{self.backend_key}.fsid": fsid}, typed=True)

    def _check_verified(self, outcome: CephCheckOutcome | None) -> None:
        """Consuming an existing pool needs ceph-check and a known cluster."""
        if outcome is None:
            raise sunbeam_guard.BlockedExceptionError(
                "create-pool=false needs ceph-check: refresh cinder-volume snap"
            )
        if not outcome.fsid:
            raise sunbeam_guard.BlockedExceptionError(
                "ceph-check returned no cluster fsid: refresh the cinder-volume snap"
            )

    def check_pool(self, backend_context: Mapping) -> CephCheckOutcome | None:
        """Verify the pool using the backend's own credentials.

        :returns: the outcome when the pool is usable (OK or NOT_RENDERED),
            or None if the snap has no ceph-check
        """
        outcome = self._run_ceph_check()
        if outcome is None:
            return None
        pool = backend_context["rbd-pool"]
        user = backend_context["rbd-user"]
        match outcome.rc:
            case CephCheckResult.OK | CephCheckResult.NOT_RENDERED:
                return outcome
            case CephCheckResult.POOL_MISSING:
                msg = f"pool '{pool}' does not exist"
            case CephCheckResult.PERMISSION_DENIED:
                msg = f"client.{user} not authorized for pool '{pool}'"
            case CephCheckResult.UNREACHABLE:
                msg = "ceph cluster unreachable"
            case _:
                # ERROR, USAGE, and any code added later
                msg = "ceph pool check failed; see juju debug-log"
        raise sunbeam_guard.BlockedExceptionError(msg)

    def check_fsid(self, fsid: str) -> None:
        """Ensure this backend remains paired with the same cluster."""
        provider = self.ceph.provider_fsid
        if provider and provider != fsid:
            raise sunbeam_guard.BlockedExceptionError(
                f"ceph fsid mismatch (provider {provider}, cluster {fsid})"
            )
        pinned = self.peers.get_app_data(FSID_PEER_KEY)
        if pinned and pinned != fsid:
            raise sunbeam_guard.BlockedExceptionError(
                f"ceph cluster fsid changed (expected {pinned}, got {fsid})"
            )
        if not pinned and self.unit.is_leader():
            self.peers.set_app_data({FSID_PEER_KEY: fsid})

    def _run_ceph_check(self) -> CephCheckOutcome | None:
        """Run `<snap>.ceph-check <backend>`; None if the snap lacks it."""
        if not (SNAP_BIN / f"{self.snap_name}.ceph-check").exists():
            logger.warning(
                f"{self.snap_name} has no ceph-check command; skipping pool verification"
            )
            return None
        cmd = [
            "snap",
            "run",
            f"{self.snap_name}.ceph-check",
            self.model.app.name,
        ]
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=CEPH_CHECK_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            logger.warning("ceph-check timed out")
            return CephCheckOutcome(CephCheckResult.UNREACHABLE)
        rc = CephCheckResult(result.returncode)
        if rc not in (CephCheckResult.OK, CephCheckResult.NOT_RENDERED):
            logger.warning(f"ceph-check rc={result.returncode}")
            return CephCheckOutcome(rc)
        try:
            fsid = json.loads(result.stdout or "{}").get("fsid")
        except (ValueError, AttributeError):
            logger.warning(
                f"ceph-check printed no usable fsid: {result.stdout}"
            )
            fsid = None
        return CephCheckOutcome(rc, fsid)


if __name__ == "__main__":  # pragma: nocover
    ops.main(CinderVolumeCephOperatorCharm)
