# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the openstack-hypervisor vendor-data staging logic."""

import hashlib
import json
import ssl
import types
import unittest
from pathlib import (
    Path,
)
from unittest import (
    mock,
)

import charm as hypervisor_charm
import ops
from charms.openstack_vendor_data.v0 import (
    vendor_data,
)

CERT = """-----BEGIN CERTIFICATE-----
MIICqjCCAZKgAwIBAgIUAdVcpjzb0WPMjNZdmJVP0/l+nLMwDQYJKoZIhvcNAQEL
BQAwDzENMAsGA1UEAwwEdGVzdDAeFw0yMDAxMDEwMDAwMDBaFw0zMDAxMDEwMDAw
MDBaMA8xDTALBgNVBAMMBHRlc3QwggEiMA0GCSqGSIb3DQEBAQUAA4IBDwAwggEK
AoIBAQDV3t8pyHYmQjUedIKYfOMpe6LCDtl4bvT3G0fXcMkfJaW7e6mDHO660KXS
xzaaHxUi18D6roydX/i0KekNP8Dfs6jfFaVKNN+qIdczfmpQxtFDYZwaxulzClOB
7P2AeBNDDTyE+BopnJrHi3HGLG5kWxymLpax9CFUPJg9c0j0lHF5nCe/lGeV/eA9
6IHBOB87mBsCxb2KBifLhrfxLrBjUH+tZKqRBdTOf+naHpjCtOi/BPCUFDO3S/uc
ESgLNHbtwV3idP+PTMmpM1rivEf5WPp+O0rY+K2GywYk6y+I6M/AxXK7JvS1mSph
r8bo1wtDryrbnMRUJ0kgQdlemDrhAgMBAAEwDQYJKoZIhvcNAQELBQADggEBAJ96
mF7H24BgAWl0aILVrNx9OqDHISuMgub/zZJdCJFJuoEI2bLK4uVNGbQ/g2lB0VtI
9n/0ZEdLUSMoyvhn5kE+u4NVcQg404nOMOqPb8BIfHtCaSKLxsO6RHpVxf5c2vsQ
Z7H0Fj+WFhPs6L24B+i/L6aD3qDvgNqtus1A2HEAdBKpXj3O2l4VMifbrmmh0K8i
UV5muXmNW7SsaTsm99IvhnjXJRxSdugs7RO1ZufjbQ2/5Ti1Ggu/8w579tkzfFs6
HPlaNKYzcf4bwAvU+KUF2mTNLX+H+CmswJo3NY/zHFYzwNnlCYV3fee6f95VNAPs
JfLpDWv2AZvRoZ+aSYE=
-----END CERTIFICATE-----
"""

FINGERPRINT = hashlib.sha256(ssl.PEM_cert_to_DER_cert(CERT)).hexdigest()


def _ns(**kwargs):
    return types.SimpleNamespace(**kwargs)


def _dynamic_config(revision="r2", fingerprints=None):
    return {
        "version": 1,
        "revision": revision,
        "dynamic": {
            "targets": {"cloud-init": "https://example.net/vendordata"},
            "credential_secret_id": "secret:nova-owned",
            "connect_timeout": 5,
            "read_timeout": 5,
            "failure_fatal": False,
            "ca_fingerprints": (
                [FINGERPRINT] if fingerprints is None else fingerprints
            ),
        },
        "static": None,
    }


def _static_config(revision="r3"):
    return {
        "version": 1,
        "revision": revision,
        "dynamic": None,
        "static": {
            "encoding": "gzip+base64",
            "data": vendor_data.serialize_static({"hello": "world"}),
        },
    }


