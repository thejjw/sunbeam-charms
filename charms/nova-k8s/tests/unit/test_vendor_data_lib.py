# Copyright 2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Unit tests for the openstack_vendor_data charmlib."""

import base64
import gzip
import hashlib
import io
import json
import ssl
import unittest
from unittest import (
    mock,
)

from charms.openstack_vendor_data.v0 import (
    vendor_data,
)


def _static_payload(value):
    return vendor_data.serialize_static(value)


def _config(**overrides):
    config = {
        "version": 1,
        "revision": "provider-7",
        "dynamic": {
            "targets": {
                "cloud-init": "https://provisioning.example.net/vendordata"
            },
            "credential_secret_id": "secret:provider-example",
        },
        "static": None,
    }
    config.update(overrides)
    return config


class TestStaticCodec(unittest.TestCase):
    """Tests for TestStaticCodec."""

    def test_round_trip(self):
        """Test round trip."""
        value = {"a": 1, "nested": {"z": [True, None]}}
        encoded = _static_payload(value)
        self.assertEqual(vendor_data.deserialize_static(encoded), value)

    def test_serialization_is_deterministic(self):
        """Test serialization is deterministic."""
        value = {"b": 2, "a": 1}
        self.assertEqual(
            _static_payload(value), _static_payload({"a": 1, "b": 2})
        )

    def test_rejects_invalid_base64(self):
        """Test rejects invalid base64."""
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.deserialize_static("not base64!")

    def test_rejects_invalid_gzip(self):
        """Test rejects invalid gzip."""
        encoded = base64.b64encode(b"not gzip").decode()
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.deserialize_static(encoded)

    def test_rejects_non_object(self):
        """Test rejects non object."""
        encoded = _static_payload({"ok": True})
        raw = gzip.decompress(base64.b64decode(encoded))
        self.assertIsInstance(raw, bytes)
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as stream:
            stream.write(b"[1, 2, 3]")
        encoded_list = base64.b64encode(buffer.getvalue()).decode()
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.deserialize_static(encoded_list)

    def test_rejects_trailing_data(self):
        """Test rejects trailing data."""
        buffer = io.BytesIO()
        with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as stream:
            stream.write(b'{"a": 1}')
        encoded = base64.b64encode(buffer.getvalue() + b"junk").decode()
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.deserialize_static(encoded)

    def test_rejects_oversized_decompressed_payload(self):
        """Test rejects oversized decompressed payload."""
        value = {"a": "x" * (vendor_data.MAX_STATIC_BYTES + 1)}
        with self.assertRaises(vendor_data.VendorDataLimitError):
            vendor_data.serialize_static(value)

    def test_accepts_exact_decompressed_boundary(self):
        """Test accepts exact decompressed boundary."""
        value = {"a": "x" * (vendor_data.MAX_STATIC_BYTES - 8)}
        encoded = vendor_data.serialize_static(value)
        self.assertEqual(vendor_data.deserialize_static(encoded), value)
        self.assertEqual(
            len(gzip.decompress(base64.b64decode(encoded))),
            vendor_data.MAX_STATIC_BYTES,
        )


class TestValidateVendorData(unittest.TestCase):
    """Tests for TestValidateVendorData."""

    def test_defaults_applied(self):
        """Test defaults applied."""
        normalised = vendor_data.validate_vendor_data(_config())
        dynamic = normalised["dynamic"]
        self.assertEqual(dynamic["connect_timeout"], 5)
        self.assertEqual(dynamic["read_timeout"], 5)
        self.assertFalse(dynamic["failure_fatal"])

    def test_unknown_optional_fields_ignored(self):
        """Test unknown optional fields ignored."""
        config = _config(unknown="value")
        config["dynamic"]["unknown"] = "value"
        normalised = vendor_data.validate_vendor_data(config)
        self.assertNotIn("unknown", normalised)
        self.assertNotIn("unknown", normalised["dynamic"])

    def test_rejects_unsupported_version(self):
        """Test rejects unsupported version."""
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(_config(version=2))

    def test_rejects_missing_revision(self):
        """Test rejects missing revision."""
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(_config(revision=""))

    def test_rejects_missing_dynamic_key(self):
        """Test rejects missing dynamic key."""
        config = _config()
        del config["dynamic"]
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_dynamic_null_is_allowed(self):
        """Test dynamic null is allowed."""
        normalised = vendor_data.validate_vendor_data(_config(dynamic=None))
        self.assertIsNone(normalised["dynamic"])

    def test_static_null_is_allowed(self):
        """Test static null is allowed."""
        normalised = vendor_data.validate_vendor_data(_config(static=None))
        self.assertIsNone(normalised["static"])

    def test_rejects_empty_targets(self):
        """Test rejects empty targets."""
        config = _config()
        config["dynamic"]["targets"] = {}
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_reserved_static_target(self):
        """Test rejects reserved static target."""
        config = _config()
        config["dynamic"]["targets"] = {"static": "https://example.net/v"}
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_invalid_target_name(self):
        """Test rejects invalid target name."""
        config = _config()
        config["dynamic"]["targets"] = {"_bad": "https://example.net/v"}
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_non_https_target(self):
        """Test rejects non https target."""
        config = _config()
        config["dynamic"]["targets"] = {"a": "http://example.net/v"}
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_embedded_credentials_or_comma(self):
        """Test rejects embedded credentials or comma."""
        for url in (
            "https://user:pass@example.net/v",
            "https://a,b.example.net/v",
        ):
            config = _config()
            config["dynamic"]["targets"] = {"a": url}
            with self.assertRaises(vendor_data.VendorDataValidationError):
                vendor_data.validate_vendor_data(config)

    def test_rejects_bad_secret_reference(self):
        """Test rejects bad secret reference."""
        config = _config()
        config["dynamic"]["credential_secret_id"] = "provider-example"
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_connect_timeout_below_minimum(self):
        """Test rejects connect timeout below minimum."""
        config = _config()
        config["dynamic"]["connect_timeout"] = 2
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_non_positive_read_timeout(self):
        """Test rejects non positive read timeout."""
        config = _config()
        config["dynamic"]["read_timeout"] = 0
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_non_boolean_failure_fatal(self):
        """Test rejects non boolean failure fatal."""
        config = _config()
        config["dynamic"]["failure_fatal"] = "true"
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_ca_fingerprints_must_be_sha256_hex(self):
        """Test ca fingerprints must be sha256 hex."""
        config = _config()
        config["dynamic"]["ca_fingerprints"] = ["abc"]
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_ca_fingerprints_accepted(self):
        """Test ca fingerprints accepted."""
        fingerprint = "a" * 64
        config = _config()
        config["dynamic"]["ca_fingerprints"] = [fingerprint]
        normalised = vendor_data.validate_vendor_data(config)
        self.assertEqual(
            normalised["dynamic"]["ca_fingerprints"], [fingerprint]
        )

    def test_rejects_duplicate_ca_fingerprints(self):
        """Test rejects duplicate ca fingerprints."""
        fingerprint = "a" * 64
        config = _config()
        config["dynamic"]["ca_fingerprints"] = [fingerprint, fingerprint]
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_unsupported_static_encoding(self):
        """Test rejects unsupported static encoding."""
        config = _config(
            static={"encoding": "base64", "data": _static_payload({"a": 1})}
        )
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)

    def test_rejects_invalid_static_data(self):
        """Test rejects invalid static data."""
        config = _config(static={"encoding": "gzip+base64", "data": "bad!"})
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.validate_vendor_data(config)


