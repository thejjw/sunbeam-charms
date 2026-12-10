# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the vendor-data adapter charm."""

import hashlib
import json

import charm
import yaml
from charms.openstack_vendor_data.v0 import (
    vendor_data,
)
from ops.testing import (
    Harness,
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

FINGERPRINT = hashlib.sha256(
    __import__("ssl").PEM_cert_to_DER_cert(CERT)
).hexdigest()

META = yaml.safe_dump(
    {
        "name": "sunbeam-vendor-data",
        "provides": {
            "vendor-data": {"interface": "openstack_vendor_data"},
            "send-ca-cert": {"interface": "certificate_transfer"},
        },
    }
)
CONFIG = yaml.safe_dump(
    {
        "options": {
            "dynamic-targets": {"type": "string", "default": ""},
            "dynamic-connect-timeout": {"type": "int", "default": 5},
            "dynamic-read-timeout": {"type": "int", "default": 5},
            "dynamic-failure-fatal": {"type": "boolean", "default": False},
            "dynamic-ca": {"type": "string", "default": ""},
            "static-json": {"type": "string", "default": ""},
            "credential-secret-id": {"type": "string", "default": ""},
        }
    }
)


def _harness() -> tuple[Harness, int]:
    harness = Harness(charm.SunbeamVendorDataCharm, meta=META, config=CONFIG)
    harness.set_leader(True)
    rel_id = harness.add_relation("vendor-data", "nova-k8s")
    harness.begin()
    return harness, rel_id


def _provider(harness: Harness, rel_id: int) -> dict:
    data = harness.get_relation_data(rel_id, harness.charm.app.name)
    return json.loads(data["provider"])


def test_static_vendor_data():
    """Test static vendor data."""
    harness, rel_id = _harness()
    harness.update_config({"static-json": '{"hello": "world"}'})
    provider = _provider(harness, rel_id)
    assert provider["dynamic"] is None
    assert vendor_data.deserialize_static(provider["static"]["data"]) == {
        "hello": "world"
    }
    assert harness.charm.unit.status.name == "active"


def test_dynamic_vendor_data():
    """Test dynamic vendor data."""
    harness, rel_id = _harness()
    secret_id = harness.add_model_secret(
        harness.charm.app.name,
        {
            "application-credential-id": "cred-id",
            "application-credential-secret": "cred-secret",
        },
    )
    harness.update_config(
        {
            "credential-secret-id": secret_id,
            "dynamic-targets": '{"cloud-init": "https://example.net/vd"}',
            "dynamic-connect-timeout": 7,
            "dynamic-read-timeout": 9,
            "dynamic-failure-fatal": True,
            "dynamic-ca": CERT,
        }
    )
    provider = _provider(harness, rel_id)
    dynamic = provider["dynamic"]
    assert dynamic["connect_timeout"] == 7
    assert dynamic["read_timeout"] == 9
    assert dynamic["failure_fatal"] is True
    assert dynamic["ca_fingerprints"] == [FINGERPRINT]
    assert dynamic["credential_secret_id"].startswith("secret:")


def test_dynamic_waits_for_credential():
    """Test dynamic waits for credential."""
    harness, _ = _harness()
    harness.update_config(
        {"dynamic-targets": '{"cloud-init": "https://example.net/vd"}'}
    )
    assert harness.charm.unit.status.name == "waiting"


def test_invalid_targets_blocked():
    """Test invalid targets blocked."""
    harness, _ = _harness()
    harness.update_config({"dynamic-targets": "not json"})
    assert harness.charm.unit.status.name == "blocked"


def test_ca_published_on_send_ca_cert():
    """Test ca published on send ca cert."""
    harness, rel_id = _harness()
    ca_rel = harness.add_relation("send-ca-cert", "consumer")
    secret_id = harness.add_model_secret(
        harness.charm.app.name,
        {
            "application-credential-id": "cred-id",
            "application-credential-secret": "cred-secret",
        },
    )
    harness.update_config(
        {
            "credential-secret-id": secret_id,
            "dynamic-targets": '{"cloud-init": "https://example.net/vd"}',
            "dynamic-ca": CERT,
        }
    )
    data = harness.get_relation_data(ca_rel, harness.charm.unit.name)
    assert data["ca"] == CERT


def test_ca_withdrawn_when_cleared():
    """Test ca withdrawn when cleared."""
    harness, rel_id = _harness()
    ca_rel = harness.add_relation("send-ca-cert", "consumer")
    harness.update_config({"dynamic-ca": CERT})
    data = harness.get_relation_data(ca_rel, harness.charm.unit.name)
    assert data["ca"] == CERT

    harness.update_config({"dynamic-ca": ""})
    data = harness.get_relation_data(ca_rel, harness.charm.unit.name)
    assert "ca" not in data
    assert "certificate" not in data


def test_invalid_ca_not_distributed():
    """Test invalid ca not distributed."""
    harness, _ = _harness()
    ca_rel = harness.add_relation("send-ca-cert", "consumer")
    harness.update_config({"dynamic-ca": "not a pem"})
    data = harness.get_relation_data(ca_rel, harness.charm.unit.name)
    assert "ca" not in data
