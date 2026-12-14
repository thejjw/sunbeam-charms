# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Configure the host and OVN inputs for MicroOVN BGP."""

from __future__ import (
    annotations,
)

import ipaddress
import json
import re
import subprocess
from contextlib import (
    suppress,
)
from pathlib import (
    Path,
)
from uuid import (
    UUID,
)

import ndr_peering
import yaml

NETPLAN_PATH = Path("/etc/netplan/91-sunbeam-ovn-bgp.yaml")
MANAGED_HEADER = (
    "# Managed by the openstack-network-agents charm for OVN BGP.\n"
)
NUMBERED_NETPLAN_PATH = Path("/etc/netplan/92-sunbeam-ovn-bgp-numbered.yaml")
NETWORKD_CONFIG = Path("/etc/systemd/network")
IFNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,14}")


def _run(*args: str, check: bool = True) -> str:
    return subprocess.run(
        args, check=check, capture_output=True, text=True, timeout=30
    ).stdout.strip()


def _local_bridge_mappings() -> list[tuple[str, str]]:
    mappings = _run(
        "microovn.ovs-vsctl",
        "get",
        "Open_vSwitch",
        ".",
        "external_ids:ovn-bridge-mappings",
    ).strip('"')
    pairs = []
    for mapping in mappings.split(","):
        network, _, bridge = mapping.strip().partition(":")
        if network and bridge:
            pairs.append((network, bridge))
    return pairs


def reconcile_provider_mappings() -> bool:
    """Wait for MicroOVN to claim the provider mapping and reconcile duplicates."""
    mappings = _local_bridge_mappings()
    providers = {
        network for network, bridge in mappings if bridge == "microovn-ic"
    }
    if not providers:
        return False
    desired = [(network, "microovn-ic") for network in sorted(providers)]
    current = sorted(
        mapping for mapping in mappings if mapping[0] in providers
    )
    if current == desired:
        return True
    _run("openstack-network-agents", "setup-bridge")
    return (
        sorted(
            mapping
            for mapping in _local_bridge_mappings()
            if mapping[0] in providers
        )
        == desired
    )


def _validate_uplink(
    uplink: dict, numbered: bool, mapping: str | None, seen: set[str]
) -> None:
    required = {"bridge", "interface", "peer"}
    if numbered:
        required.add("local-address")
    if not isinstance(uplink, dict) or set(uplink) - {"mode"} != required:
        raise ValueError("Invalid BGP uplink declaration")
    bridge, interface = (uplink[key] for key in ("bridge", "interface"))
    if not all(
        isinstance(name, str) and IFNAME.fullmatch(name)
        for name in (bridge, interface)
    ):
        raise ValueError("Invalid BGP bridge or interface name")
    if bridge in (interface, "microovn-ic") or seen.intersection(
        (bridge, interface)
    ):
        raise ValueError("BGP bridges and uplinks must be distinct")
    seen.update((bridge, interface))
    mode = uplink.get("mode", "existing")
    if mode not in ("existing", "managed"):
        raise ValueError("Invalid BGP bridge provisioning mode")
    if numbered and mode != "existing":
        raise ValueError("Numbered BGP requires a provisioned OVS bridge")
    expected_mapping = f"{bridge}:{bridge}:{interface}"
    if mode == "existing":
        expected_mapping += ":existing"
    if mapping is not None and expected_mapping not in mapping.split():
        raise ValueError(f"The network agent mapping for {bridge} is missing")


def _parse_peer(
    peer: str, asn: int
) -> tuple[int, ipaddress.IPv4Address | ipaddress.IPv6Address]:
    if not isinstance(peer, str):
        raise ValueError("BGP peer must be a string")
    peer_asn, _, peer_address = peer.partition("@")
    address = ipaddress.ip_address(peer_address)
    if not (
        peer_asn.isascii()
        and peer_asn.isdecimal()
        and 1 <= int(peer_asn) <= 4294967294
        and int(peer_asn) != asn
    ):
        raise ValueError(f"Invalid BGP peer ASN in {peer!r}")
    return int(peer_asn), address


