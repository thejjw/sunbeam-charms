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

from urllib.parse import (
    parse_qs,
    urlparse,
)

import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.test_utils as test_utils

from . import (
    test_charms,
)
from .valkey_test_utils import (
    CA,
    PASSWORD,
    PRIMARY,
    SENTINELS,
    USERNAME,
    ValkeyTestCase,
    parse_section,
    render,
)

CA_FILE = "/etc/my-service/coordination-ca.pem"


class TestValkeyCoordinationHandler(ValkeyTestCase):
    """coordination registration and its tooz backend_url."""

    RELATION = "coordination"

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
        rel_id = self.add_relation()
        rel_data = self.harness.get_relation_data(rel_id, "my-service")
        self.assertEqual(rel_data["database"], "*my-service*")

    def test_context_empty_when_not_ready(self) -> None:
        """No provider data: empty context."""
        self.add_relation()
        self.assertEqual(self.handler.context(), {})

    def test_backend_url_direct(self) -> None:
        """Client TLS off: connect to the primary Service."""
        self.provide(self.add_relation())
        self.assertEqual(
            self.handler.context()["backend_url"],
            f"redis://{USERNAME}:{PASSWORD}@{PRIMARY}?namespace=my-service",
        )

    def test_backend_url_sentinel_tls(self) -> None:
        """Client TLS on: Sentinel discovery over TLS, with credentials."""
        self.provide(self.add_relation(), tls="True", **{"tls-ca": CA})
        url = urlparse(self.handler.context()["backend_url"])
        sentinels = SENTINELS.split(",")
        self.assertEqual(url.scheme, "redis")
        self.assertEqual(url.username, USERNAME)
        self.assertEqual(url.password, PASSWORD)
        self.assertEqual(url.netloc.split("@")[1], sentinels[0])
        self.assertEqual(
            parse_qs(url.query),
            {
                "sentinel": ["primary"],
                "sentinel_fallback": sentinels[1:],
                "sentinel_username": [USERNAME],
                "sentinel_password": [PASSWORD],
                "sentinel_ssl": ["true"],
                "ssl": ["true"],
                "ssl_ca_certs": [CA_FILE],
                "namespace": ["my-service"],
            },
        )

    def test_backend_url_tls_without_ca(self) -> None:
        """TLS without a published CA uses the system trust store."""
        self.provide(
            self.add_relation(), tls="True", **{"sentinel-endpoints": ""}
        )
        url = urlparse(self.handler.context()["backend_url"])
        self.assertEqual(
            parse_qs(url.query),
            {"ssl": ["true"], "namespace": ["my-service"]},
        )

    def test_contexts_namespaced_under_relation(self) -> None:
        """Charm contexts expose the data as coordination."""
        self.provide(self.add_relation())
        contexts = self.harness.charm.contexts()
        self.assertTrue(
            contexts.coordination.backend_url.startswith("redis://")
        )


class TestCoordinationTemplates(ValkeyTestCase):
    """Render the shared coordination templates from handler contexts."""

    RELATION = "coordination"

    def render_ca(self) -> str:
        """Render the CA file from the handler context."""
        return render(
            "coordination-ca.pem.j2", {"coordination": self.handler.context()}
        ).strip()

    def test_render_without_relation(self) -> None:
        """No relation: no [coordination] section."""
        rendered = render("parts/section-coordination", {})
        self.assertEqual(parse_section(rendered, "coordination"), {})

    def test_render_section(self) -> None:
        """[coordination] backend_url is rendered verbatim, with the CA."""
        self.provide(self.add_relation(), tls="True", **{"tls-ca": CA})
        ctxt = self.handler.context()
        rendered = render("parts/section-coordination", {"coordination": ctxt})
        self.assertEqual(
            parse_section(rendered, "coordination"),
            {"backend_url": ctxt["backend_url"]},
        )
        self.assertEqual(self.render_ca(), CA)

    def test_render_ca_empty_without_tls(self) -> None:
        """The CA file is empty when TLS is off."""
        self.provide(self.add_relation())
        self.assertEqual(self.render_ca(), "")