class VendorDataStageTestCase(unittest.TestCase):
    """Base stub for staging tests (module paths redirected to tmp)."""

    def setUp(self):
        """Set up the test case."""
        self.tmp = Path(self.id().replace(".", "_").replace("/", "_"))
        self.tmp.mkdir(exist_ok=True)
        stage = self.tmp / "vendor-data"
        self.input_path = stage / "input.json"
        self.credential_path = stage / "credential.json"
        self.applied_path = stage / "applied-revision"
        self.digest_path = stage / "applied-digest"
        patches = {
            "VENDOR_DATA_STAGE_DIR": stage,
            "VENDOR_DATA_INPUT": self.input_path,
            "VENDOR_DATA_CREDENTIAL": self.credential_path,
            "VENDOR_DATA_APPLIED": self.applied_path,
            "VENDOR_DATA_APPLIED_DIGEST": self.digest_path,
        }
        for name, value in patches.items():
            patcher = mock.patch.object(
                hypervisor_charm, name, value, create=True
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        self.charm = hypervisor_charm.HypervisorOperatorCharm.__new__(
            hypervisor_charm.HypervisorOperatorCharm
        )
        self.charm._vendor_data_disabled = False
        self.charm.vendor_data_status = mock.MagicMock()
        self.addCleanup(self._cleanup_files)

    def _cleanup_files(self):
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def _contexts(self, payload=None, ca_bundle=""):
        return _ns(
            nova_service=_ns(vendor_data=payload),
            receive_ca_cert=_ns(ca_bundle=ca_bundle),
        )

    def _stage(self, contexts, model=None):
        if model is None:
            return hypervisor_charm.HypervisorOperatorCharm._stage_vendor_data(
                self.charm, contexts
            )
        with mock.patch.object(
            hypervisor_charm.HypervisorOperatorCharm,
            "model",
            new_callable=mock.PropertyMock,
            return_value=model,
        ):
            return hypervisor_charm.HypervisorOperatorCharm._stage_vendor_data(
                self.charm, contexts
            )


class TestStageVendorData(VendorDataStageTestCase):
    """Tests for TestStageVendorData."""

    def test_no_payload_disables(self):
        """Test no payload disables."""
        result = self._stage(self._contexts(payload=None))
        self.assertEqual(result, "")
        self.assertFalse(self.input_path.exists())
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "unknown",
        )

    def test_invalid_payload_blocks_and_preserves(self):
        """Test invalid payload blocks and preserves."""
        self.input_path.parent.mkdir(parents=True, exist_ok=True)
        self.input_path.write_text("staged")
        result = self._stage(self._contexts(payload="{not json"))
        self.assertIsNone(result)
        # Previous staged input is untouched on validation failure.
        self.assertEqual(self.input_path.read_text(), "staged")
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "blocked",
        )

    def test_disabled_payload_clears_stage(self):
        """Test disabled payload clears stage."""
        self.input_path.parent.mkdir(parents=True, exist_ok=True)
        self.input_path.write_text("staged")
        payload = json.dumps(
            {"version": 1, "revision": "r9", "dynamic": None, "static": None}
        )
        result = self._stage(self._contexts(payload=payload))
        self.assertEqual(result, "")
        self.assertFalse(self.input_path.exists())
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "active",
        )

    def test_static_only_stages_input(self):
        """Test static only stages input."""
        payload = json.dumps(_static_config())
        result = self._stage(self._contexts(payload=payload))
        self.assertEqual(result, "r3")
        staged = json.loads(self.input_path.read_text())
        self.assertEqual(staged["revision"], "r3")
        self.assertFalse(self.credential_path.exists())
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "waiting",
        )

    def test_dynamic_waits_for_ca(self):
        """Test dynamic waits for ca."""
        payload = json.dumps(_dynamic_config(fingerprints=["0" * 64]))
        result = self._stage(self._contexts(payload=payload, ca_bundle=CERT))
        self.assertIsNone(result)
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "waiting",
        )

    def test_dynamic_waits_for_credential(self):
        """Test dynamic waits for credential."""
        payload = json.dumps(_dynamic_config())
        model = _ns(
            get_secret=mock.MagicMock(
                side_effect=ops.model.ModelError("not granted yet")
            )
        )
        result = self._stage(
            self._contexts(payload=payload, ca_bundle=CERT), model=model
        )
        self.assertIsNone(result)
        self.assertEqual(
            self.charm.vendor_data_status.set.call_args[0][0].name,
            "waiting",
        )

    def test_dynamic_stages_input_and_credential(self):
        """Test dynamic stages input and credential."""
        payload = json.dumps(_dynamic_config())
        secret = mock.MagicMock()
        secret.get_content.return_value = {
            "application-credential-id": "cred-id",
            "application-credential-secret": "cred-secret",
        }
        model = _ns(get_secret=mock.MagicMock(return_value=secret))
        result = self._stage(
            self._contexts(payload=payload, ca_bundle=CERT), model=model
        )
        self.assertEqual(result, "r2")
        staged = json.loads(self.input_path.read_text())
        self.assertEqual(staged["revision"], "r2")
        credential = json.loads(self.credential_path.read_text())
        self.assertEqual(
            credential,
            {
                "application-credential-id": "cred-id",
                "application-credential-secret": "cred-secret",
            },
        )
        self.assertEqual(self.input_path.stat().st_mode & 0o777, 0o600)

    def test_goneaway_disables(self):
        """Test goneaway disables."""
        self.charm._vendor_data_disabled = True
        result = self._stage(
            self._contexts(payload=json.dumps(_static_config()))
        )
        self.assertEqual(result, "")
        self.assertFalse(self.input_path.exists())


class TestAppliedDigest(VendorDataStageTestCase):
    """Tests for TestAppliedDigest."""

    def test_revision_applied_matches_digest(self):
        """Test revision applied matches digest."""
        self.input_path.parent.mkdir(parents=True, exist_ok=True)
        self.input_path.write_text("input")
        self.credential_path.write_text("credential")
        digest = hypervisor_charm.HypervisorOperatorCharm._staged_digest(
            self.charm
        )
        self.applied_path.write_text("r1")
        self.digest_path.write_text(digest)

        self.assertTrue(
            hypervisor_charm.HypervisorOperatorCharm._is_revision_applied(
                self.charm, "r1"
            )
        )

        self.input_path.write_text("changed")
        self.assertFalse(
            hypervisor_charm.HypervisorOperatorCharm._is_revision_applied(
                self.charm, "r1"
            )
        )

    def test_missing_markers_not_applied(self):
        """Test missing markers not applied."""
        self.assertFalse(
            hypervisor_charm.HypervisorOperatorCharm._is_revision_applied(
                self.charm, "r1"
            )
        )


if __name__ == "__main__":
    unittest.main()
