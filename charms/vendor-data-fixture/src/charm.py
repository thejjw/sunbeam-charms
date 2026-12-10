# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Dynamic vendor-data HTTPS fixture charm."""

import ipaddress
import json
import logging
import shutil
import socket
import subprocess
from pathlib import (
    Path,
)
from typing import (
    Any,
    Dict,
    List,
)

import ops
from charms.certificate_transfer_interface.v0.certificate_transfer import (
    CertificateTransferProvides,
)

logger = logging.getLogger(__name__)

FIXTURE_DIR = Path("/etc/vendor-data-fixture")
SERVER_PATH = Path("/usr/local/lib/vendor-data-fixture/server.py")
UNIT_PATH = Path("/etc/systemd/system/vendor-data-fixture.service")
SERVICE = "vendor-data-fixture"
CA_PATH = FIXTURE_DIR / "ca.pem"
SERVER_CERT_PATH = FIXTURE_DIR / "server.pem"
SERVER_KEY_PATH = FIXTURE_DIR / "server.key"
CONFIG_PATH = FIXTURE_DIR / "config.json"


class VendorDataFixtureCharm(ops.CharmBase):
    """Run an HTTPS dynamic vendor-data fixture."""

    def __init__(self, framework: ops.Framework) -> None:
        super().__init__(framework)
        self.transfer = CertificateTransferProvides(self, "send-ca-cert")
        for event in (
            self.on.install,
            self.on.config_changed,
            self.on.start,
            self.on.update_status,
            self.on["send-ca-cert"].relation_joined,
            self.on["send-ca-cert"].relation_changed,
        ):
            self.framework.observe(event, self._on_event)
        self.framework.observe(self.on.get_ca_action, self._on_get_ca)

    def _on_event(self, event: ops.EventBase) -> None:
        self._configure()

    def _on_get_ca(self, event: ops.ActionEvent) -> None:
        if not CA_PATH.exists():
            event.fail("CA certificate is not available yet")
            return
        event.set_results({"ca": CA_PATH.read_text(encoding="utf-8")})

    def _configure(self) -> None:
        self.unit.status = ops.MaintenanceStatus("Configuring fixture")
        try:
            FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
            config = self._fixture_config()
            self._ensure_certificates(config)
            restart = self._write_config(config)
            restart = self._install_server() or restart
            self._install_service(restart=restart)
            self._update_transfer()
        except (
            OSError,
            ValueError,
            subprocess.CalledProcessError,
        ) as exc:
            logger.exception("Unable to configure vendor-data fixture")
            self.unit.status = ops.BlockedStatus(str(exc))
            return
        self._set_status()

    def _set_status(self) -> None:
        active = subprocess.run(
            ["systemctl", "is-active", "--quiet", SERVICE],
            check=False,
        ).returncode
        if active == 0:
            self.unit.status = ops.ActiveStatus("")
        else:
            self.unit.status = ops.BlockedStatus(
                f"{SERVICE} service is not running"
            )

    def _external_host(self) -> str:
        host = str(self.config.get("external-hostname") or "")
        if host:
            return host
        try:
            return str(self.unit.public_address)
        except ops.ModelError:
            return socket.gethostbyname(socket.gethostname())

    def _json_mapping(self, key: str) -> Dict[str, Any]:
        raw = str(self.config.get(key) or "{}")
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise ValueError(f"{key} is not valid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ValueError(f"{key} must be a JSON object")
        return value

    def _targets(self, key: str) -> List[str]:
        raw = str(self.config.get(key) or "")
        return [item.strip() for item in raw.split(",") if item.strip()]

    def _fixture_config(self) -> Dict[str, Any]:
        port = int(self.config.get("port") or 8443)
        if not 0 < port < 65536:
            raise ValueError("port must be between 1 and 65535")
        host = self._external_host()
        project_payloads = self._json_mapping("project-payloads")
        instance_payloads = self._json_mapping("instance-payloads")
        validity = int(self.config.get("ca-validity-days") or 365)
        if validity <= 0:
            raise ValueError("ca-validity-days must be positive")
        return {
            "port": port,
            "host": host,
            "validity_days": validity,
            "keystone_auth_url": str(
                self.config.get("keystone-auth-url") or ""
            ),
            "project_payloads": project_payloads,
            "instance_payloads": instance_payloads,
            "delay_seconds": int(self.config.get("delay-seconds") or 0),
            "delay_targets": self._targets("delay-targets"),
            "invalid_targets": self._targets("invalid-targets"),
            "cert_file": str(SERVER_CERT_PATH),
            "key_file": str(SERVER_KEY_PATH),
            "ca_file": str(CA_PATH),
        }

    def _sans(self, config: Dict[str, Any]) -> List[str]:
        sans: List[str] = []
        values = [config["host"]]
        try:
            values.append(str(self.unit.public_address))
        except ops.ModelError:
            pass
        for value in values:
            value = value.strip()
            if not value or value in ("None", "0.0.0.0"):
                continue
            try:
                ipaddress.ip_address(value)
            except ValueError:
                san = f"DNS:{value}"
            else:
                san = f"IP:{value}"
            if san not in sans:
                sans.append(san)
        if not sans:
            raise ValueError("unable to determine a certificate SAN")
        return sans

    def _ensure_certificates(self, config: Dict[str, Any]) -> None:
        host_marker = FIXTURE_DIR / "host"
        expected = f"{config['host']}:{config['validity_days']}"
        if (
            CA_PATH.exists()
            and SERVER_CERT_PATH.exists()
            and SERVER_KEY_PATH.exists()
            and host_marker.exists()
            and host_marker.read_text(encoding="utf-8").strip() == expected
        ):
            return
        self._run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-nodes",
                "-keyout",
                str(FIXTURE_DIR / "ca.key"),
                "-out",
                str(CA_PATH),
                "-days",
                str(config["validity_days"]),
                "-subj",
                "/CN=vendor-data-fixture-ca",
            ]
        )
        self._run(
            [
                "openssl",
                "req",
                "-newkey",
                "rsa:2048",
                "-sha256",
                "-nodes",
                "-keyout",
                str(SERVER_KEY_PATH),
                "-out",
                str(FIXTURE_DIR / "server.csr"),
                "-subj",
                f"/CN={config['host']}",
            ]
        )
        san_file = FIXTURE_DIR / "san.ext"
        san_file.write_text(
            "subjectAltName=" + ",".join(self._sans(config)) + "\n",
            encoding="utf-8",
        )
        self._run(
            [
                "openssl",
                "x509",
                "-req",
                "-in",
                str(FIXTURE_DIR / "server.csr"),
                "-CA",
                str(CA_PATH),
                "-CAkey",
                str(FIXTURE_DIR / "ca.key"),
                "-CAcreateserial",
                "-out",
                str(SERVER_CERT_PATH),
                "-days",
                str(config["validity_days"]),
                "-sha256",
                "-extfile",
                str(san_file),
            ]
        )
        (FIXTURE_DIR / "ca.key").chmod(0o600)
        SERVER_KEY_PATH.chmod(0o600)
        CA_PATH.chmod(0o644)
        SERVER_CERT_PATH.chmod(0o644)
        host_marker.write_text(expected, encoding="utf-8")

    def _write_config(self, config: Dict[str, Any]) -> bool:
        """Write the fixture configuration, returning True if it changed."""
        public = {
            key: config[key]
            for key in (
                "port",
                "keystone_auth_url",
                "project_payloads",
                "instance_payloads",
                "delay_seconds",
                "delay_targets",
                "invalid_targets",
                "cert_file",
                "key_file",
                "ca_file",
            )
        }
        content = json.dumps(public, indent=2, sort_keys=True)
        if (
            CONFIG_PATH.exists()
            and CONFIG_PATH.read_text(encoding="utf-8") == content
        ):
            return False
        CONFIG_PATH.write_text(content, encoding="utf-8")
        CONFIG_PATH.chmod(0o644)
        return True

    def _install_server(self) -> bool:
        """Install the server script, returning True if it changed."""
        source = Path(__file__).with_name("vendor_data_fixture_server.py")
        content = source.read_bytes()
        if SERVER_PATH.exists() and SERVER_PATH.read_bytes() == content:
            return False
        SERVER_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, SERVER_PATH)
        SERVER_PATH.chmod(0o755)
        return True

    def _install_service(self, restart: bool = False) -> None:
        """Install the systemd unit, restarting only when needed."""
        content = (
            "[Unit]\n"
            "Description=Vendor data HTTPS fixture\n"
            "After=network.target\n"
            "\n"
            "[Service]\n"
            "Type=simple\n"
            f"ExecStart=/usr/bin/python3 {SERVER_PATH} --config {CONFIG_PATH}\n"
            "Restart=on-failure\n"
            "User=root\n"
            "\n"
            "[Install]\n"
            "WantedBy=multi-user.target\n"
        )
        changed = (
            not UNIT_PATH.exists()
            or UNIT_PATH.read_text(encoding="utf-8") != content
        )
        if changed:
            UNIT_PATH.write_text(content, encoding="utf-8")
            UNIT_PATH.chmod(0o644)
            self._run(["systemctl", "daemon-reload"])
            self._run(["systemctl", "enable", SERVICE])
            self._run(["systemctl", "restart", SERVICE])
        elif restart:
            self._run(["systemctl", "restart", SERVICE])

    def _update_transfer(self) -> None:
        if not (
            CA_PATH.exists()
            and SERVER_CERT_PATH.exists()
            and SERVER_KEY_PATH.exists()
        ):
            return
        certificate = SERVER_CERT_PATH.read_text(encoding="utf-8")
        ca = CA_PATH.read_text(encoding="utf-8")
        for relation in self.model.relations.get("send-ca-cert") or []:
            self.transfer.set_certificate(
                certificate=certificate,
                ca=ca,
                chain=[],
                relation_id=relation.id,
            )

    def _run(self, command: List[str]) -> None:
        subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
        )


if __name__ == "__main__":
    ops.main(VendorDataFixtureCharm)
