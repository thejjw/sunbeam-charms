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

"""Unit tests for the Nova vendor-data configuration template."""

from pathlib import (
    Path,
)

import jinja2

TEMPLATES = Path(__file__).resolve().parents[2] / "src/templates"


def _render(vendordata):
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES)),
        keep_trailing_newline=True,
    )
    template = env.get_template("parts/section-vendordata")
    return template.render(
        vendordata=vendordata, options={"region": "RegionOne"}
    )


def _dynamic():
    return {
        "enabled": True,
        "providers": "StaticJSON, DynamicJSON",
        "dynamic_enabled": True,
        "static_enabled": False,
        "dynamic_targets": "cloud-init@https://example.net/vendordata",
        "connect_timeout": 5,
        "read_timeout": 5,
        "failure_fatal": False,
        "ssl_certfile": "/usr/local/share/ca-certificates/ca-bundle.pem",
        "auth_url": "https://keystone.internal/v3",
        "application_credential_id": "credential-id",
        "application_credential_secret": "credential-secret",
    }


def test_dynamic_renders_static_path():
    """Dynamic-only still enables StaticJSON with the local file path."""
    output = _render(_dynamic())
    assert "vendordata_providers = StaticJSON, DynamicJSON" in output
    assert "vendordata_jsonfile_path = /etc/nova/vendor_data.json" in output
    assert (
        "vendordata_dynamic_ssl_certfile = "
        "/usr/local/share/ca-certificates/ca-bundle.pem" in output
    )
    assert "vendordata_dynamic_failure_fatal = false" in output
    assert "auth_type = v3applicationcredential" in output
    assert "region_name = RegionOne" in output


def test_dynamic_custom_policy():
    """Custom timeouts and fatal failures are rendered."""
    context = _dynamic()
    context["connect_timeout"] = 7
    context["read_timeout"] = 9
    context["failure_fatal"] = True
    output = _render(context)
    assert "vendordata_dynamic_connect_timeout = 7" in output
    assert "vendordata_dynamic_read_timeout = 9" in output
    assert "vendordata_dynamic_failure_fatal = true" in output


def test_static_only():
    """Static-only configuration omits dynamic options and auth."""
    output = _render(
        {
            "enabled": True,
            "providers": "StaticJSON",
            "dynamic_enabled": False,
            "static_enabled": True,
            "dynamic_targets": "",
            "connect_timeout": 0,
            "read_timeout": 0,
            "failure_fatal": False,
            "ssl_certfile": "",
            "auth_url": "",
            "application_credential_id": "",
            "application_credential_secret": "",
        }
    )
    assert "vendordata_providers = StaticJSON" in output
    assert "vendordata_jsonfile_path = /etc/nova/vendor_data.json" in output
    assert "vendordata_dynamic_targets" not in output
    assert "[vendordata_dynamic_auth]" not in output


def test_disabled_renders_nothing():
    """A disabled configuration renders no vendor-data options."""
    output = _render({"enabled": False})
    assert output.strip() == ""
