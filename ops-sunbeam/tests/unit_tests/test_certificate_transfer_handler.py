# Copyright 2025 Canonical Ltd.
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

"""Test ops_sunbeam.relation_handlers.CertificateTransferRequiresHandler."""

import json

import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.test_utils as test_utils

from . import (
    test_charms,
)

RELATION = "receive-ca-cert"
CHARM_METADATA = test_charms.CHARM_METADATA + """
requires:
  receive-ca-cert:
    interface: certificate_transfer
    optional: true
"""


class TestCertificateTransferRequiresHandler(test_utils.CharmTestCase):
    """Tests for the receive-ca-cert (certificate_transfer) handler."""

    PATCHES = []

    def setUp(self) -> None:
        """Charm test class setup."""
        super().setUp(sunbeam_rhandlers, self.PATCHES)
        self.harness = test_utils.get_harness(
            test_charms.MyCharm,
            CHARM_METADATA,
            test_utils.ContainerCalls(),
            charm_config=test_charms.CHARM_CONFIG,
            initial_charm_config=test_charms.INITIAL_CHARM_CONFIG,
        )
        self.addCleanup(self.harness.cleanup)
        self.harness.begin()

    def add_provider(self, app: str, ca: str, chain: str = "[]") -> int:
        """Relate an application that provides a CA certificate."""
        rel_id = self.harness.add_relation(RELATION, app)
        self.harness.add_relation_unit(rel_id, f"{app}/0")
        self.harness.update_relation_data(
            rel_id, f"{app}/0", {"ca": ca, "chain": chain}
        )
        return rel_id

    def ca_bundle(self) -> list[str]:
        """Return the entries of the CA bundle in the handler context."""
        context = self.harness.charm.receive_ca_cert.context()
        return context["ca_bundle"].split("\n")

    def test_no_relation(self) -> None:
        """Without a relation the context is empty."""
        self.assertEqual(self.harness.charm.receive_ca_cert.context(), {})

    def test_single_relation(self) -> None:
        """The CA and its chain are in the bundle, without duplicates."""
        self.add_provider("ca-a", "CA-A", json.dumps(["CA-A", "CHAIN-A"]))
        self.assertEqual(self.ca_bundle(), ["CA-A", "CHAIN-A"])

    def test_all_relations(self) -> None:
        """The bundle has the CAs of every relation, without duplicates."""
        self.add_provider("ca-a", "CA-A", json.dumps(["SHARED"]))
        self.add_provider("ca-b", "CA-B", json.dumps(["SHARED"]))
        self.assertCountEqual(self.ca_bundle(), ["CA-A", "SHARED", "CA-B"])

    def test_removed_relation(self) -> None:
        """The CA of a removed relation is no longer in the bundle."""
        rel_a = self.add_provider("ca-a", "CA-A")
        self.add_provider("ca-b", "CA-B")
        self.harness.remove_relation(rel_a)
        self.assertEqual(self.ca_bundle(), ["CA-B"])

    def test_invalid_chain(self) -> None:
        """An invalid chain is ignored and does not affect other CAs."""
        self.add_provider("ca-a", "CA-A", "not json")
        self.add_provider("ca-b", "CA-B", json.dumps(["CHAIN-B"]))
        self.assertCountEqual(self.ca_bundle(), ["CA-A", "CA-B", "CHAIN-B"])
