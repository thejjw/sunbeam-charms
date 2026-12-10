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

"""Unit tests for the nova-k8s vendor-data handler and reconcile logic."""

import json
import types
import unittest
from unittest import (
    mock,
)

import charm as nova_charm
import ops
from charms.openstack_vendor_data.v0 import (
    vendor_data,
)


def _ns(**kwargs):
    return types.SimpleNamespace(**kwargs)


def _dynamic_provider(revision="rev-1"):
    return {
        "version": 1,
        "revision": revision,
        "dynamic": {
            "targets": {"cloud-init": "https://example.net/vd"},
            "credential_secret_id": "secret:adapter-owned",
            "connect_timeout": 5,
            "read_timeout": 5,
            "failure_fatal": False,
        },
        "static": None,
    }


class _VendorDataInterface:
    """Minimal interface double for VendorDataRequiresHandler tests."""

    def __init__(self, raw=None, error=None):
        """Test   init  ."""
        self.raw_provider = raw
        self._error = error

    @property
    def provider(self):
        """Test provider."""
        if self._error:
            raise vendor_data.VendorDataValidationError(self._error)
        if not self.raw_provider:
            return None
        return vendor_data.deserialize_vendor_data(self.raw_provider)


def _requires_handler(raw=None, error=None, cached="", goneaway=False):
    handler = nova_charm.VendorDataRequiresHandler.__new__(
        nova_charm.VendorDataRequiresHandler
    )
    handler.charm = _ns(
        _state=_ns(vendor_data_provider=cached),
        _vendor_data_goneaway=goneaway,
        receive_ca_cert=None,
    )
    handler.interface = _VendorDataInterface(raw, error)
    handler.status = mock.MagicMock()
    handler.relation_name = "vendor-data"
    return handler


class TestVendorDataRequiresHandler(unittest.TestCase):
    """Tests for TestVendorDataRequiresHandler."""

    def test_invalid_provider_blocks_status_and_keeps_last_valid(self):
        """Test invalid provider blocks status and keeps last valid."""
        cached_payload = vendor_data.serialize_vendor_data(
            _dynamic_provider("rev-old")
        )
        handler = _requires_handler(
            raw="{not valid json",
            error="static.data must be a non-empty base64 string",
            cached=cached_payload,
        )

        provider = handler.provider

        self.assertEqual(provider["revision"], "rev-old")
        status = handler.status.set.call_args[0][0]
        self.assertEqual(status.name, "blocked")
        self.assertIn("base64", status.message)

    def test_valid_provider_clears_status_and_updates_cache(self):
        """Test valid provider clears status and updates cache."""
        payload = vendor_data.serialize_vendor_data(_dynamic_provider())
        handler = _requires_handler(raw=payload)

        provider = handler.provider

        self.assertEqual(provider["revision"], "rev-1")
        status = handler.status.set.call_args[0][0]
        self.assertEqual(status.name, "active")
        self.assertEqual(handler.charm._state.vendor_data_provider, payload)

    def test_goneaway_withdraws_provider(self):
        """Test goneaway withdraws provider."""
        handler = _requires_handler(
            raw=vendor_data.serialize_vendor_data(_dynamic_provider()),
            goneaway=True,
        )
        self.assertIsNone(handler.provider)
        self.assertEqual(handler.charm._state.vendor_data_provider, "")

    def test_dying_relation_returns_none_without_crash(self):
        """Test dying relation returns none without crash."""

        class _DyingInterface:
            @property
            def raw_provider(self):
                raise ops.model.ModelError("permission denied")

        handler = _requires_handler(cached="")
        handler.interface = _DyingInterface()
        self.assertIsNone(handler.provider)


