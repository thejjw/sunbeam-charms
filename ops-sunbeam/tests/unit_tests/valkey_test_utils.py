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

"""Shared helpers for the valkey_client relation handler tests."""

import configparser
import pathlib

import jinja2
import ops
import ops_sunbeam.relation_handlers as sunbeam_rhandlers
import ops_sunbeam.test_utils as test_utils

from . import (
    test_charms,
)

TEMPLATES_DIR = pathlib.Path(__file__).resolve().parents[3] / "templates"

SENTINELS = (
    "valkey-0.valkey-endpoints.m.svc.cluster.local:26379,"
    "valkey-1.valkey-endpoints.m.svc.cluster.local:26379,"
    "valkey-2.valkey-endpoints.m.svc.cluster.local:26379"
)
PRIMARY = "valkey-primary.m.svc.cluster.local:6379"
CA = "-----BEGIN CERTIFICATE-----\nMIIfake\n-----END CERTIFICATE-----"
USERNAME = "relation-5-abc"
PASSWORD = "s3cret"


def charm_metadata(endpoint: str) -> str:
    """Test charm metadata with an optional valkey_client endpoint."""
    return test_charms.CHARM_METADATA + f"""
requires:
  {endpoint}:
    interface: valkey_client
    optional: true
    limit: 1
"""


def render(template: str, context: dict) -> str:
    """Render a shared template with the given context."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATES_DIR))
    )
    return env.get_template(template).render(context)


def parse_section(rendered: str, section: str) -> dict:
    """Parse one section of a rendered config file into a dict."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(rendered)
    if not parser.has_section(section):
        return {}
    return dict(parser[section])


class ValkeyTestCase(test_utils.CharmTestCase):
    """Harness with a valkey_client relation and provider helpers.

    Subclasses set ``RELATION``, the endpoint under test, and
    ``CHARM``, the test charm that registers its handler.
    """

    PATCHES = []
    RELATION = "distributed-cache"
    CHARM: type = test_charms.MyCharm

    def setUp(self) -> None:
        """Charm test class setup."""
        super().setUp(sunbeam_rhandlers, self.PATCHES)
        self.harness = test_utils.get_harness(
            self.CHARM,
            charm_metadata(self.RELATION),
            test_utils.ContainerCalls(),
            charm_config=test_charms.CHARM_CONFIG,
            initial_charm_config=test_charms.INITIAL_CHARM_CONFIG,
        )
        self.addCleanup(self.harness.cleanup)
        self.harness.set_leader()
        self.harness.begin()

    @property
    def handler(self) -> sunbeam_rhandlers.ValkeyRequiresHandler:
        """The handler registered for RELATION."""
        return getattr(self.harness.charm, self.RELATION.replace("-", "_"))

    def add_relation(self) -> int:
        """Add the relation without provider data."""
        rel_id = self.harness.add_relation(self.RELATION, "valkey")
        self.harness.add_relation_unit(rel_id, "valkey/0")
        return rel_id

    def add_user_secret(
        self, username: str = USERNAME, password: str = PASSWORD
    ) -> str:
        """Add a provider owned user secret granted to the charm."""
        secret_id = self.harness.add_model_secret(
            "valkey", {"username": username, "password": password}
        )
        self.harness.grant_secret(secret_id, self.harness.charm.app.name)
        return secret_id

    def provide(self, rel_id: int, **extra: str) -> None:
        """Publish provider data, as the Valkey operator does."""
        data = {
            "secret-user": self.add_user_secret(),
            "endpoints": PRIMARY,
            "read-only-endpoints": "valkey-1.m:6379,valkey-2.m:6379",
            "sentinel-endpoints": SENTINELS,
            "mode": "sentinel",
            "tls": "False",
            "tls-ca": "None",
            "version": "9.0.4",
        }
        data.update(extra)
        self.harness.update_relation_data(rel_id, "valkey", data)

    def assert_waiting(self) -> None:
        """The handler reports the relation as incomplete."""
        self.handler.set_status(self.handler.status)
        self.assertEqual(
            self.handler.status.status,
            ops.WaitingStatus("integration incomplete"),
        )
