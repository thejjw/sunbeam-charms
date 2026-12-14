# Copyright (c) 2026 Canonical Ltd.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
# implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Functional tests for the Valkey distributed-cache relation.

Each test class covers one application related to Valkey through its
``distributed-cache`` endpoint. The shared checks are that the relation
is established, that the rendered cache configuration points at Valkey
with client TLS, and that Valkey holds keys written by the application.
Each subclass adds one functional check showing the service works with
the cache in place.

Valkey is inspected from the application's own workload container, with
the credentials and CA rendered into the application's configuration.
That container already ships python3-redis for the cache backend, and
the Valkey Services are only resolvable from inside the cluster.
"""

import configparser
import http.cookiejar
import json
import logging
import re
import subprocess
import uuid

import requests
import tenacity
import urllib3
import zaza.model as zaza_model
import zaza.openstack.charm_tests.glance.setup as glance_setup
import zaza.openstack.charm_tests.test_utils as test_utils

# Import to apply the retry patch to the keystone session factory of zaza.
import zaza.sunbeam.charm_tests.keystone_retry  # noqa: F401
from zaza.openstack.utilities import openstack as openstack_utils

DISTRIBUTED_CACHE_ENDPOINT = "distributed-cache"
VALKEY_APPLICATION = "valkey"
OSLO_SENTINEL_BACKEND = "dogpile.cache.redis_sentinel"
# The Valkey operator does not publish the Sentinel master name; the
# ops-sunbeam handler hardcodes the provider's value.
SENTINEL_SERVICE_NAME = "primary"
DJANGO_REDIS_BACKEND = "django.core.cache.backends.redis.RedisCache"
PEM_CERTIFICATE_HEADER = "-----BEGIN CERTIFICATE-----"
# Django's default key function: <KEY_PREFIX>:<VERSION>:<key>.
DJANGO_CACHE_KEY_VERSION = 1
# Key prefix of Django's cached_db session engine.
DJANGO_SESSION_KEY_PREFIX = "django.contrib.sessions.cached_db"
# A key outside every application prefix, used to check ACLs.
FOREIGN_TEST_KEY = "sunbeam-functional-test:acl-probe"

# Run inside the workload container. Reads a JSON document from stdin:
# {"conn": {...}, "ops": [...]}, and prints one JSON result per op.
# Credentials go through stdin so they never show up in a process list.
_VALKEY_PROBE = r"""
import json
import sys

import redis

spec = json.load(sys.stdin)
conn = spec["conn"]
kwargs = {
    "host": conn["host"],
    "port": conn["port"],
    "username": conn["username"],
    "password": conn["password"],
    "socket_connect_timeout": 10,
    "socket_timeout": 10,
}
if conn["tls"]:
    kwargs["ssl"] = True
    kwargs["ssl_ca_certs"] = conn["cafile"]
client = redis.Redis(**kwargs)

