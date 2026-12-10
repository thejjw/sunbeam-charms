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

"""OpenStack Vendor Data interface.

This library implements the ``openstack_vendor_data`` relation, used to pass
a Nova vendor-data configuration from a provider charm to a consumer such as
``nova-k8s``.

The provider writes a single ``provider`` value on the relation databag.  The
value is a JSON document with the following shape::

    {
      "version": 1,
      "revision": "provider-7",
      "dynamic": {
        "targets": {"cloud-init": "https://example.net/vendordata"},
        "credential_secret_id": "secret:provider-example"
      },
      "static": {"encoding": "gzip+base64", "data": "H4sI..."}
    }

``dynamic`` and ``static`` may be ``null``.  Consumers are expected to
validate the configuration locally before acting on it.

Basic provider usage::

    from charms.openstack_vendor_data.v0.vendor_data import (
        VendorDataProvides,
    )

    self.vendor_data = VendorDataProvides(self, "vendor-data")
    self.vendor_data.set_provider(config)

Basic consumer usage::

    from charms.openstack_vendor_data.v0.vendor_data import (
        VendorDataRequires,
    )

    self.vendor_data = VendorDataRequires(self, "vendor-data")
    self.framework.observe(
        self.vendor_data.on.provider_changed,
        self._on_provider_changed,
    )
"""

import base64
import binascii
import gzip
import hashlib
import io
import json
import logging
import re
import ssl
import zlib
from typing import (
    Any,
    Dict,
    List,
    Optional,
)
from urllib.parse import (
    urlsplit,
)

from ops.charm import (
    CharmBase,
    RelationBrokenEvent,
    RelationChangedEvent,
    RelationEvent,
)
from ops.framework import (
    EventSource,
    Object,
    ObjectEvents,
)
from ops.model import (
    ModelError,
    Relation,
    Secret,
)

logger = logging.getLogger(__name__)

# The unique Charmhub library identifier, never change it
LIBID = "b6f0f6a1e0a84d2c9f5b7a3d1c6e8f24"

# Increment this major API version when introducing breaking changes
LIBAPI = 0

# Increment this PATCH version before using `charmcraft publish-lib` or reset
# to 0 if you are raising the major API version
LIBPATCH = 3

DEFAULT_RELATION_NAME = "vendor-data"
PROVIDER_DATABAG_KEY = "provider"

PROVIDER_VERSION = 1
STATIC_ENCODING = "gzip+base64"

# Maximum size of a complete encoded configuration value in UTF-8 bytes.
MAX_ENCODED_BYTES = 64 * 1024
# Maximum size of the decompressed static JSON document in bytes.
MAX_STATIC_BYTES = 128 * 1024

# Defaults defined by the vendor-data schema v1.
DEFAULT_CONNECT_TIMEOUT = 5
DEFAULT_READ_TIMEOUT = 5
DEFAULT_FAILURE_FATAL = False
MIN_CONNECT_TIMEOUT = 3
MIN_READ_TIMEOUT = 1

CREDENTIAL_ID_KEY = "application-credential-id"
CREDENTIAL_SECRET_KEY = "application-credential-secret"
CREDENTIAL_KEYS = (CREDENTIAL_ID_KEY, CREDENTIAL_SECRET_KEY)

_TARGET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_HTTPS_URL_RE = re.compile(r"^https://[^,\s]+$")
_FINGERPRINT_RE = re.compile(r"^[0-9a-f]{64}$")
_SECRET_ID_RE = re.compile(r"^secret:.+")
_RESERVED_TARGET_NAMES = {"static"}


class VendorDataError(Exception):
    """Base error raised by the vendor-data library."""


class VendorDataValidationError(VendorDataError):
    """Raised when a vendor-data configuration is not valid."""


class VendorDataLimitError(VendorDataValidationError):
    """Raised when a vendor-data value exceeds a configured size limit."""