def _numbered_addresses(
    uplink: dict, address: ipaddress.IPv4Address | ipaddress.IPv6Address
) -> tuple[ipaddress.IPv4Interface, ipaddress.IPv4Address]:
    local = ipaddress.IPv4Interface(uplink["local-address"])
    if (
        not isinstance(address, ipaddress.IPv4Address)
        or address == local.ip
        or address.is_unspecified
        or address.is_loopback
        or address.is_multicast
        or address.is_reserved
    ):
        raise ValueError(f"Invalid numbered peer {uplink['peer']!r}")
    return local, address


def parse_bridge_config(raw: str, mapping: str | None = None) -> dict:
    """Validate BGP bridge declarations and their agent mappings."""
    config = json.loads(raw)
    if not isinstance(config, dict) or set(config) - {"peering-mode"} != {
        "rack",
        "local-asn",
        "router-id",
        "uplinks",
    }:
        raise ValueError("Invalid BGP bridge configuration")
    peering_mode = config.get("peering-mode", "unnumbered")
    if peering_mode not in ("numbered", "unnumbered"):
        raise ValueError("Invalid BGP peering mode")
    numbered = peering_mode == "numbered"
    rack = config["rack"]
    asn = config["local-asn"]
    if not isinstance(rack, str) or not rack.strip():
        raise ValueError("A BGP rack is required")
    if type(asn) is not int or not 1 <= asn <= 4294967294:
        raise ValueError("Invalid BGP local ASN")
    config["router-id"] = str(ipaddress.IPv4Address(config["router-id"]))
    uplinks = config["uplinks"]
    if not isinstance(uplinks, list) or not uplinks:
        raise ValueError("At least one BGP bridge is required")
    seen = set()
    local_ips = set()
    peer_ips = set()
    for uplink in uplinks:
        _validate_uplink(uplink, numbered, mapping, seen)
        peer_asn, address = _parse_peer(uplink["peer"], asn)
        if numbered:
            local, address = _numbered_addresses(uplink, address)
            if local.ip in local_ips or address in peer_ips:
                raise ValueError(
                    "Numbered uplinks must use distinct local and peer IPs"
                )
            local_ips.add(local.ip)
            peer_ips.add(address)
            uplink["local-address"] = str(local)
        elif not isinstance(address, ipaddress.IPv6Address) or (
            not address.is_link_local or address.scope_id
        ):
            raise ValueError(f"Invalid unnumbered peer {uplink['peer']!r}")
        uplink["peer"] = f"{peer_asn}@{address}"
    return config


def validate_host(config: dict, *, before_provisioning: bool = False) -> None:
    """Validate adopted bridges and ports before provisioning managed bridges."""
    if before_provisioning and any(
        uplink.get("mode") == "managed" for uplink in config["uplinks"]
    ):
        ndr_peering.managed_fragment(
            NETPLAN_PATH, required=True, header=MANAGED_HEADER
        )
    bridges = set(_run("microovn.ovs-vsctl", "list-br").splitlines())
    for uplink in config["uplinks"]:
        bridge, interface = uplink["bridge"], uplink["interface"]
        managed = uplink.get("mode") == "managed"
        if before_provisioning and managed and bridge not in bridges:
            _validate_unnumbered_interface(interface, require_unattached=True)
            if _run("ip", "-j", "link", "show", "dev", bridge, check=False):
                raise ValueError(
                    f"Interface {bridge} already exists outside MicroOVN OVS"
                )
            continue
        if bridge not in bridges:
            raise ValueError(
                f"Provisioned bridge {bridge} is missing from MicroOVN's OVS database. "
                "Verify that the host provisioning uses the same OVS instance."
            )
        members = _run(
            "microovn.ovs-vsctl", "list-ifaces", bridge
        ).splitlines()
        if interface not in members:
            raise ValueError(
                f"{interface} is not attached to {bridge} in MicroOVN's OVS"
            )
        _validate_unnumbered_interface(interface)
        if address := uplink.get("local-address"):
            _validate_numbered_bridge(bridge, address)
        else:
            _validate_unnumbered_interface(bridge)


def _bridge_ipv4_addresses(device: str) -> set[str]:
    links = json.loads(_run("ip", "-j", "addr", "show", "dev", device))
    return {
        f"{address['local']}/{address['prefixlen']}"
        for link in links
        for address in link.get("addr_info", [])
        if address["family"] == "inet"
    }


def _validate_numbered_bridge(device: str, expected: str) -> None:
    """Reject an unexpected IPv4 address and allow an unaddressed bridge."""
    ipv4 = _bridge_ipv4_addresses(device)
    host_prefix = f"{ipaddress.IPv4Interface(expected).ip}/32"
    if ipv4 - {expected, host_prefix}:
        raise ValueError(
            f"{device} must use the configured IPv4 address {expected}"
        )