results = []
for op in spec["ops"]:
    try:
        if op["op"] == "scan":
            keys = []
            for key in client.scan_iter(match=op["match"], count=500):
                keys.append(key.decode("utf-8", "replace"))
                if len(keys) >= op["limit"]:
                    break
            value = keys
        elif op["op"] == "exists":
            value = bool(client.exists(op["key"]))
        elif op["op"] == "get":
            value = client.get(op["key"]) is not None
        elif op["op"] == "set":
            value = bool(client.set(op["key"], op["value"], ex=60))
        elif op["op"] == "delete":
            value = client.delete(op["key"])
        else:
            raise ValueError("unknown op {}".format(op["op"]))
        results.append({"ok": True, "value": value})
    except redis.exceptions.RedisError as exc:
        results.append(
            {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        )
print(json.dumps(results))
"""


class DistributedCacheTest(test_utils.BaseCharmTest):
    """Shared checks for an application related to Valkey.

    Subclasses set the application and where its cache configuration
    lives, and implement ``exercise_cache`` with a functional check
    that makes the service read and write its cache.
    """

    application_name = None
    # Workload container holding the rendered cache configuration.
    container = None
    config_path = None
    # Keys written by the application match this SCAN pattern...
    key_pattern = "*"
    # ...but not these prefixes, which belong to other applications
    # sharing the Valkey in the same bundle.
    foreign_key_prefixes = ("horizon:",)

    @classmethod
    def setUpClass(cls):
        """Run class setup for running distributed-cache tests."""
        super().setUpClass(application_name=cls.application_name)
        cls.keystone_session = openstack_utils.get_overcloud_keystone_session(
            model_name=cls.model_name
        )

    # Helpers

    def _kubectl_exec(self, command, stdin=None):
        """Run a command in the workload container and return its stdout."""
        pod = self.lead_unit.replace("/", "-")
        # We expect the k8s namespace name to match the model name.
        cmd = ["sudo", "k8s", "kubectl", "exec", "-n", self.model_name]
        if stdin is not None:
            cmd.append("-i")
        cmd += [pod, "-c", self.container, "--"] + command
        result = subprocess.run(
            cmd, input=stdin, capture_output=True, text=True, timeout=120
        )
        if result.returncode != 0:
            raise AssertionError(
                "{} failed in {}/{}: {}".format(
                    command[0], pod, self.container, result.stderr.strip()
                )
            )
        return result.stdout

    def read_workload_file(self, path):
        """Return the content of a file in the workload container."""
        return self._kubectl_exec(["cat", path])

    def distributed_cache_relation(self):
        """Return the unit's distributed-cache relation info, or None."""
        output = subprocess.check_output(
            [
                "juju",
                "show-unit",
                "-m",
                self.model_name,
                "--format=json",
                self.lead_unit,
            ]
        )
        unit_info = json.loads(output)
        for rel in unit_info.get(self.lead_unit, {}).get("relation-info", []):
            if rel.get("endpoint") == DISTRIBUTED_CACHE_ENDPOINT:
                return rel
        return None

    def valkey_relation_data(self):
        """Return the application data Valkey published on the relation."""
        rel = self.distributed_cache_relation()
        self.assertIsNotNone(
            rel,
            "{} has no {} relation".format(
                self.lead_unit, DISTRIBUTED_CACHE_ENDPOINT
            ),
        )
        return rel.get("application-data", {})

    def valkey_primary_endpoint(self):
        """Return the Valkey primary Service as (host, port)."""
        endpoints = self.valkey_relation_data().get("endpoints", "")
        primary = endpoints.split(",")[0].strip()
        self.assertTrue(primary, "Valkey published no endpoints")
        host, port = primary.rsplit(":", 1)
        return host, int(port)

    def valkey_sentinel_endpoints(self):
        """Return the Sentinel endpoints Valkey published, as a set."""
        data = self.valkey_relation_data()
        # v0 requirers currently receive "sentinel_endpoints"; accept
        # both spellings, as the ops-sunbeam handler does.
        raw = data.get("sentinel-endpoints") or data.get(
            "sentinel_endpoints", ""
        )
        return {s.strip() for s in raw.split(",") if s.strip()}

    def cache_connection(self):
        """Return the Valkey connection the application is configured with.

        A dict with host, port, username, password, tls and cafile, as
        read from the application's rendered configuration.
        """
        raise NotImplementedError

    def valkey(self, ops):
        """Run Valkey operations as the application's ACL user.

        :param ops: list of dicts, each with an ``op`` (scan, exists,
            get, set or delete) and its arguments.
        :returns: one dict per op, with ``ok`` and ``value``, or ``ok``
            false with the ``error`` class name and ``message``.
        """
        spec = {"conn": self.cache_connection(), "ops": ops}
        output = self._kubectl_exec(
            ["python3", "-c", _VALKEY_PROBE], stdin=json.dumps(spec)
        )
        return json.loads(output)

    def valkey_ok(self, op):
        """Run one Valkey operation, failing the test on error."""
        (result,) = self.valkey([op])
        self.assertTrue(
            result["ok"],
            "Valkey {} failed: {}: {}".format(
                op["op"], result.get("error"), result.get("message")
            ),
        )
        return result["value"]

    def application_keys(self, limit=100):
        """Return up to ``limit`` keys in Valkey written by the application."""
        keys = self.valkey_ok(
            {"op": "scan", "match": self.key_pattern, "limit": 1000}
        )
        own = [
            key
            for key in keys
            if not any(key.startswith(p) for p in self.foreign_key_prefixes)
        ]
        return own[:limit]

    @tenacity.retry(
        wait=tenacity.wait_fixed(5),
        stop=tenacity.stop_after_attempt(6),
        retry=tenacity.retry_if_exception_type(AssertionError),
        reraise=True,
    )
    def assert_application_keys_present(self):
        """Assert Valkey holds keys written by the application."""
        keys = self.application_keys(limit=5)
        self.assertTrue(
            keys,
            "Valkey holds no keys matching {!r} written by {}".format(
                self.key_pattern, self.application_name
            ),
        )
        logging.info(
            "Valkey keys written by %s (sample): %s",
            self.application_name,
            keys,
        )
        return keys

    def assert_ca_file(self, path):
        """Assert the Valkey CA file is rendered in the container."""
        self.assertTrue(path, "No Valkey CA file is configured")
        content = self.read_workload_file(path)
        self.assertIn(
            PEM_CERTIFICATE_HEADER,
            content,
            "{} does not hold a certificate".format(path),
        )

    def assert_cache_config(self):
        """Assert the rendered cache config points at Valkey with TLS."""
        raise NotImplementedError

    def exercise_cache(self):
        """Use the service so that it reads and writes its cache."""
        raise NotImplementedError

    # Tests

    def test_100_relation(self):
        """The application is related to Valkey and has its data."""
        rel = self.distributed_cache_relation()
        self.assertIsNotNone(
            rel,
            "{} has no {} relation".format(
                self.lead_unit, DISTRIBUTED_CACHE_ENDPOINT
            ),
        )
        related_units = rel.get("related-units", {})
        self.assertTrue(
            any(
                unit.startswith(VALKEY_APPLICATION + "/")
                for unit in related_units
            ),
            "{} is not related to {}: {}".format(
                DISTRIBUTED_CACHE_ENDPOINT,
                VALKEY_APPLICATION,
                list(related_units),
            ),
        )
        data = rel.get("application-data", {})
        self.assertTrue(data.get("endpoints"), "Valkey published no endpoints")
        self.assertTrue(
            data.get("secret-user"), "Valkey published no user secret"
        )

    def test_110_cache_config(self):
        """The rendered cache config points at Valkey with client TLS."""
        self.assert_cache_config()

    def test_200_cache_used(self):
        """The service works with the cache and writes keys to Valkey."""
        self.exercise_cache()
        self.assert_application_keys_present()


class OsloCacheDistributedCacheTest(DistributedCacheTest):
    """Shared checks for a service using oslo.cache.

    oslo.cache hashes its keys and cannot prefix them, so the
    application's keys are told apart only by excluding the prefixes of
    other applications in the bundle.
    """

    def _cache_section(self):
        parser = configparser.ConfigParser(
            interpolation=None, strict=False, allow_no_value=True
        )
        parser.read_string(self.read_workload_file(self.config_path))
        self.assertTrue(
            parser.has_section("cache"),
            "{} has no [cache] section".format(self.config_path),
        )
        return parser["cache"]

    def cache_connection(self):
        """Valkey connection from the [cache] section.

        The service discovers the primary through Sentinel. The probe
        connects to the primary Service instead, with the same user,
        TLS setting and CA.
        """
        cache = self._cache_section()
        host, port = self.valkey_primary_endpoint()
        return {
            "host": host,
            "port": port,
            "username": cache.get("username"),
            "password": cache.get("password"),
            "tls": cache.get("tls_enabled", "false").lower() == "true",
            "cafile": cache.get("tls_cafile"),
        }

    def assert_cache_config(self):
        """Assert [cache] uses Valkey through Sentinel with client TLS."""
        cache = self._cache_section()
        self.assertEqual(cache.get("enabled"), "true")
        # With client TLS on and Sentinel endpoints published, the
        # handler selects Sentinel discovery.
        self.assertEqual(cache.get("backend"), OSLO_SENTINEL_BACKEND)
        configured = {
            s.strip()
            for s in cache.get("redis_sentinels", "").split(",")
            if s.strip()
        }
        published = self.valkey_sentinel_endpoints()
        self.assertTrue(published, "Valkey published no Sentinel endpoints")
        self.assertEqual(configured, published)
        self.assertEqual(
            cache.get("redis_sentinel_service_name"), SENTINEL_SERVICE_NAME
        )
        self.assertTrue(cache.get("username"), "[cache] username is unset")
        self.assertTrue(cache.get("password"), "[cache] password is unset")
        self.assertEqual(cache.get("tls_enabled"), "true")
        self.assert_ca_file(cache.get("tls_cafile"))


class KeystoneDistributedCacheTest(OsloCacheDistributedCacheTest):
    """Keystone with Valkey as its oslo.cache backend."""

    application_name = "keystone"
    container = "keystone"
    config_path = "/etc/keystone/keystone.conf"

    def exercise_cache(self):
        """Issue a token and validate it.

        Token validation goes through Keystone's token cache.
        """
        # The client uses the catalog's endpoint, which the ingress serves
        # over HTTPS with the test deployment's own CA. The cache is under
        # test here, not the ingress certificate.
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        keystone_client = openstack_utils.get_keystone_session_client(
            openstack_utils.get_overcloud_keystone_session(
                verify=False, model_name=self.model_name
            )
        )
        token_session = openstack_utils.get_overcloud_keystone_session(
            model_name=self.model_name
        )
        token = token_session.get_token()
        self.assertTrue(token, "Keystone issued no token")
        # Validate twice: the second validation is served from the cache.
        for _ in range(2):
            access = keystone_client.tokens.validate(token)
            self.assertEqual(access.auth_token, token)


class NovaDistributedCacheTest(OsloCacheDistributedCacheTest):
    """Nova with Valkey as its oslo.cache backend.

    The functional check is the Tempest smoke run that precedes this
    test in the bundle's tests.yaml.
    """

    application_name = "nova"
    container = "nova-api"
    config_path = "/etc/nova/nova.conf"

    def exercise_cache(self):
        """Nothing to do: the earlier Tempest smoke tests used Nova."""


class HeatDistributedCacheTest(OsloCacheDistributedCacheTest):
    """Heat with Valkey as its oslo.cache backend.

    heat-engine is the consumer: it caches constraint validation and
    client lookups.
    """

    application_name = "heat"
    container = "heat-engine"
    config_path = "/etc/heat/heat.conf"

    # A stack with no resources to create, but a parameter whose value
    # heat-engine validates against Glance through its constraint cache.
    STACK_TEMPLATE = {
        "heat_template_version": "2021-04-16",
        "description": "Distributed cache functional test",
        "parameters": {
            "image": {
                "type": "string",
                "constraints": [{"custom_constraint": "glance.image"}],
            },
        },
        "resources": {
            "noop": {"type": "OS::Heat::None"},
        },
    }

    def exercise_cache(self):
        """Create and delete a small stack."""
        heat_client = openstack_utils.get_heat_session_client(
            self.keystone_session
        )
        stack_name = "distributed-cache-{}".format(uuid.uuid4().hex[:8])
        response = heat_client.stacks.create(
            stack_name=stack_name,
            template=self.STACK_TEMPLATE,
            parameters={"image": glance_setup.CIRROS_IMAGE_NAME},
        )
        stack_id = response["stack"]["id"]
        try:
            openstack_utils.resource_reaches_status(
                heat_client.stacks,
                stack_id,
                expected_status="CREATE_COMPLETE",
                msg="Stack status wait",
                resource_attribute="stack_status",
                stop_status="CREATE_FAILED",
            )
        finally:
            heat_client.stacks.delete(stack_id)
            openstack_utils.resource_removed(
                heat_client.stacks, stack_id, msg="Stack removal wait"
            )


class _SecureCookiesOverHTTP(http.cookiejar.DefaultCookiePolicy):
    """Send Secure cookies over plain HTTP too.

    Horizon marks its session and CSRF cookies Secure. When the
    dashboard is served over HTTP, a browser would drop them and the
    login would fail on CSRF before reaching the cache.
    """

    def return_ok_secure(self, cookie, request):
        """Accept the cookie whatever the request scheme."""
        return True


class HorizonDistributedCacheTest(DistributedCacheTest):
    """Horizon with Valkey as its Django cache.

    Django does not hash its cache keys, so Horizon writes every key
    under ``<app>:`` and its Valkey ACL user is limited to that prefix.
    """

    application_name = "horizon"
    container = "horizon"
    config_path = "/etc/openstack-dashboard/local_settings.py"
    # KEY_PREFIX in local_settings.py is the application name.
    key_prefix = "horizon:"
    key_pattern = key_prefix + "*"
    foreign_key_prefixes = ()

    @classmethod
    def setUpClass(cls):
        """Run class setup for running Horizon distributed-cache tests."""
        super().setUpClass()
        result = zaza_model.run_action_on_leader(
            cls.application_name,
            "get-dashboard-url",
            model_name=cls.model_name,
            raise_on_failure=True,
        )
        cls.dashboard_url = cls._without_default_port(
            result.data["results"]["url"]
        ).rstrip("/")
        logging.info("Horizon dashboard URL: %s", cls.dashboard_url)
        auth = openstack_utils.get_overcloud_auth(model_name=cls.model_name)
        cls.login_credentials = {
            "domain": auth["OS_USER_DOMAIN_NAME"],
            "username": auth["OS_USERNAME"],
            "password": auth["OS_PASSWORD"],
        }

    @staticmethod
    def _without_default_port(url):
        """Drop the port from a URL when it is the scheme's default.

        The charm returns the port explicitly. Browsers leave it out of
        the Referer, which Django's CSRF check compares with the Host.
        """
        parsed = urllib3.util.parse_url(url)
        if (parsed.scheme, parsed.port) in (("http", 80), ("https", 443)):
            parsed = parsed._replace(port=None)
        return parsed.url

    def _caches_default(self):
        """Return the settings of the default Django cache, as strings.

        local_settings.py imports Horizon modules, so it is parsed
        rather than executed.
        """
        settings = self.read_workload_file(self.config_path)
        match = re.search(
            r"^CACHES = \{\n(.*?)^\}\n", settings, re.MULTILINE | re.DOTALL
        )
        self.assertIsNotNone(match, "CACHES not found in local_settings.py")
        block = match.group(1)
        found = {}
        # Plain string settings are quoted with single quotes.
        for key in ("BACKEND", "LOCATION", "KEY_PREFIX", "ssl_ca_certs"):
            m = re.search(r"'{}': '([^']*)'".format(key), block)
            found[key] = m.group(1) if m else None
        # The credentials are rendered with tojson.
        for key in ("username", "password"):
            m = re.search(r"'{}': (\"(?:[^\"\\]|\\.)*\")".format(key), block)
            found[key] = json.loads(m.group(1)) if m else None
        return found

    def cache_connection(self):
        """Valkey connection from Horizon's CACHES setting."""
        cache = self._caches_default()
        location = urllib3.util.parse_url(cache["LOCATION"])
        return {
            "host": location.host,
            "port": location.port,
            "username": cache["username"],
            "password": cache["password"],
            "tls": location.scheme == "rediss",
            "cafile": cache["ssl_ca_certs"],
        }

    def assert_cache_config(self):
        """Assert CACHES points at the Valkey primary with client TLS."""
        cache = self._caches_default()
        self.assertEqual(cache["BACKEND"], DJANGO_REDIS_BACKEND)
        # Django's Redis backend has no Sentinel support: Horizon always
        # connects to the primary Service, over TLS.
        host, port = self.valkey_primary_endpoint()
        self.assertEqual(
            cache["LOCATION"], "rediss://{}:{}".format(host, port)
        )
        self.assertEqual(cache["KEY_PREFIX"] + ":", self.key_prefix)
        self.assertTrue(cache["username"], "CACHES username is unset")
        self.assertTrue(cache["password"], "CACHES password is unset")
        self.assert_ca_file(cache["ssl_ca_certs"])

    # Dashboard helpers

    def _new_browser(self):
        client = requests.Session()
        client.cookies.set_policy(_SecureCookiesOverHTTP())
        # The dashboard is served with the test deployment's own CA; the
        # cache is under test here, not the ingress certificate.
        client.verify = False
        return client

    def _is_login_page(self, response):
        return "/auth/login/" in response.url

    def _login_region(self, login_page):
        """Return the region value preset in the login form.

        Horizon numbers the regions it is configured with, and uses
        "default" when it has none.
        """
        field = re.search(r'<input[^>]*\bname="region"[^>]*>', login_page)
        self.assertIsNotNone(field, "No region field in the login form")
        value = re.search(r'\bvalue="([^"]*)"', field.group(0))
        self.assertIsNotNone(value, "The login form presets no region")
        return value.group(1)

    def login(self, client):
        """Log in to the dashboard and return the landing page."""
        login_url = self.dashboard_url + "/auth/login/"
        response = client.get(login_url, timeout=60)
        response.raise_for_status()
        csrftoken = client.cookies.get("csrftoken")
        self.assertTrue(csrftoken, "Horizon set no CSRF cookie")
        data = dict(self.login_credentials)
        data.update(
            {
                "csrfmiddlewaretoken": csrftoken,
                "region": self._login_region(response.text),
                "next": self.dashboard_url_path + "/identity/",
            }
        )
        response = client.post(
            login_url,
            data=data,
            headers={"Referer": login_url},
            timeout=60,
        )
        response.raise_for_status()
        self.assertFalse(
            self._is_login_page(response),
            "Horizon login failed, still on {}".format(response.url),
        )
        self.assertTrue(
            client.cookies.get("sessionid"), "Horizon set no session cookie"
        )
        return response

    def logout(self, client):
        """Log out of the dashboard."""
        logout_url = self.dashboard_url + "/auth/logout/"
        response = client.get(logout_url, timeout=60)
        if response.status_code == 405:
            # Fall back to POST in case logout stops accepting GET.
            response = client.post(
                logout_url,
                data={"csrfmiddlewaretoken": client.cookies.get("csrftoken")},
                headers={"Referer": logout_url},
                timeout=60,
            )
        response.raise_for_status()
        return response

    @property
    def dashboard_url_path(self):
        """Path of the dashboard URL, i.e. Horizon's WEBROOT."""
        return urllib3.util.parse_url(self.dashboard_url).path or ""

    def session_cache_key(self, session_id):
        """Valkey key of a Django cached_db session."""
        return "{}{}:{}{}".format(
            self.key_prefix,
            DJANGO_CACHE_KEY_VERSION,
            DJANGO_SESSION_KEY_PREFIX,
            session_id,
        )

    # Tests

    def test_200_cache_used(self):
        """Log in, load a logged-in page and log out.

        The session is stored in the database with Valkey in front of
        it, so it is in Valkey while logged in and gone after logout.
        """
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
        client = self._new_browser()

        self.login(client)
        session_key = self.session_cache_key(client.cookies.get("sessionid"))
        self.assertTrue(
            self.valkey_ok({"op": "exists", "key": session_key}),
            "Horizon session {} is not in Valkey".format(session_key),
        )
        self.assert_application_keys_present()

        response = client.get(self.dashboard_url + "/identity/", timeout=60)
        response.raise_for_status()
        self.assertFalse(
            self._is_login_page(response),
            "Logged-in page redirected to {}".format(response.url),
        )

        self.logout(client)
        response = client.get(self.dashboard_url + "/identity/", timeout=60)
        self.assertTrue(
            self._is_login_page(response),
            "Still logged in after logout: {}".format(response.url),
        )
        self.assertFalse(
            self.valkey_ok({"op": "exists", "key": session_key}),
            "Horizon session {} is still in Valkey after logout".format(
                session_key
            ),
        )

    def test_300_acl(self):
        """Horizon's Valkey user only reaches keys under its own prefix."""
        own_key = "{}sunbeam-functional-test:acl-probe".format(self.key_prefix)
        self.assertTrue(
            self.valkey_ok({"op": "set", "key": own_key, "value": "ok"})
        )
        self.assertTrue(self.valkey_ok({"op": "get", "key": own_key}))
        self.valkey_ok({"op": "delete", "key": own_key})

        foreign_ops = [
            {"op": "set", "key": FOREIGN_TEST_KEY, "value": "denied"},
            {"op": "get", "key": FOREIGN_TEST_KEY},
        ]
        # Also try a key another application wrote, when there is one.
        all_keys = self.valkey_ok({"op": "scan", "match": "*", "limit": 1000})
        others = [k for k in all_keys if not k.startswith(self.key_prefix)]
        if others:
            foreign_ops.append({"op": "get", "key": others[0]})
        for op, result in zip(foreign_ops, self.valkey(foreign_ops)):
            self.assertFalse(
                result["ok"],
                "Horizon's Valkey user could {} {}".format(
                    op["op"], op["key"]
                ),
            )
            # redis-py turns the server's NOPERM code into this exception
            # and drops the code from the message.
            self.assertEqual(
                result["error"],
                "NoPermissionError",
                "{} {} failed for another reason: {}".format(
                    op["op"], op["key"], result["message"]
                ),
            )