class TestSerializedSize(unittest.TestCase):
    """Tests for TestSerializedSize."""

    def test_rejects_oversized_encoded_value(self):
        """Test rejects oversized encoded value."""
        config = _config(revision="x" * vendor_data.MAX_ENCODED_BYTES)
        with self.assertRaises(vendor_data.VendorDataLimitError):
            vendor_data.serialize_vendor_data(config)

    def test_deserialize_enforces_encoded_limit(self):
        """Test deserialize enforces encoded limit."""
        payload = " " * (vendor_data.MAX_ENCODED_BYTES + 1)
        with self.assertRaises(vendor_data.VendorDataLimitError):
            vendor_data.deserialize_vendor_data(payload)

    def test_deserialize_rejects_invalid_json(self):
        """Test deserialize rejects invalid json."""
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.deserialize_vendor_data("{not json")

    def test_accepts_exact_encoded_boundary(self):
        """Test accepts exact encoded boundary."""
        base = json.dumps(_config(), sort_keys=True, separators=(",", ":"))
        overhead = len(', "pad": ""}') - 1
        padding = "x" * (vendor_data.MAX_ENCODED_BYTES - len(base) - overhead)
        payload = base[:-1] + ', "pad": "' + padding + '"}'
        self.assertEqual(
            len(payload.encode("utf-8")), vendor_data.MAX_ENCODED_BYTES
        )
        self.assertEqual(
            vendor_data.deserialize_vendor_data(payload)["revision"],
            "provider-7",
        )
        with self.assertRaises(vendor_data.VendorDataLimitError):
            vendor_data.deserialize_vendor_data(payload + " ")


class TestCredential(unittest.TestCase):
    """Tests for TestCredential."""

    def _secret(self, content):
        secret = mock.MagicMock()
        secret.get_content.return_value = content
        return secret

    def test_read_credential(self):
        """Test read credential."""
        secret = self._secret(
            {
                "application-credential-id": "id-1",
                "application-credential-secret": "secret-1",
            }
        )
        credential = vendor_data.read_credential(secret)
        self.assertEqual(credential.credential_id, "id-1")
        self.assertEqual(credential.credential_secret, "secret-1")
        self.assertNotIn("secret-1", repr(credential))

    def test_missing_key_raises(self):
        """Test missing key raises."""
        secret = self._secret({"application-credential-id": "id-1"})
        with self.assertRaises(vendor_data.VendorDataValidationError):
            vendor_data.read_credential(secret)


if __name__ == "__main__":
    unittest.main()


_CERT = """-----BEGIN CERTIFICATE-----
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


class TestCertificateFingerprints(unittest.TestCase):
    """Tests for TestCertificateFingerprints."""

    def test_bundle_has_fingerprints(self):
        """Test bundle has fingerprints."""
        expected = hashlib.sha256(ssl.PEM_cert_to_DER_cert(_CERT)).hexdigest()
        self.assertTrue(vendor_data.bundle_has_fingerprints(_CERT, [expected]))
        self.assertFalse(
            vendor_data.bundle_has_fingerprints(_CERT, ["0" * 64])
        )
        self.assertTrue(vendor_data.bundle_has_fingerprints("", []))