def _numbered_bridge_config(
    uplink: dict, previous_addresses: list[str]
) -> dict | None:
    bridge = uplink["bridge"]
    expected = uplink["local-address"]
    host_prefix = f"{ipaddress.IPv4Interface(expected).ip}/32"
    netplan = yaml.safe_load(_run("netplan", "get", f"bridges.{bridge}"))
    if not isinstance(netplan, dict) or "openvswitch" not in netplan:
        raise ValueError(f"{bridge} must be an OVS bridge defined in Netplan")
    # Netplan merges address lists. Exclude our own previous contribution
    # before deciding whether MAAS or the operator has configured IPv4.
    external = []
    for address in netplan.get("addresses", []):
        if isinstance(address, dict):
            address = next(iter(address))
        interface = ipaddress.ip_interface(address)
        if interface.version == 4:
            external.append(str(interface))
    for address in previous_addresses:
        if address in external:
            external.remove(address)
    if external:
        if external not in ([expected], [host_prefix]):
            raise ValueError(f"{bridge} has unexpected Netplan IPv4 addresses")
        return None
    peer = uplink["peer"].split("@", 1)[1]
    return {
        "addresses": [host_prefix],
        "routes": [{"to": f"{peer}/32", "scope": "link"}],
    }


def configure_numbered_addresses(config: dict) -> None:
    """Keep existing Netplan addresses and fill only unaddressed bridges."""
    previous = ndr_peering.managed_fragment(
        NUMBERED_NETPLAN_PATH, required=True, header=MANAGED_HEADER
    )
    previous_bridges = (
        yaml.safe_load(previous)["network"]["bridges"] if previous else {}
    )
    managed = {}
    legacy = {}
    for uplink in config["uplinks"]:
        bridge = uplink["bridge"]
        previous_addresses = previous_bridges.get(bridge, {}).get(
            "addresses", []
        )
        if bridge_config := _numbered_bridge_config(
            uplink, previous_addresses
        ):
            managed[bridge] = bridge_config
        dropin = (
            NETWORKD_CONFIG
            / f"10-netplan-{bridge}.network.d"
            / "91-sunbeam-ovn-bgp.conf"
        )
        if contents := ndr_peering.managed_fragment(
            dropin, required=True, header=MANAGED_HEADER
        ):
            legacy[bridge] = (dropin, contents)

    try:
        for dropin, _ in legacy.values():
            dropin.unlink()
        ndr_peering.reconcile_interfaces(
            NUMBERED_NETPLAN_PATH,
            managed,
            header=MANAGED_HEADER,
            section="bridges",
        )
        reconfigure = sorted(
            legacy.keys() | (previous_bridges.keys() - managed.keys())
        )
        if reconfigure:
            _run("networkctl", "reload")
            _run("networkctl", "reconfigure", *reconfigure)
    except (ValueError, OSError, subprocess.SubprocessError):
        with suppress(OSError, subprocess.SubprocessError):
            for dropin, contents in legacy.values():
                ndr_peering.write_fragment(dropin, contents)
            ndr_peering.write_fragment(NUMBERED_NETPLAN_PATH, previous)
            _run("netplan", "generate")
            _run("networkctl", "reload")
        raise


def _validate_unnumbered_interface(
    device: str, *, require_unattached: bool = False
) -> None:
    links = json.loads(_run("ip", "-j", "addr", "show", "dev", device))
    if not links:
        raise ValueError(f"Interface {device} is missing from the host")
    if require_unattached and links[0].get("master"):
        raise ValueError(
            f"Cannot use {device} for BGP because it already has a master"
        )
    addresses = links[0].get("addr_info", [])
    if any(
        address["family"] != "inet6"
        or not ipaddress.IPv6Address(address["local"]).is_link_local
        for address in addresses
    ):
        raise ValueError(f"{device} carries a non-link-local address")


def configure_managed_bridges(config: dict) -> None:
    """Configure link-local addressing on OVS interfaces created by the snap."""
    ethernets = {
        uplink["bridge"]: {
            "match": {"name": uplink["bridge"]},
            "renderer": "networkd",
            "dhcp4": False,
            "dhcp6": False,
            "accept-ra": False,
            "link-local": ["ipv6"],
        }
        for uplink in config["uplinks"]
        if uplink.get("mode") == "managed"
    }
    ndr_peering.reconcile_interfaces(
        NETPLAN_PATH, ethernets, header=MANAGED_HEADER
    )


