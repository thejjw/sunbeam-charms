# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the vendor-data fixture charm."""

from types import (
    SimpleNamespace,
)
from unittest import (
    mock,
)

import charm
import yaml
from ops.testing import (
    Harness,
)

META = yaml.safe_dump(
    {
        "name": "vendor-data-fixture",
        "provides": {"send-ca-cert": {"interface": "certificate_transfer"}},
    }
)
ACTIONS = yaml.safe_dump({"get-ca": {"description": "Return the CA."}})
CONFIG = yaml.safe_dump(
    {
        "options": {
            "port": {"type": "int", "default": 8443},
            "external-hostname": {"type": "string", "default": ""},
            "keystone-auth-url": {"type": "string", "default": ""},
            "project-payloads": {"type": "string", "default": "{}"},
            "instance-payloads": {"type": "string", "default": "{}"},
            "delay-seconds": {"type": "int", "default": 0},
            "delay-targets": {"type": "string", "default": ""},
            "invalid-targets": {"type": "string", "default": ""},
            "ca-validity-days": {"type": "int", "default": 365},
        }
    }
)


def _harness() -> Harness:
    harness = Harness(
        charm.VendorDataFixtureCharm,
        meta=META,
        actions=ACTIONS,
        config=CONFIG,
    )
    harness.begin()
    return harness


def test_sans_include_host_and_unit_address():
    """Test sans include host and unit address."""
    fake = SimpleNamespace(
        unit=SimpleNamespace(public_address="192.168.1.201")
    )
    assert charm.VendorDataFixtureCharm._sans(
        fake, {"host": "fixture.local"}
    ) == ["DNS:fixture.local", "IP:192.168.1.201"]


def test_configures_fixture(tmp_path):
    """Test configures fixture."""
    harness = _harness()
    with (
        mock.patch.object(charm, "FIXTURE_DIR", tmp_path),
        mock.patch.object(
            charm.VendorDataFixtureCharm, "_ensure_certificates"
        ) as ensure,
        mock.patch.object(
            charm.VendorDataFixtureCharm, "_write_config"
        ) as write,
        mock.patch.object(charm.VendorDataFixtureCharm, "_install_server"),
        mock.patch.object(charm.VendorDataFixtureCharm, "_install_service"),
        mock.patch.object(charm.VendorDataFixtureCharm, "_update_transfer"),
        mock.patch.object(charm.VendorDataFixtureCharm, "_set_status"),
    ):
        harness.update_config(
            {
                "external-hostname": "fixture.local",
                "project-payloads": '{"cloud-init": {"p1": "#cloud-config"}}',
                "delay-targets": "cloud-init, inventory",
                "invalid-targets": "inventory",
            }
        )
    config = ensure.call_args.args[0]
    assert config["host"] == "fixture.local"
    assert config["project_payloads"] == {
        "cloud-init": {"p1": "#cloud-config"}
    }
    assert config["delay_targets"] == ["cloud-init", "inventory"]
    assert config["invalid_targets"] == ["inventory"]
    write.assert_called_once()


def test_get_ca_action_returns_ca(tmp_path):
    """Test get ca action returns ca."""
    harness = _harness()
    ca_file = tmp_path / "ca.pem"
    ca_file.write_text("CA-PEM", encoding="utf-8")
    with mock.patch.object(charm, "CA_PATH", ca_file):
        output = harness.run_action("get-ca")
    assert output.results["ca"] == "CA-PEM"
