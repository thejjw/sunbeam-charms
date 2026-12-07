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

"""Test ops_sunbeam.relation_handlers.ValkeyRequiresHandler."""

from unittest.mock import (
    patch,
)

import ops
import ops_sunbeam.relation_handlers as sunbeam_rhandlers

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
)


class _ValkeyCharm(test_charms.MyCharm):
    """Test charm registering the base handler on a "valkey" endpoint."""

    def get_relation_handlers(self, handlers=None):
        """Add the base Valkey handler."""
        handlers = handlers or []
        self.valkey = sunbeam_rhandlers.ValkeyRequiresHandler(
            self, "valkey", self.configure_charm, "*"
        )
        handlers.append(self.valkey)
        return super().get_relation_handlers(handlers)


class TestValkeyRequiresHandler(ValkeyTestCase):
    """Relation mechanics and connection data of the base handler."""

    RELATION = "valkey"
    CHARM = _ValkeyCharm

    def test_default_ca_file_path(self) -> None:
        """The CA path defaults to /etc/<service>/<relation>-ca.pem."""
        self.assertEqual(
            self.handler.ca_file_path, "/etc/my-service/valkey-ca.pem"
        )

    def test_requests_resource(self) -> None:
        """The leader requests the resource and the secret fields."""
        rel_id = self.add_relation()
        rel_data = self.harness.get_relation_data(rel_id, "my-service")
        self.assertEqual(rel_data["database"], "*")
        self.assertIn("requested-secrets", rel_data)

    def test_not_ready_without_relation(self) -> None:
        """No relation: not ready, empty context."""
        self.assertFalse(self.handler.ready)
        self.assertEqual(self.handler.context(), {})

    def test_not_ready_without_credentials(self) -> None:
        """Endpoints without the user secret are not enough."""
        rel_id = self.add_relation()
        self.harness.update_relation_data(
            rel_id, "valkey", {"endpoints": PRIMARY}
        )
        self.assertFalse(self.handler.ready)
        self.assertEqual(self.handler.context(), {})

    def test_context_direct_when_tls_disabled(self) -> None:
        """Without client TLS, Sentinel is not used (valkey-operator#230).

        Sentinel always announces the TLS port, so clients connect to
        the primary Service even though sentinel endpoints exist.
        """
        self.provide(self.add_relation())
        self.assertTrue(self.handler.ready)
        self.assertEqual(
            self.handler.context(),
            {
                "username": USERNAME,
                "password": PASSWORD,
                "tls_enabled": False,
                "primary": PRIMARY,
                "sentinels": [],
            },
        )

    def test_context_sentinel(self) -> None:
        """Client TLS on: Sentinels as a list, plus the CA."""
        self.provide(self.add_relation(), tls="True", **{"tls-ca": CA})
        self.assertEqual(
            self.handler.context(),
            {
                "username": USERNAME,
                "password": PASSWORD,
                "tls_enabled": True,
                "tls_ca": CA,
                "tls_cafile": "/etc/my-service/valkey-ca.pem",
                "primary": PRIMARY,
                "sentinels": SENTINELS.split(","),
                "sentinel_service_name": "primary",
            },
        )

    def test_context_sentinel_underscore_key(self) -> None:
        """Sentinel endpoints are also read from "sentinel_endpoints".

        That is the key the Valkey operator publishes to v0 requirers.
        """
        self.provide(
            self.add_relation(),
            tls="True",
            **{
                "tls-ca": CA,
                "sentinel-endpoints": "",
                "sentinel_endpoints": SENTINELS,
            },
        )
        self.assertNotIn(
            "sentinel-endpoints", self.handler.get_relation_data()
        )
        self.assertEqual(
            self.handler.context()["sentinels"], SENTINELS.split(",")
        )

    def test_context_direct_without_sentinel_endpoints(self) -> None:
        """No sentinel endpoints published: the primary Service only."""
        self.provide(
            self.add_relation(),
            tls="True",
            **{"tls-ca": CA, "sentinel-endpoints": ""},
        )
        ctxt = self.handler.context()
        self.assertEqual(ctxt["sentinels"], [])
        self.assertNotIn("sentinel_service_name", ctxt)
        self.assertEqual(ctxt["primary"], PRIMARY)

    def test_context_tls_from_secret(self) -> None:
        """TLS data published in the secret-tls secret."""
        rel_id = self.add_relation()
        tls_secret = self.harness.add_model_secret(
            "valkey", {"tls": "True", "tls-ca": CA}
        )
        self.harness.grant_secret(tls_secret, self.harness.charm.app.name)
        self.provide(rel_id, **{"secret-tls": tls_secret})
        # Mirror the v0 secrets layout: no plaintext tls fields.
        self.harness.update_relation_data(
            rel_id, "valkey", {"tls": "", "tls-ca": ""}
        )
        ctxt = self.handler.context()
        self.assertTrue(ctxt["tls_enabled"])
        self.assertEqual(ctxt["tls_ca"], CA)

    def test_context_tls_without_ca(self) -> None:
        """TLS on without a CA: rely on the system trust store."""
        self.provide(self.add_relation(), tls="True")
        ctxt = self.handler.context()
        self.assertTrue(ctxt["tls_enabled"])
        self.assertNotIn("tls_ca", ctxt)
        self.assertNotIn("tls_cafile", ctxt)

    def test_not_ready_secret_not_accessible(self) -> None:
        """An unreadable secret: not ready, waiting, no context."""
        self.provide(self.add_relation())
        self.assertTrue(self.handler.ready)
        with patch.object(
            self.handler.model,
            "get_secret",
            side_effect=ops.SecretNotFoundError("gone"),
        ):
            self.assertFalse(self.handler.ready)
            self.assertEqual(self.handler.context(), {})
            self.assert_waiting()

    def test_not_ready_tls_secret_not_accessible(self) -> None:
        """An unreadable secret-tls also makes the handler not ready."""
        rel_id = self.add_relation()
        tls_id = self.harness.add_model_secret(
            "valkey", {"tls": "True", "tls-ca": CA}
        )
        self.harness.grant_secret(tls_id, self.harness.charm.app.name)
        self.provide(rel_id, **{"secret-tls": tls_id})
        self.assertTrue(self.handler.ready)
        read = self.handler._get_secret_content

        def fail_tls(secret_id: str) -> dict:
            if secret_id == tls_id:
                raise ops.SecretNotFoundError(secret_id)
            return read(secret_id)

        with patch.object(
            self.handler, "_get_secret_content", side_effect=fail_tls
        ):
            self.assertFalse(self.handler.ready)
            self.assertEqual(self.handler.context(), {})
            self.assert_waiting()

    def test_not_ready_without_password(self) -> None:
        """A user secret without a password: not ready, waiting."""
        rel_id = self.add_relation()
        secret_id = self.add_user_secret(password="")
        self.provide(rel_id, **{"secret-user": secret_id})
        with self.assertLogs(sunbeam_rhandlers.logger, "WARNING") as logs:
            self.assertFalse(self.handler.ready)
        self.assertIn("credentials incomplete", logs.output[0])
        self.assertEqual(self.handler.context(), {})
        self.assert_waiting()

    def test_ready_sets_active(self) -> None:
        """Usable credentials: the handler reports active."""
        self.provide(self.add_relation())
        self.handler.set_status(self.handler.status)
        self.assertEqual(self.handler.status.status, ops.ActiveStatus(""))

    def test_context_picks_up_rotated_password(self) -> None:
        """The latest secret revision is used."""
        rel_id = self.add_relation()
        secret_id = self.add_user_secret()
        self.provide(rel_id, **{"secret-user": secret_id})
        self.harness.set_secret_content(
            secret_id, {"username": USERNAME, "password": "n3w"}
        )
        self.assertEqual(self.handler.context()["password"], "n3w")

    def test_relation_changed_triggers_configure(self) -> None:
        """Provider data reaching the charm triggers configure_charm."""
        rel_id = self.add_relation()
        self.harness.charm.seen_events = []
        self.provide(rel_id)
        self.assertIn("RelationChangedEvent", self.harness.charm.seen_events)

    def test_relation_changed_not_ready_skips_configure(self) -> None:
        """Incomplete data does not trigger configure_charm."""
        rel_id = self.add_relation()
        self.harness.charm.seen_events = []
        self.harness.update_relation_data(
            rel_id, "valkey", {"endpoints": PRIMARY}
        )
        self.assertNotIn(
            "RelationChangedEvent", self.harness.charm.seen_events
        )

    def test_relation_broken_triggers_configure(self) -> None:
        """Removing the relation re-renders the configuration."""
        rel_id = self.add_relation()
        self.provide(rel_id)
        self.harness.charm.seen_events = []
        self.harness.remove_relation(rel_id)
        self.assertIn("RelationBrokenEvent", self.harness.charm.seen_events)

    def test_contexts_namespaced_under_relation(self) -> None:
        """Charm contexts expose the data under the relation name."""
        self.provide(self.add_relation())
        contexts = self.harness.charm.contexts()
        self.assertEqual(contexts.valkey.primary, PRIMARY)