def _ensure_utf8(value: str, name: str) -> str:
    """Reject strings that cannot be encoded as UTF-8."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise VendorDataValidationError(
            f"{name} must be valid UTF-8"
        ) from exc
    return value


_CERTIFICATE_RE = re.compile(
    r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----",
    re.DOTALL,
)


def certificate_fingerprints(bundle: str) -> set[str]:
    """Return the SHA-256 fingerprints of the certificates in a PEM bundle."""
    fingerprints = set()
    for block in _CERTIFICATE_RE.findall(bundle or ""):
        try:
            der = ssl.PEM_cert_to_DER_cert(block)
        except ValueError:
            logger.warning("Ignoring malformed certificate in CA bundle")
            continue
        fingerprints.add(hashlib.sha256(der).hexdigest())
    return fingerprints


def bundle_has_fingerprints(
    bundle: str, expected: Optional[List[str]]
) -> bool:
    """Whether every expected fingerprint is present in the CA bundle."""
    if not expected:
        return True
    present = certificate_fingerprints(bundle)
    return all(fingerprint.lower() in present for fingerprint in expected)


def _is_int(value: Any) -> bool:
    """Return whether value is an integer but not a boolean."""
    return isinstance(value, int) and not isinstance(value, bool)


def _require_mapping(value: Any, name: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise VendorDataValidationError(f"{name} must be a JSON object")
    return value


def _validate_target_url(name: str, url: Any) -> str:
    """Validate a dynamic target URL."""
    if not isinstance(url, str) or not _HTTPS_URL_RE.fullmatch(url):
        raise VendorDataValidationError(
            f"target {name!r} must be an https:// URL without "
            "embedded credentials or commas"
        )
    try:
        parsed = urlsplit(url)
    except ValueError as exc:
        raise VendorDataValidationError(
            f"target {name!r} is not a valid URL: {exc}"
        ) from exc
    if parsed.scheme != "https" or not parsed.hostname:
        raise VendorDataValidationError(
            f"target {name!r} must include a hostname"
        )
    if parsed.username is not None or parsed.password is not None:
        raise VendorDataValidationError(
            f"target {name!r} must not include embedded credentials"
        )
    _ensure_utf8(name, f"target name {name!r}")
    _ensure_utf8(url, f"target {name!r} URL")
    return url


def _validate_targets(targets: Any) -> Dict[str, str]:
    """Validate the dynamic targets mapping."""
    targets = _require_mapping(targets, "dynamic.targets")
    if not targets:
        raise VendorDataValidationError(
            "dynamic.targets must contain at least one target"
        )
    normalised: Dict[str, str] = {}
    for name, url in targets.items():
        if not isinstance(name, str) or not _TARGET_NAME_RE.fullmatch(name):
            raise VendorDataValidationError(f"invalid target name: {name!r}")
        if name in _RESERVED_TARGET_NAMES:
            raise VendorDataValidationError(
                f"target name {name!r} is reserved"
            )
        normalised[name] = _validate_target_url(name, url)
    return normalised


def _validate_fingerprints(fingerprints: Any) -> List[str]:
    if not isinstance(fingerprints, list) or not fingerprints:
        raise VendorDataValidationError(
            "dynamic.ca_fingerprints must be a non-empty list"
        )
    seen = set()
    for fingerprint in fingerprints:
        if not isinstance(fingerprint, str) or not _FINGERPRINT_RE.fullmatch(
            fingerprint
        ):
            raise VendorDataValidationError(
                f"invalid ca fingerprint: {fingerprint!r}"
            )
        if fingerprint in seen:
            raise VendorDataValidationError(
                f"duplicate ca fingerprint: {fingerprint}"
            )
        seen.add(fingerprint)
    return list(fingerprints)


def _validate_dynamic(dynamic: Any) -> Dict[str, Any]:
    """Validate and normalise the dynamic section."""
    dynamic = _require_mapping(dynamic, "dynamic")
    for key in ("targets", "credential_secret_id"):
        if key not in dynamic:
            raise VendorDataValidationError(f"dynamic.{key} is required")

    targets = _validate_targets(dynamic["targets"])

    secret_id = dynamic["credential_secret_id"]
    if not isinstance(secret_id, str) or not _SECRET_ID_RE.fullmatch(secret_id):
        raise VendorDataValidationError(
            "dynamic.credential_secret_id must be a 'secret:<id>' reference"
        )
    _ensure_utf8(secret_id, "dynamic.credential_secret_id")

    connect_timeout = dynamic.get("connect_timeout", DEFAULT_CONNECT_TIMEOUT)
    if not _is_int(connect_timeout) or connect_timeout < MIN_CONNECT_TIMEOUT:
        raise VendorDataValidationError(
            "dynamic.connect_timeout must be an integer >= "
            f"{MIN_CONNECT_TIMEOUT}"
        )

    read_timeout = dynamic.get("read_timeout", DEFAULT_READ_TIMEOUT)
    if not _is_int(read_timeout) or read_timeout < MIN_READ_TIMEOUT:
        raise VendorDataValidationError(
            "dynamic.read_timeout must be an integer >= " f"{MIN_READ_TIMEOUT}"
        )

    failure_fatal = dynamic.get("failure_fatal", DEFAULT_FAILURE_FATAL)
    if not isinstance(failure_fatal, bool):
        raise VendorDataValidationError(
            "dynamic.failure_fatal must be a boolean"
        )

    normalised: Dict[str, Any] = {
        "targets": targets,
        "credential_secret_id": secret_id,
        "connect_timeout": connect_timeout,
        "read_timeout": read_timeout,
        "failure_fatal": failure_fatal,
    }

    if "ca_fingerprints" in dynamic:
        normalised["ca_fingerprints"] = _validate_fingerprints(
            dynamic["ca_fingerprints"]
        )

    return normalised


def _validate_static(static: Any) -> Dict[str, str]:
    """Validate and normalise the static section."""
    static = _require_mapping(static, "static")
    if static.get("encoding") != STATIC_ENCODING:
        raise VendorDataValidationError(
            f"static.encoding must be {STATIC_ENCODING!r}"
        )
    data = static.get("data")
    if not isinstance(data, str) or not data:
        raise VendorDataValidationError(
            "static.data must be a non-empty base64 string"
        )
    # Validate the payload now so bad data is rejected at publication.
    deserialize_static(data)
    return {"encoding": STATIC_ENCODING, "data": data}


def validate_vendor_data(config: Any) -> Dict[str, Any]:
    """Validate and normalise a vendor-data configuration.

    Unknown optional fields are ignored.  The returned mapping only contains
    known fields with their defaults applied.

    :raises VendorDataValidationError: if the configuration is invalid.
    """
    config = _require_mapping(config, "vendor-data configuration")

    version = config.get("version")
    if not _is_int(version) or version != PROVIDER_VERSION:
        raise VendorDataValidationError(
            f"unsupported vendor-data version: {version!r}"
        )

    revision = config.get("revision")
    if not isinstance(revision, str) or not revision:
        raise VendorDataValidationError("revision must be a non-empty string")
    _ensure_utf8(revision, "revision")

    if "dynamic" not in config:
        raise VendorDataValidationError("dynamic is required")

    normalised: Dict[str, Any] = {
        "version": PROVIDER_VERSION,
        "revision": revision,
        "dynamic": None,
        "static": None,
    }

    dynamic = config.get("dynamic")
    if dynamic is not None:
        normalised["dynamic"] = _validate_dynamic(dynamic)

    static = config.get("static")
    if static is not None:
        normalised["static"] = _validate_static(static)

    return normalised


def _check_encoded_size(payload: str) -> None:
    size = len(payload.encode("utf-8"))
    if size > MAX_ENCODED_BYTES:
        raise VendorDataLimitError(
            "vendor-data configuration is "
            f"{size} bytes, exceeding the {MAX_ENCODED_BYTES} byte limit"
        )


def serialize_vendor_data(config: Any) -> str:
    """Validate and serialise a configuration for publication.

    :raises VendorDataValidationError: if the configuration is invalid.
    :raises VendorDataLimitError: if the encoded value exceeds the limit.
    """
    normalised = validate_vendor_data(config)
    payload = json.dumps(
        normalised,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    _check_encoded_size(payload)
    return payload


def deserialize_vendor_data(payload: str) -> Dict[str, Any]:
    """Parse and validate a provider value read from the relation."""
    if not isinstance(payload, str):
        raise VendorDataValidationError("provider value must be a string")
    _check_encoded_size(payload)
    try:
        config = json.loads(payload)
    except ValueError as exc:
        raise VendorDataValidationError(
            f"provider value is not valid JSON: {exc}"
        ) from exc
    return validate_vendor_data(config)


def serialize_static(data: Dict[str, Any]) -> str:
    """Encode a JSON object as a deterministic gzip+base64 string."""
    data = _require_mapping(data, "static data")
    raw = json.dumps(
        data,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    if len(raw) > MAX_STATIC_BYTES:
        raise VendorDataLimitError(
            f"static data is {len(raw)} bytes, exceeding the "
            f"{MAX_STATIC_BYTES} byte limit"
        )
    buffer = io.BytesIO()
    with gzip.GzipFile(
        fileobj=buffer, mode="wb", compresslevel=9, mtime=0
    ) as stream:
        stream.write(raw)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def deserialize_static(encoded: str) -> Dict[str, Any]:
    """Decode and validate a gzip+base64 static JSON string.

    Decompression is bounded to :data:`MAX_STATIC_BYTES` and trailing data
    after the gzip member is rejected.
    """
    if not isinstance(encoded, str) or not encoded:
        raise VendorDataValidationError(
            "static data must be a non-empty base64 string"
        )
    try:
        compressed = base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise VendorDataValidationError(
            f"static data is not valid base64: {exc}"
        ) from exc

    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        raw = decompressor.decompress(compressed, MAX_STATIC_BYTES + 1)
    except zlib.error as exc:
        raise VendorDataValidationError(
            f"static data is not valid gzip: {exc}"
        ) from exc

    if len(raw) > MAX_STATIC_BYTES:
        raise VendorDataLimitError(
            f"decompressed static data exceeds the {MAX_STATIC_BYTES} "
            "byte limit"
        )
    if not decompressor.eof:
        raise VendorDataValidationError(
            "static data is truncated or exceeds the decompression limit"
        )
    if decompressor.unused_data:
        raise VendorDataValidationError(
            "static data contains trailing data after the gzip member"
        )

    try:
        decoded = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise VendorDataValidationError(
            f"static data is not valid UTF-8 JSON: {exc}"
        ) from exc
    if not isinstance(decoded, dict):
        raise VendorDataValidationError(
            "static data must decode to a JSON object"
        )
    return decoded


class VendorDataCredential:
    """An application credential used to authenticate dynamic lookups."""

    def __init__(self, credential_id: str, credential_secret: str) -> None:
        """Store the application credential id and secret."""
        self.credential_id = credential_id
        self.credential_secret = credential_secret

    def as_dict(self) -> Dict[str, str]:
        """Return the credential as a Juju secret content mapping."""
        return {
            CREDENTIAL_ID_KEY: self.credential_id,
            CREDENTIAL_SECRET_KEY: self.credential_secret,
        }

    def __eq__(self, other: object) -> bool:
        """Compare two credentials."""
        if not isinstance(other, VendorDataCredential):
            return NotImplemented
        return (
            self.credential_id == other.credential_id
            and self.credential_secret == other.credential_secret
        )

    def __repr__(self) -> str:
        """Return a redacted representation."""
        return (
            "VendorDataCredential(credential_id="
            f"{self.credential_id!r}, credential_secret=<redacted>)"
        )


def read_credential(secret: Secret) -> VendorDataCredential:
    """Read and validate a credential from a Juju secret."""
    try:
        content = secret.get_content(refresh=True)
    except (ModelError, TypeError) as exc:
        raise VendorDataValidationError(
            f"unable to read vendor-data credential secret: {exc}"
        ) from exc

    values = {}
    for key in CREDENTIAL_KEYS:
        value = content.get(key)
        if not value:
            raise VendorDataValidationError(
                f"credential secret is missing {key!r}"
            )
        _ensure_utf8(value, key)
        values[key] = value
    return VendorDataCredential(
        values[CREDENTIAL_ID_KEY], values[CREDENTIAL_SECRET_KEY]
    )


class VendorDataProviderChangedEvent(RelationEvent):
    """Emitted when the provider configuration on the relation changes."""


class VendorDataGoneAwayEvent(RelationEvent):
    """Emitted when the provider relation is removed."""


class VendorDataRequiresEvents(ObjectEvents):
    """Events emitted by :class:`VendorDataRequires`."""

    provider_changed = EventSource(VendorDataProviderChangedEvent)
    goneaway = EventSource(VendorDataGoneAwayEvent)


class VendorDataRequires(Object):
    """Consumer side of the ``openstack_vendor_data`` relation."""

    on = VendorDataRequiresEvents()

    def __init__(
        self, charm: CharmBase, relation_name: str = DEFAULT_RELATION_NAME
    ) -> None:
        """Observe the vendor-data relation events."""
        super().__init__(charm, relation_name)
        self.charm = charm
        self.relation_name = relation_name
        self.framework.observe(
            charm.on[relation_name].relation_changed,
            self._on_relation_changed,
        )
        self.framework.observe(
            charm.on[relation_name].relation_broken,
            self._on_relation_broken,
        )

    def _on_relation_changed(self, event: RelationChangedEvent) -> None:
        self.on.provider_changed.emit(event.relation)

    def _on_relation_broken(self, event: RelationBrokenEvent) -> None:
        self.on.goneaway.emit(event.relation)

    @property
    def relation(self) -> Optional[Relation]:
        """Return the vendor-data relation, if present."""
        return self.model.get_relation(self.relation_name)

    def get_remote_app_data(self, key: str) -> Optional[str]:
        """Return a value from the remote application databag."""
        relation = self.relation
        if relation is None or relation.app is None:
            return None
        return relation.data[relation.app].get(key)

    @property
    def raw_provider(self) -> Optional[str]:
        """Return the raw provider value from the relation."""
        return self.get_remote_app_data(PROVIDER_DATABAG_KEY)

    @property
    def provider(self) -> Optional[Dict[str, Any]]:
        """Return the validated provider configuration, if any."""
        raw = self.raw_provider
        if not raw:
            return None
        return deserialize_vendor_data(raw)

    @property
    def dynamic(self) -> Optional[Dict[str, Any]]:
        """Return the dynamic section of the provider configuration."""
        provider = self.provider
        if not provider:
            return None
        return provider.get("dynamic")

    @property
    def credential_secret_id(self) -> Optional[str]:
        """Return the provider credential secret reference, if any."""
        dynamic = self.dynamic
        if not dynamic:
            return None
        return dynamic.get("credential_secret_id")

    def get_credential(self) -> Optional[VendorDataCredential]:
        """Read the provider credential from its Juju secret."""
        secret_id = self.credential_secret_id
        if not secret_id:
            return None
        secret = self.model.get_secret(id=secret_id)
        return read_credential(secret)

    @property
    def static(self) -> Optional[Dict[str, Any]]:
        """Return the decoded static vendor data, if any."""
        provider = self.provider
        if not provider:
            return None
        static = provider.get("static")
        if not static:
            return None
        return deserialize_static(static["data"])

    @property
    def ready(self) -> bool:
        """Return whether a valid provider configuration is available."""
        try:
            return self.provider is not None
        except VendorDataError:
            return False


class VendorDataProvides(Object):
    """Provider side of the ``openstack_vendor_data`` relation."""

    def __init__(
        self, charm: CharmBase, relation_name: str = DEFAULT_RELATION_NAME
    ) -> None:
        """Prepare the provider side of the relation."""
        super().__init__(charm, relation_name)
        self.charm = charm
        self.relation_name = relation_name

    def set_provider(
        self,
        config: Dict[str, Any],
        relation: Optional[Relation] = None,
    ) -> None:
        """Validate and publish a provider configuration.

        Only the leader unit writes the provider value.

        :raises VendorDataValidationError: if the configuration is invalid.
        """
        if not self.model.unit.is_leader():
            logger.debug("Not a leader unit, skipping provider publication")
            return
        payload = serialize_vendor_data(config)
        if relation is None:
            relations = list(self.model.relations[self.relation_name])
        else:
            relations = [relation]
        for relation in relations:
            relation.data[self.model.app][PROVIDER_DATABAG_KEY] = payload

    def clear_provider(self, relation: Optional[Relation] = None) -> None:
        """Remove the provider configuration from the relation."""
        if not self.model.unit.is_leader():
            logger.debug("Not a leader unit, skipping provider withdrawal")
            return
        if relation is None:
            relations = list(self.model.relations[self.relation_name])
        else:
            relations = [relation]
        for relation in relations:
            relation.data[self.model.app].pop(PROVIDER_DATABAG_KEY, None)
