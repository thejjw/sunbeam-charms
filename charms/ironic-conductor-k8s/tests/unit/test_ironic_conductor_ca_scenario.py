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

"""Scenario tests for the CA handling of the set-temp-url-secret action."""

import dataclasses
import os
from unittest import (
    mock,
)

import api_utils
import pytest
from ops import (
    testing,
)
from ops_sunbeam.test_utils_scenario import (
    certificate_transfer_relation_complete,
)

TEST_CA = "-----BEGIN CERTIFICATE-----\nMIITestCA\n-----END CERTIFICATE-----"
TEST_CHAIN = [
    "-----BEGIN CERTIFICATE-----\nMIITestChain\n-----END CERTIFICATE-----"
]


def _without_ca_relation(state):
    return dataclasses.replace(
        state,
        relations=[
            r for r in state.relations if r.endpoint != "receive-ca-cert"
        ],
    )


def _with_ca_relation(state):
    state = _without_ca_relation(state)
    return dataclasses.replace(
        state,
        relations=[
            *state.relations,
            certificate_transfer_relation_complete(
                ca=TEST_CA, chain=TEST_CHAIN
            ),
        ],
    )


class TestSetTempUrlSecretActionCA:
    """Tests for the CA bundle used by the set-temp-url-secret action."""

    def test_action_uses_relation_ca(self, ctx, complete_state, tmp_path):
        """CA from receive-ca-cert reaches the keystone session."""
        system_ca = tmp_path / "system.pem"
        system_ca.write_text("SYSTEM-CA\n")
        seen = {}

        def fake_session(keystone, ca_bundle=None):
            seen["path"] = ca_bundle
            seen["content"] = open(ca_bundle).read() if ca_bundle else None
            raise Exception("stop after capture")

        with mock.patch.object(
            api_utils, "SYSTEM_CA_BUNDLE", str(system_ca)
        ), mock.patch(
            "api_utils.create_keystone_session", side_effect=fake_session
        ):
            with pytest.raises(testing.ActionFailed):
                ctx.run(
                    ctx.on.action("set-temp-url-secret"),
                    _with_ca_relation(complete_state),
                )

        assert "SYSTEM-CA" in seen["content"]
        assert TEST_CA in seen["content"]
        assert TEST_CHAIN[0] in seen["content"]
        assert not os.path.exists(seen["path"])

    def test_action_without_ca_relation(self, ctx, complete_state):
        """No receive-ca-cert data: system bundle default is kept."""
        with mock.patch(
            "api_utils.create_keystone_session",
            side_effect=Exception("to be expected."),
        ) as mock_ks:
            with pytest.raises(testing.ActionFailed):
                ctx.run(
                    ctx.on.action("set-temp-url-secret"),
                    _without_ca_relation(complete_state),
                )
        assert mock_ks.call_args.kwargs["ca_bundle"] is None

    @mock.patch("api_utils.OSClients")
    @mock.patch("api_utils.create_keystone_session")
    def test_action_passes_ca_to_osclients(
        self, mock_ks, mock_osclients, ctx, complete_state
    ):
        """The same bundle is given to the Swift/Glance client wrapper."""
        mock_osclients.return_value.has_swift.return_value = False
        with pytest.raises(testing.ActionFailed):
            ctx.run(
                ctx.on.action("set-temp-url-secret"),
                _with_ca_relation(complete_state),
            )
        ks_ca = mock_ks.call_args.kwargs["ca_bundle"]
        assert ks_ca is not None
        assert mock_osclients.call_args.kwargs["ca_bundle"] == ks_ca


class TestCABundleFile:
    """Tests for the CA bundle written into the conductor container."""

    CA_PATH = "usr/local/share/ca-certificates/ca-bundle.pem"

    def test_ca_bundle_written_with_relation(self, ctx, complete_state):
        """The received CA is written where ironic.conf cafile points."""
        state_out = ctx.run(
            ctx.on.config_changed(), _with_ca_relation(complete_state)
        )
        fs = state_out.get_container("ironic-conductor").get_filesystem(ctx)
        assert TEST_CA in (fs / self.CA_PATH).read_text()
        conf = (fs / "etc/ironic/ironic.conf").read_text()
        assert (
            "cafile = /usr/local/share/ca-certificates/ca-bundle.pem" in conf
        )

    def test_ca_bundle_empty_without_relation(self, ctx, complete_state):
        """Without a CA relation the file is empty and cafile is unset."""
        state_out = ctx.run(
            ctx.on.config_changed(), _without_ca_relation(complete_state)
        )
        fs = state_out.get_container("ironic-conductor").get_filesystem(ctx)
        assert (fs / self.CA_PATH).read_text().strip() == ""
        assert "cafile" not in (fs / "etc/ironic/ironic.conf").read_text()
