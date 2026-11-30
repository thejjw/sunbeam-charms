#!/usr/bin/env python3

# Copyright 2026 Canonical Ltd.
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

"""Tests for CA bundle handling in api_utils."""

from unittest import (
    mock,
)

import api_utils


@mock.patch.object(api_utils, "keystoneclient")
@mock.patch.object(api_utils, "swiftclient")
@mock.patch.object(api_utils, "glanceclient")
class TestOSClientsCA:
    """Tests for the CA handling of OSClients."""

    def test_default_cacert(self, glance, swift, ks):
        """Without a CA bundle, Swift uses the system bundle."""
        api_utils.OSClients(mock.sentinel.session)
        swift.Connection.assert_called_once_with(
            session=mock.sentinel.session, cacert=api_utils.SYSTEM_CA_BUNDLE
        )

    def test_custom_cacert(self, glance, swift, ks):
        """A given CA bundle is passed to the Swift connection."""
        api_utils.OSClients(mock.sentinel.session, ca_bundle="/tmp/ca.pem")
        swift.Connection.assert_called_once_with(
            session=mock.sentinel.session, cacert="/tmp/ca.pem"
        )


@mock.patch.object(api_utils, "loading")
@mock.patch.object(api_utils, "ks_session")
class TestCreateKeystoneSession:
    """Tests for the CA handling of create_keystone_session."""

    def _keystone(self):
        keystone = mock.Mock()
        keystone.api_version = "3"
        return keystone

    def test_default_verify(self, session, loading):
        """Without a CA bundle, the session verifies with the system bundle."""
        api_utils.create_keystone_session(self._keystone())
        assert (
            session.Session.call_args.kwargs["verify"]
            == api_utils.SYSTEM_CA_BUNDLE
        )

    def test_custom_verify(self, session, loading):
        """A given CA bundle is used to verify TLS."""
        api_utils.create_keystone_session(
            self._keystone(), ca_bundle="/tmp/ca.pem"
        )
        assert session.Session.call_args.kwargs["verify"] == "/tmp/ca.pem"