class TestAuthUrl(unittest.TestCase):
    """Tests for TestAuthUrl."""

    def _context(self, identity_ctx):
        context = nova_charm.VendorDataConfigContext.__new__(
            nova_charm.VendorDataConfigContext
        )
        context.charm = _ns(id_svc=_ns(context=lambda: identity_ctx))
        return context

    def test_admin_auth_url_preferred(self):
        """Test admin auth url preferred."""
        ctx = self._context(
            {
                "admin_auth_url": "http://admin/v3",
                "internal_auth_url": "http://internal/v3",
            }
        )
        self.assertEqual(ctx._auth_url(), "http://admin/v3")

    def test_internal_auth_url_fallback(self):
        """Test internal auth url fallback."""
        ctx = self._context({"internal_auth_url": "http://internal/v3"})
        self.assertEqual(ctx._auth_url(), "http://internal/v3")

    def test_host_fields_fail_closed(self):
        """Test host fields fail closed."""
        ctx = self._context(
            {
                "internal_protocol": "http",
                "internal_host": "keystone",
                "internal_port": "5000",
            }
        )
        self.assertEqual(ctx._auth_url(), "")


class TestReconcileVendorData(unittest.TestCase):
    """Tests for TestReconcileVendorData."""

    def _charm_stub(self, provider, credential, cached=""):
        published = []
        leader_data = {nova_charm.VENDOR_DATA_PUBLISHED_KEY: cached}

        def set_vendor_data(payload):
            """Test set vendor data."""
            published.append(payload)

        stub = nova_charm.NovaOperatorCharm.__new__(
            nova_charm.NovaOperatorCharm
        )
        stub.vendor_data = _ns(provider=provider, credential=credential)
        stub.config_svc = _ns(interface=_ns(set_vendor_data=set_vendor_data))
        stub.leader_get = lambda key: leader_data.get(key)
        stub.leader_set = lambda data: leader_data.update(data)
        stub._state = _ns()
        stub._vendor_data_secret = mock.MagicMock(
            return_value="secret:nova-owned"
        )
        return stub, published, leader_data

    def _reconcile(self, stub):
        with mock.patch.object(
            nova_charm.NovaOperatorCharm,
            "unit",
            new_callable=mock.PropertyMock,
            return_value=_ns(is_leader=lambda: True),
        ):
            nova_charm.NovaOperatorCharm._reconcile_vendor_data(stub)

    def test_disabled_when_no_provider(self):
        """Test disabled when no provider."""
        stub, published, leader = self._charm_stub(None, None)
        self._reconcile(stub)

        [payload] = published
        config = json.loads(payload)
        self.assertEqual(config["revision"], "disabled")
        self.assertIsNone(config["dynamic"])
        self.assertIsNone(config["static"])
        self.assertEqual(leader[nova_charm.VENDOR_DATA_PUBLISHED_KEY], payload)

    def test_dynamic_uses_nova_owned_secret(self):
        """Test dynamic uses nova owned secret."""
        credential = vendor_data.VendorDataCredential("id", "secret")
        stub, published, _ = self._charm_stub(_dynamic_provider(), credential)
        self._reconcile(stub)

        config = json.loads(published[0])
        self.assertEqual(
            config["dynamic"]["credential_secret_id"], "secret:nova-owned"
        )
        stub._vendor_data_secret.assert_called_once_with(credential)

    def test_transient_credential_failure_republishes_last_payload(self):
        """Test transient credential failure republishes last payload."""
        cached_payload = json.dumps(_dynamic_provider("rev-old"))
        stub, published, _ = self._charm_stub(
            _dynamic_provider("rev-new"), None, cached=cached_payload
        )
        self._reconcile(stub)

        self.assertEqual(published, [cached_payload])

    def test_fresh_credential_failure_publishes_downgraded(self):
        """Test fresh credential failure publishes downgraded."""
        stub, published, _ = self._charm_stub(
            _dynamic_provider(), None, cached=""
        )
        self._reconcile(stub)

        config = json.loads(published[0])
        self.assertIsNone(config["dynamic"])
        self.assertEqual(config["revision"], "rev-1")

    def test_static_only_provider_published_without_credential(self):
        """Test static only provider published without credential."""
        static = vendor_data.serialize_static({"hello": "world"})
        provider = {
            "version": 1,
            "revision": "rev-static",
            "dynamic": None,
            "static": {"encoding": "gzip+base64", "data": static},
        }
        stub, published, _ = self._charm_stub(provider, None)
        self._reconcile(stub)

        config = json.loads(published[0])
        self.assertEqual(config["revision"], "rev-static")
        self.assertIsNotNone(config["static"])


if __name__ == "__main__":
    unittest.main()
