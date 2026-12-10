# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Sunbeam vendor data charm.

This charm is the first hop of the Nova vendor-data feature.  It takes the
operator's provider configuration, owns the Keystone application-credential
secret, and publishes the schema v1 ``provider`` value consumed by nova-k8s.
"""

import hashlib
import json
import logging
from typing import (
    Any,
    Dict,
    Optional,
)

import ops
from charms.certificate_transfer_interface.v0.certificate_transfer import (
    CertificateTransferProvides,
)
from sunbeam_vendor_data_contract import relation as vendor_data_relation
from sunbeam_vendor_data_contract import (
    vendor_data,
)

logger = logging.getLogger(__name__)

VENDOR_DATA_RELATION = "vendor-data"
CA_CERT_RELATION = "send-ca-cert"
CREDENTIAL_SECRET_ID_KEY = "credential-secret-id"
CREDENTIAL_SECRET_LABEL = "vendor-data-credential"
DISABLED = "disabled"


class SunbeamVendorDataCharm(ops.CharmBase):
    """Publish dynamic and static Nova vendor data to nova-k8s."""

    def __init__(self, framework: ops.Framework) -> None:
        super().__init__(framework)
        self.provider = vendor_data_relation.VendorDataProvides(
            self, VENDOR_DATA_RELATION
        )
        self.transfer = CertificateTransferProvides(self, CA_CERT_RELATION)
        for event in (
            self.on.config_changed,
            self.on.leader_elected,
            self.on.update_status,
            self.on.secret_changed,
            self.on[VENDOR_DATA_RELATION].relation_joined,
            self.on[VENDOR_DATA_RELATION].relation_changed,
            self.on[CA_CERT_RELATION].relation_joined,
            self.on[CA_CERT_RELATION].relation_changed,
        ):
            self.framework.observe(event, self._on_event)

    def _on_event(self, event: ops.EventBase) -> None:
        self._reconcile()

    def _relations(self) -> list[ops.Relation]:
        return list(self.model.relations.get(VENDOR_DATA_RELATION) or [])

    def _set_status(self, status: ops.StatusBase) -> None:
        self.unit.status = status

    def _reconcile(self) -> None:
        if not self.unit.is_leader():
            # UnknownStatus cannot be assigned to a Juju unit.  The feature
            # is optional, so with no relation the adapter is simply active.
            self._set_status(ops.ActiveStatus(""))
            return
        # Keep CA distribution in sync even without a vendor-data relation
        # so that clearing dynamic-ca always withdraws the certificate.
        self._sync_ca()
        if not self._relations():
            self._set_status(ops.ActiveStatus(""))
            return

        try:
            credential = self._credential()
            dynamic = self._dynamic(credential)
            static = self._static()
            if dynamic is not None and credential is None:
                self._set_status(
                    ops.WaitingStatus(
                        "Waiting for application credential secret"
                    )
                )
                return
            config = self._provider_config(dynamic, static, credential)
            self.provider.set_provider(config)
        except vendor_data.VendorDataError as exc:
            logger.warning("Invalid vendor-data configuration: %s", exc)
            self._set_status(ops.BlockedStatus(str(exc)))
            return
        except ops.ModelError as exc:
            logger.warning("Unable to read Juju secret: %s", exc)
            self._set_status(ops.WaitingStatus("Waiting for Juju secret"))
            return

        self._set_status(
            ops.ActiveStatus("Vendor data disabled")
            if dynamic is None and static is None
            else ops.ActiveStatus("")
        )

    def _ca_relations(self) -> list[ops.Relation]:
        return list(self.model.relations.get(CA_CERT_RELATION) or [])

    def _sync_ca(self) -> None:
        """Publish or withdraw the dynamic CA on send-ca-cert relations.

        The CA is distributed through the existing certificate_transfer
        mechanism so it lands in the shared trust bundle consumed by Nova
        and compute.  Clearing dynamic-ca withdraws only this relation's
        contribution, per the spec's withdrawal rule.  An invalid bundle is
        never distributed.
        """
        ca_bundle = str(self.config.get("dynamic-ca") or "")
        if ca_bundle:
            fingerprints = vendor_data.certificate_fingerprints(ca_bundle)
            if not fingerprints:
                logger.warning(
                    "Not distributing dynamic-ca: no valid certificate"
                )
                return
        for relation in self._ca_relations():
            try:
                if ca_bundle:
                    self.transfer.set_certificate(
                        certificate="",
                        ca=ca_bundle,
                        chain=[],
                        relation_id=relation.id,
                    )
                else:
                    self.transfer.remove_certificate(relation_id=relation.id)
            except (ops.ModelError, RuntimeError) as exc:
                logger.warning(
                    "Unable to update CA on relation %s: %s",
                    relation.id,
                    exc,
                )

    def _credential(
        self,
    ) -> Optional[vendor_data.VendorDataCredential]:
        secret_id = str(self.config.get(CREDENTIAL_SECRET_ID_KEY) or "")
        if not secret_id:
            return None
        secret = self.model.get_secret(id=secret_id)
        credential = vendor_data_relation.read_credential(secret)
        self._share_credential(credential)
        return credential

    def _share_credential(
        self, credential: vendor_data.VendorDataCredential
    ) -> None:
        try:
            owned = self.model.get_secret(label=CREDENTIAL_SECRET_LABEL)
        except ops.SecretNotFoundError:
            owned = self.app.add_secret(
                credential.as_dict(), label=CREDENTIAL_SECRET_LABEL
            )
        else:
            try:
                current = owned.get_content(refresh=True)
            except ops.ModelError:
                current = None
            if current != credential.as_dict():
                owned.set_content(credential.as_dict())
        for relation in self._relations():
            try:
                owned.grant(relation)
            except ops.ModelError:
                logger.warning(
                    "Unable to grant vendor-data credential on relation %s",
                    relation.id,
                )
        self._owned_secret_id = owned.id

    def _dynamic(
        self,
        credential: Optional[vendor_data.VendorDataCredential],
    ) -> Optional[Dict[str, Any]]:
        raw_targets = str(self.config.get("dynamic-targets") or "")
        if not raw_targets:
            return None
        try:
            targets = json.loads(raw_targets)
        except ValueError as exc:
            raise vendor_data.VendorDataValidationError(
                f"dynamic-targets is not valid JSON: {exc}"
            ) from exc
        if not isinstance(targets, dict):
            raise vendor_data.VendorDataValidationError(
                "dynamic-targets must be a JSON object"
            )
        dynamic: Dict[str, Any] = {
            "targets": targets,
            "connect_timeout": int(
                self.config.get("dynamic-connect-timeout") or 5
            ),
            "read_timeout": int(self.config.get("dynamic-read-timeout") or 5),
            "failure_fatal": bool(self.config.get("dynamic-failure-fatal")),
        }
        ca_bundle = str(self.config.get("dynamic-ca") or "")
        if ca_bundle:
            fingerprints = sorted(
                vendor_data.certificate_fingerprints(ca_bundle)
            )
            if not fingerprints:
                raise vendor_data.VendorDataValidationError(
                    "dynamic-ca does not contain a valid certificate"
                )
            dynamic["ca_fingerprints"] = fingerprints
        secret_id = getattr(self, "_owned_secret_id", None)
        if credential is not None and secret_id:
            dynamic["credential_secret_id"] = secret_id
        return dynamic

    def _static(self) -> Optional[Dict[str, str]]:
        raw = str(self.config.get("static-json") or "")
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise vendor_data.VendorDataValidationError(
                f"static-json is not valid JSON: {exc}"
            ) from exc
        if not isinstance(data, dict):
            raise vendor_data.VendorDataValidationError(
                "static-json must be a JSON object"
            )
        return {
            "encoding": vendor_data.STATIC_ENCODING,
            "data": vendor_data.serialize_static(data),
        }

    def _provider_config(
        self,
        dynamic: Optional[Dict[str, Any]],
        static: Optional[Dict[str, str]],
        credential: Optional[vendor_data.VendorDataCredential],
    ) -> Dict[str, Any]:
        # The charmlib requires a credential reference whenever dynamic data
        # is configured; without it the complete desired state is invalid.
        if dynamic is not None and credential is None:
            raise ops.ModelError(
                "application credential secret is not configured"
            )
        revision_payload = {
            "dynamic": dynamic,
            "static": static,
            "credential": (
                credential.as_dict() if credential is not None else None
            ),
        }
        revision = hashlib.sha256(
            json.dumps(
                revision_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
            ).encode("utf-8")
        ).hexdigest()
        return {
            "version": vendor_data.PROVIDER_VERSION,
            "revision": revision,
            "dynamic": dynamic,
            "static": static,
        }


if __name__ == "__main__":
    ops.main(SunbeamVendorDataCharm)
