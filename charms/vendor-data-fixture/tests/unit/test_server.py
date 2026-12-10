# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Unit tests for the fixture HTTPS server."""

import json
import urllib.error
from unittest import (
    mock,
)

import vendor_data_fixture_server as fixture


def test_resolve_instance_payload_takes_precedence():
    """Test resolve instance payload takes precedence."""
    config = {
        "project_payloads": {"inventory": {"p1": {"value": "project"}}},
        "instance_payloads": {"inventory": {"i1": {"value": "instance"}}},
    }
    assert fixture.resolve_payload(config, "inventory", "p1", "i1") == {
        "value": "instance"
    }
    assert fixture.resolve_payload(config, "inventory", "p1", "i2") == {
        "value": "project"
    }
    assert fixture.resolve_payload(config, "inventory", "p2", None) is None


def test_resolve_cloud_init_payload_is_returned_verbatim():
    """Test resolve cloud init payload is returned verbatim."""
    config = {"project_payloads": {"cloud-init": {"p1": "#cloud-config\n"}}}
    assert (
        fixture.resolve_payload(config, "cloud-init", "p1", None)
        == "#cloud-config\n"
    )


@mock.patch("urllib.request.urlopen")
def test_validate_token_returns_project(mock_urlopen):
    """Test validate token returns project."""
    response = mock.MagicMock()
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(
        {"token": {"project": {"id": "p1"}}}
    ).encode()
    mock_urlopen.return_value = response

    assert fixture.validate_token("https://keystone/v3", "token") == "p1"


@mock.patch("urllib.request.urlopen")
def test_validate_token_rejects_invalid(mock_urlopen):
    """Test validate token rejects invalid."""
    mock_urlopen.side_effect = urllib.error.URLError("nope")
    assert fixture.validate_token("https://keystone/v3", "token") is None


def test_validate_token_without_credentials():
    """Test validate token without credentials."""
    assert fixture.validate_token("", "token") is None
    assert fixture.validate_token("https://keystone/v3", "") is None
