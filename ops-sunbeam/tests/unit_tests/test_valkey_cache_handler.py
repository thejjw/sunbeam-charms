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

"""Test ops_sunbeam.relation_handlers.ValkeyCacheHandler."""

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
    charm_metadata,
    parse_section,
    render,
)

CA_FILE = "/etc/my-service/distributed-cache-ca.pem"


class TestValkeyCacheHandler(ValkeyTestCase):
    """distributed-cache registration and its oslo.cache context."""

    RELATION = "distributed-cache"

    def test_handler_registered_from_metadata(self) -> None:
        """The base charm adds the cache handler when the relation exists."""
        self.assertIsInstance(
            self.handler, sunbeam_rhandlers.ValkeyCacheHandler
        )
        self.assertIn(self.handler, self.harness.charm.relation_handlers)
        self.assertFalse(self.handler.mandatory)
        self.assertEqual(self.handler.ca_file_path, CA_FILE)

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
        self.assertFalse(hasattr(harness.charm, "distributed_cache"))

    def test_ca_file_path_override(self) -> None:
        """Charms can override where the Valkey CA file is rendered."""

        class _CharmWithCAPath(test_charms.MyCharm):
            @property
            def distributed_cache_ca_file_path(self) -> str:
                return "/etc/my-conf/distributed-cache-ca.pem"

        harness = test_utils.get_harness(
            _CharmWithCAPath,
            charm_metadata("distributed-cache"),
            test_utils.ContainerCalls(),
            charm_config=test_charms.CHARM_CONFIG,
            initial_charm_config=test_charms.INITIAL_CHARM_CONFIG,
        )
        self.addCleanup(harness.cleanup)
        harness.begin()
        self.assertEqual(
            harness.charm.distributed_cache.ca_file_path,
            "/etc/my-conf/distributed-cache-ca.pem",
        )

    def test_requests_all_keys(self) -> None:
        """oslo.cache hashes its keys, so all keys are requested."""
        rel_id = self.add_relation()
        rel_data = self.harness.get_relation_data(rel_id, "my-service")
        self.assertEqual(rel_data["database"], "*")

    def test_context_empty_when_not_ready(self) -> None:
        """No provider data: empty context."""
        self.add_relation()
        self.assertEqual(self.handler.context(), {})

    def test_context_sentinel(self) -> None:
        """Sentinel endpoints with client TLS select redis_sentinel."""
        self.provide(self.add_relation(), tls="True", **{"tls-ca": CA})
        self.assertEqual(
            self.handler.context(),
            {
                "username": USERNAME,
                "password": PASSWORD,
                "backend": "dogpile.cache.redis_sentinel",
                "redis_sentinels": SENTINELS,
                "redis_sentinel_service_name": "primary",
                "tls_enabled": True,
                "tls_ca": CA,
                "tls_cafile": CA_FILE,
            },
        )

    def test_context_direct(self) -> None:
        """Client TLS off: dogpile.cache.redis on the primary Service."""
        self.provide(self.add_relation())
        self.assertEqual(
            self.handler.context(),
            {
                "username": USERNAME,
                "password": PASSWORD,
                "backend": "dogpile.cache.redis",
                "redis_server": PRIMARY,
                "tls_enabled": False,
            },
        )

    def test_context_tls_without_ca(self) -> None:
        """TLS on without a CA: no CA options."""
        self.provide(
            self.add_relation(), tls="True", **{"sentinel-endpoints": ""}
        )
        ctxt = self.handler.context()
        self.assertEqual(ctxt["backend"], "dogpile.cache.redis")
        self.assertTrue(ctxt["tls_enabled"])
        self.assertNotIn("tls_ca", ctxt)
        self.assertNotIn("tls_cafile", ctxt)

    def test_contexts_namespaced_under_relation(self) -> None:
        """Charm contexts expose the data as distributed_cache."""
        self.provide(self.add_relation())
        contexts = self.harness.charm.contexts()
        self.assertEqual(
            contexts.distributed_cache.backend, "dogpile.cache.redis"
        )


class TestOsloCacheTemplate(ValkeyTestCase):
    """Render templates/parts/section-oslo-cache from handler contexts."""

    RELATION = "distributed-cache"

    def render_cache(self, context: dict | None = None) -> dict:
        """Render the cache section from the handler context."""
        if context is None:
            context = {"distributed_cache": self.handler.context()}
        rendered = render("parts/section-oslo-cache", context)
        return parse_section(rendered, "cache")

    def render_ca(self) -> str:
        """Render the CA file from the handler context."""
        return render(
            "distributed-cache-ca.pem.j2",
            {"distributed_cache": self.handler.context()},
        ).strip()

    def test_render_without_relation(self) -> None:
        """No relation: an empty [cache] section."""
        self.assertEqual(self.render_cache({}), {})

    def test_render_sentinel(self) -> None:
        """Sentinel backend options (client TLS on)."""
        self.provide(self.add_relation(), tls="True", **{"tls-ca": CA})
        self.assertEqual(
            self.render_cache(),
            {
                "enabled": "true",
                "backend": "dogpile.cache.redis_sentinel",
                "redis_sentinels": SENTINELS,
                "redis_sentinel_service_name": "primary",
                "username": USERNAME,
                "password": PASSWORD,
                "tls_enabled": "true",
                "tls_cafile": CA_FILE,
            },
        )
        self.assertEqual(self.render_ca(), CA)

    def test_render_direct(self) -> None:
        """Direct backend options (client TLS off), empty CA file."""
        self.provide(self.add_relation())
        self.assertEqual(
            self.render_cache(),
            {
                "enabled": "true",
                "backend": "dogpile.cache.redis",
                "redis_server": PRIMARY,
                "username": USERNAME,
                "password": PASSWORD,
            },
        )
        self.assertEqual(self.render_ca(), "")

    def test_render_memcache_fallback(self) -> None:
        """The existing memcache branch still works without the relation."""
        self.assertEqual(
            self.render_cache({"memcache_url": "10.0.0.1:11211"}),
            {
                "enabled": "true",
                "backend": "oslo_cache.memcache_pool",
                "memcache_servers": "10.0.0.1:11211",
            },
        )