def _local_chassis() -> str:
    chassis = _run(
        "microovn.ovs-vsctl",
        "get",
        "Open_vSwitch",
        ".",
        "external_ids:system-id",
    ).strip('"')
    if not chassis or chassis == "[]":
        raise ValueError("MicroOVN has no local chassis system ID")
    return chassis


def register_chassis(config: dict) -> None:
    """Register fabric bridges so Neutron creates the chassis router ports."""
    chassis = _local_chassis()
    legacy_bridges = []
    for uplink in config["uplinks"]:
        bridge = uplink["bridge"]
        peer = _run(
            "microovn.ovs-vsctl",
            "--if-exists",
            "get",
            "Bridge",
            bridge,
            "external_ids:microovn-bgp-peers",
        ).strip('"')
        if peer in ("", "[]"):
            continue
        if peer != uplink["peer"]:
            raise ValueError(f"{bridge} already has a different BGP peer")
        if config.get("peering-mode") != "numbered":
            legacy_bridges.append(bridge)

    ovs = [
        "microovn.ovs-vsctl",
        "set",
        "Open_vSwitch",
        ".",
        f"external_ids:microovn-bgp-asn={config['local-asn']}",
        f"external_ids:microovn-bgp-router-id={config['router-id']}",
        f"external_ids:microovn-bgp-rack={json.dumps(config['rack'])}",
    ]
    for bridge in legacy_bridges:
        ovs.extend(
            (
                "--",
                "remove",
                "Bridge",
                bridge,
                "external_ids",
                "microovn-bgp-peers",
            )
        )
    _run(*ovs)
    bridges = ",".join(uplink["bridge"] for uplink in config["uplinks"])
    _run(
        "microovn.ovn-sbctl",
        "set",
        "Chassis_Private",
        chassis,
        f"external_ids:neutron-bgp-bridges={bridges}",
    )


def _northbound_rows(columns: str, *command: str) -> list[dict]:
    data = json.loads(
        _run(
            "microovn.ovn-nbctl",
            "--format=json",
            f"--columns={columns}",
            *command,
        )
    )
    return [
        dict(zip(data["headings"], row, strict=True)) for row in data["data"]
    ]


def _uuid_set(value: list) -> set[str]:
    return {item[1] for item in value[1]} if value[0] == "set" else {value[1]}


def _fabric_switch_has_localnet(port: str, bridge: str) -> bool:
    links = _northbound_rows(
        "_uuid",
        "find",
        "Logical_Switch_Port",
        "type=router",
        f"options:router-port={port}",
    )
    if not links:
        return False
    if len(links) != 1:
        raise ValueError(f"BGP uplink {port} has multiple switch ports")
    link = links[0]["_uuid"][1]
    switches = _northbound_rows(
        "ports", "find", "Logical_Switch", f"ports{{>=}}{link}"
    )
    if not switches:
        return False
    if len(switches) != 1:
        raise ValueError(f"BGP uplink {port} has multiple fabric switches")
    localnets = _northbound_rows(
        "_uuid",
        "find",
        "Logical_Switch_Port",
        "type=localnet",
        f"options:network_name={bridge}",
    )
    fabric_ports = _uuid_set(switches[0]["ports"])
    return any(row["_uuid"][1] in fabric_ports for row in localnets)


