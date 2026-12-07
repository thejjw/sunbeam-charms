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

"""Test ops_sunbeam.relation_handlers.ValkeyCoordinationHandler."""

import configparser
from urllib.parse import (
    parse_qs,
    urlparse,
)

import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.test_utils as test_utils

from . import (
    test_charms,
)
from .test_valkey_handler import (
    CA,
    PRIMARY,
    SENTINELS,
    render,
)

CHARM_METADATA = test_charms.CHARM_METADATA + """
requires:
  coordination:
    interface: valkey_client
    optional: true
    limit: 1
"""

CA_FILE = "/etc/my-service/coordination-ca.pem"


def parse_coordination_section(rendered: str) -> dict:
    """Parse the rendered [coordination] section into a dict."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(rendered)
    if not parser.has_section("coordination"):
        return {}
    return dict(parser["coordination"])


class _CoordinationTestCase(test_utils.CharmTestCase):
    """Common setup for coordination (valkey_client) tests."""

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
        self.harness.set_leader()
        self.harness.begin()

    @property
    def handler(self) -> sunbeam_rhandlers.ValkeyCoordinationHandler:
        """The coordination handler of the charm."""
        return self.harness.charm.coordination

    def provide(self, **extra: str) -> int:
        """Add the relation and publish provider data."""
        rel_id = self.harness.add_relation("coordination", "valkey")
        self.harness.add_relation_unit(rel_id, "valkey/0")
        secret_id = self.harness.add_model_secret(
            "valkey", {"username": "relation-7", "password": "s3cret"}
        )
        self.harness.grant_secret(secret_id, self.harness.charm.app.name)
        data = {
            "secret-user": secret_id,
            "endpoints": PRIMARY,
            "sentinel-endpoints": SENTINELS,
            "mode": "sentinel",
            "tls": "False",
            "tls-ca": "None",
            "version": "9.0.4",
        }
        data.update(extra)
        self.harness.update_relation_data(rel_id, "valkey", data)
        return rel_id


class TestValkeyCoordinationHandler(_CoordinationTestCase):
    """Tests for the coordination (valkey_client) handler."""

    def test_handler_registered_from_metadata(self) -> None:
        """The base charm adds the handler when the relation exists."""
        self.assertIsInstance(
            self.handler, sunbeam_rhandlers.ValkeyCoordinationHandler
        )
        self.assertIn(self.handler, self.harness.charm.relation_handlers)
        self.assertFalse(self.handler.mandatory)
        self.assertEqual(self.handler.ca_file_path, CA_FILE)
        self.assertEqual(self.handler.namespace, "my-service")
        self.assertFalse(hasattr(self.harness.charm, "distributed_cache"))

    def test_handler_not_registered_without_metadata(self) -> None:
        """Charms without the relation get no handler."""
        harness = test_utils.get_harness(
            test_charms.MyCharm,
            test_charms.CHARM_METADATA,
            test_utils.ContainerCalls(),
            charm_config=test_charms.CHARM_CONFIG,
            initial_charm_config=test_charms.INITIAL_CHARM_CONFIG,
        )
        self.addCleanup(harness.cleanup)
        harness.begin()
        self.assertFalse(hasattr(harness.charm, "coordination"))

    def test_requests_namespace_keys(self) -> None:
        """The leader requests the keys of the app's tooz namespace."""
        rel_id = self.harness.add_relation("coordination", "valkey")
        rel_data = self.harness.get_relation_data(rel_id, "my-service")
        self.assertEqual(rel_data["database"], "*my-service*")

    def test_no_context_without_relation(self) -> None:
        """No relation: empty context, no [coordination] rendered."""
        self.assertEqual(self.handler.context(), {})
        rendered = render("parts/section-coordination", {})
        self.assertEqual(parse_coordination_section(rendered), {})

    def test_backend_url_direct(self) -> None:
        """Client TLS off: connect to the primary Service."""
        self.provide()
        self.assertEqual(
            self.handler.context()["backend_url"],
            f"redis://relation-7:s3cret@{PRIMARY}?namespace=my-service",
        )

    def test_backend_url_sentinel_tls(self) -> None:
        """Client TLS on: Sentinel discovery over TLS, with credentials."""
        self.provide(tls="True", **{"tls-ca": CA})
        url = urlparse(self.handler.context()["backend_url"])
        sentinels = SENTINELS.split(",")
        self.assertEqual(url.scheme, "redis")
        self.assertEqual(url.username, "relation-7")
        self.assertEqual(url.password, "s3cret")
        self.assertEqual(url.netloc.split("@")[1], sentinels[0])
        self.assertEqual(
            parse_qs(url.query),
            {
                "sentinel": ["primary"],
                "sentinel_fallback": sentinels[1:],
                "sentinel_username": ["relation-7"],
                "sentinel_password": ["s3cret"],
                "sentinel_ssl": ["true"],
                "ssl": ["true"],
                "ssl_ca_certs": [CA_FILE],
                "namespace": ["my-service"],
            },
        )

    def test_backend_url_tls_without_ca(self) -> None:
        """TLS without a published CA uses the system trust store."""
        self.provide(tls="True", **{"sentinel-endpoints": ""})
        url = urlparse(self.handler.context()["backend_url"])
        self.assertEqual(
            parse_qs(url.query),
            {"ssl": ["true"], "namespace": ["my-service"]},
        )

    def test_contexts_namespaced_under_relation(self) -> None:
        """Charm contexts expose the data as coordination."""
        self.provide()
        contexts = self.harness.charm.contexts()
        self.assertTrue(
            contexts.coordination.backend_url.startswith("redis://")
        )

    def test_relation_broken_triggers_configure(self) -> None:
        """Removing the relation re-renders without coordination."""
        rel_id = self.provide()
        self.harness.charm.seen_events = []
        self.harness.remove_relation(rel_id)
        self.assertIn("RelationBrokenEvent", self.harness.charm.seen_events)
        self.assertEqual(self.handler.context(), {})


class TestCoordinationTemplates(_CoordinationTestCase):
    """Render the shared coordination templates from handler contexts."""

    def test_render_section(self) -> None:
        """[coordination] backend_url is rendered verbatim."""
        self.provide(tls="True", **{"tls-ca": CA})
        ctxt = self.handler.context()
        rendered = render("parts/section-coordination", {"coordination": ctxt})
        self.assertEqual(
            parse_coordination_section(rendered),
            {"backend_url": ctxt["backend_url"]},
        )

    def test_render_ca(self) -> None:
        """The CA file holds the published CA when TLS is on."""
        self.provide(tls="True", **{"tls-ca": CA})
        rendered_ca = render(
            "coordination-ca.pem.j2", {"coordination": self.handler.context()}
        )
        self.assertEqual(rendered_ca.strip(), CA)

    def test_render_ca_empty_without_tls(self) -> None:
        """The CA file is empty when TLS is off."""
        self.provide()
        rendered_ca = render(
            "coordination-ca.pem.j2", {"coordination": self.handler.context()}
        )
        self.assertEqual(rendered_ca.strip(), "")