def _resolve_fabric_ports(config: dict) -> list[tuple[dict, str, dict]] | None:
    """Find the chassis router ports for the selected bridges."""
    chassis = _local_chassis()
    router = f"bgp-lr-{chassis}"
    routers = _northbound_rows(
        "ports,options", "find", "Logical_Router", f"name={router}"
    )
    if not routers:
        return None
    if (
        len(routers) != 1
        or dict(routers[0]["options"][1]).get("chassis") != chassis
    ):
        raise ValueError(
            f"Neutron BGP router {router} is not pinned to {chassis}"
        )
    router_ports = _uuid_set(routers[0]["ports"])

    ports = []
    for uplink in config["uplinks"]:
        bridge = uplink["bridge"]
        port = f"bgp-lrp-{router}-to-bgp-ls-{chassis}-{bridge}"
        rows = _northbound_rows(
            "_uuid,external_ids,mac,options",
            "find",
            "Logical_Router_Port",
            f"name={port}",
        )
        if not rows:
            return None
        if len(rows) != 1 or rows[0]["_uuid"][1] not in router_ports:
            raise ValueError(f"BGP uplink {port} does not belong to {router}")
        if not re.fullmatch(
            r"(?:[0-9a-fA-F]{2}:){5}[0-9a-fA-F]{2}", rows[0]["mac"]
        ):
            raise ValueError(
                f"BGP uplink {port} needs an explicit MAC address"
            )
        if not _fabric_switch_has_localnet(port, bridge):
            return None
        ports.append((uplink, port, rows[0]))
    return ports


def register_attach(config: dict) -> bool:
    """Mark the Neutron fabric router ports for unnumbered attach."""
    if config.get("peering-mode") == "numbered":
        raise ValueError("Router-port attach requires unnumbered BGP")
    ports = _resolve_fabric_ports(config)
    if ports is None:
        return False
    commands = ["microovn.ovn-nbctl"]
    for uplink, port, row in ports:
        peer = uplink["peer"]
        external_ids = dict(row["external_ids"][1])
        if external_ids.get("microovn-bgp-peers", peer) != peer or (
            external_ids.get("microovn-bgp-attach", "true") != "true"
        ):
            raise ValueError(
                f"BGP uplink {port} already has different attach intent"
            )
        commands.extend(
            (
                "--",
                "set",
                "Logical_Router_Port",
                port,
                "external_ids:microovn-bgp-attach=true",
                f"external_ids:microovn-bgp-peers={peer}",
            )
        )
    _run(*commands)
    return True


def register_bridge_peering(config: dict) -> bool:
    """Publish numbered peers after Neutron has set the bridge anchors."""
    if config.get("peering-mode") != "numbered":
        raise ValueError("Bridge peering requires numbered BGP")
    ports = _resolve_fabric_ports(config)
    if ports is None:
        return False
    commands = ["microovn.ovs-vsctl"]
    for uplink, port, row in ports:
        bridge = uplink["bridge"]
        if dict(row["external_ids"][1]).get("microovn-bgp-attach") == "true":
            raise ValueError(
                f"BGP uplink {port} already uses router-port attach"
            )
        port_name = dict(row["options"][1]).get("dynamic-routing-port-name")
        if not port_name:
            return False
        if port_name != bridge:
            raise ValueError(
                f"BGP uplink {port} is anchored to {port_name}, expected {bridge}"
            )
        commands.extend(
            (
                "--",
                "set",
                "Bridge",
                bridge,
                f"external_ids:microovn-bgp-peers={uplink['peer']}",
            )
        )
    _run(*commands)
    return True


def _is_neutron_flat_switch(row: dict) -> bool:
    if not row["name"].startswith("neutron-"):
        return False
    network_id = row["name"].removeprefix("neutron-")
    try:
        if str(UUID(network_id)) != network_id:
            return False
    except ValueError:
        return False
    return (
        dict(row["external_ids"][1]).get("neutron:provnet-network-type")
        == "flat"
    )


def mark_provider(physnet: str) -> bool:
    """Mark the Neutron flat switch with a localnet port on the selected physnet."""
    switches = [
        row
        for row in _northbound_rows(
            "_uuid,name,external_ids,ports", "list", "Logical_Switch"
        )
        if _is_neutron_flat_switch(row)
    ]

    if not switches:
        return False

    localnet_ids = {
        row["_uuid"][1]
        for row in _northbound_rows(
            "_uuid,options", "find", "Logical_Switch_Port", "type=localnet"
        )
        if dict(row["options"][1]).get("network_name") == physnet
    }
    matches = []
    for switch in switches:
        if _uuid_set(switch["ports"]) & localnet_ids:
            matches.append(switch)

    if len(matches) > 1:
        names = ", ".join(sorted(switch["name"] for switch in matches))
        raise ValueError(
            f"Multiple Neutron flat provider switches on {physnet!r}: {names}"
        )
    if not matches:
        return False

    _run(
        "microovn.ovn-nbctl",
        "set",
        "Logical_Switch",
        matches[0]["_uuid"][1],
        "external_ids:microovn-bgp-provider=true",
    )
    return True
