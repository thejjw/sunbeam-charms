# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Test the unnumbered bridge input and OVN publication contract."""

import json
from unittest.mock import (
    Mock,
)

import ovn_bgp
import pytest


@pytest.fixture
def config():
    """Return a valid unnumbered configuration with one uplink."""
    return {
        "rack": "rack-a",
        "local-asn": 4200010000,
        "router-id": "10.0.0.1",
        "uplinks": [
            {
                "bridge": "br-bgp",
                "interface": "ens8",
                "peer": "4200000001@fe80::a",
            }
        ],
    }


def test_parse_bridge_config(config):
    """Accept a provisioned bridge with the declared uplink mapping."""
    assert (
        ovn_bgp.parse_bridge_config(
            json.dumps(config),
            "br-physnet1:physnet1:ens4 br-bgp:br-bgp:ens8:existing",
        )
        == config
    )


def test_rejects_configuration_for_wrong_uplink(config):
    """Reject a mapping for a different uplink."""
    with pytest.raises(ValueError, match="mapping.*missing"):
        ovn_bgp.parse_bridge_config(
            json.dumps(config), "br-bgp:br-bgp:ens4:existing"
        )


@pytest.mark.parametrize(
    ("bridges", "members", "address", "error"),
    [
        ("br-bgp", "ens8", {"family": "inet6", "local": "fe80::1"}, None),
        ("br-ex", "ens8", None, "missing from MicroOVN"),
        ("br-bgp", "ens9", None, "not attached"),
        ("br-bgp", "ens8", None, None),
        (
            "br-bgp",
            "ens8",
            {"family": "inet", "local": "192.0.2.1"},
            "non-link-local",
        ),
    ],
)
def test_validate_provisioned_bridge(
    config, monkeypatch, bridges, members, address, error
):
    """Validate bridge existence, port membership, and addressing."""
    responses = {
        ("microovn.ovs-vsctl", "list-br"): bridges,
        ("microovn.ovs-vsctl", "list-ifaces", "br-bgp"): members,
        ("ip", "-j", "addr", "show", "dev", "ens8"): '[{"addr_info": []}]',
        ("ip", "-j", "addr", "show", "dev", "br-bgp"): json.dumps(
            [{"addr_info": [address] if address else []}]
        ),
    }
    monkeypatch.setattr(ovn_bgp, "_run", lambda *args: responses[args])
    if error:
        with pytest.raises(ValueError, match=error):
            ovn_bgp.validate_host(config)
    else:
        ovn_bgp.validate_host(config)


def test_requires_existing_mapping(config):
    """Require an existing mapping for a provisioned bridge."""
    with pytest.raises(ValueError, match="mapping.*missing"):
        ovn_bgp.parse_bridge_config(json.dumps(config), "br-bgp:br-bgp:ens8")


def test_managed_mapping_requires_opt_in(config):
    """Accept managed mappings only in managed mode."""
    config["uplinks"][0]["mode"] = "managed"
    assert (
        ovn_bgp.parse_bridge_config(json.dumps(config), "br-bgp:br-bgp:ens8")
        == config
    )
    with pytest.raises(ValueError, match="mapping.*missing"):
        ovn_bgp.parse_bridge_config(
            json.dumps(config), "br-bgp:br-bgp:ens8:existing"
        )


def test_managed_bridge_netplan(config, monkeypatch, tmp_path):
    """Configure link-local addressing once for a managed bridge."""
    path = tmp_path / "ovn-bgp.yaml"
    config["uplinks"][0]["mode"] = "managed"
    command = Mock()
    monkeypatch.setattr(ovn_bgp, "NETPLAN_PATH", path)
    monkeypatch.setattr(ovn_bgp.ndr_peering, "_run", command)
    ovn_bgp.configure_managed_bridges(config)
    data = ovn_bgp.ndr_peering.yaml.safe_load(path.read_text())
    assert data["network"]["ethernets"]["br-bgp"]["link-local"] == ["ipv6"]
    assert data["network"]["ethernets"]["br-bgp"]["accept-ra"] is False
    command.assert_called_with("networkctl", "reconfigure", "br-bgp")
    command.reset_mock()
    ovn_bgp.configure_managed_bridges(config)
    command.assert_not_called()


def test_managed_bridge_preflight_rejects_an_enslaved_nic(
    config, monkeypatch, tmp_path
):
    """Reject a NIC with a master before provisioning."""
    config["uplinks"][0]["mode"] = "managed"
    monkeypatch.setattr(ovn_bgp, "NETPLAN_PATH", tmp_path / "ovn-bgp.yaml")
    responses = {
        ("microovn.ovs-vsctl", "list-br"): "",
        ("ip", "-j", "addr", "show", "dev", "ens8"): '[{"master":"bond0"}]',
    }
    monkeypatch.setattr(
        ovn_bgp, "_run", lambda *args, **kwargs: responses[args]
    )
    with pytest.raises(ValueError, match="already has a master"):
        ovn_bgp.validate_host(config, before_provisioning=True)
    responses[("ip", "-j", "addr", "show", "dev", "ens8")] = (
        '[{"addr_info":[]}]'
    )
    responses[("ip", "-j", "link", "show", "dev", "br-bgp")] = ""
    ovn_bgp.validate_host(config, before_provisioning=True)


def test_register_chassis_removes_legacy_bridge_peer(config, monkeypatch):
    """Remove legacy bridge markers when registering unnumbered attach."""
    run = Mock(side_effect=['"my-chassis"', '"4200000001@fe80::a"', "", ""])
    monkeypatch.setattr(ovn_bgp, "_run", run)
    ovn_bgp.register_chassis(config)

    assert run.call_args_list[2].args[-5:] == (
        "remove",
        "Bridge",
        "br-bgp",
        "external_ids",
        "microovn-bgp-peers",
    )
    assert (
        "external_ids:microovn-bgp-asn=4200010000"
        in run.call_args_list[2].args
    )
    run.assert_called_with(
        "microovn.ovn-sbctl",
        "set",
        "Chassis_Private",
        "my-chassis",
        "external_ids:neutron-bgp-bridges=br-bgp",
    )


@pytest.mark.parametrize("pending", [False, True])
def test_register_attach_markers_on_chassis_fabric_router_port(
    config, monkeypatch, pending
):
    """Publish attach intent once the fabric router port is ready."""
    router = "bgp-lr-my-chassis"
    port = "bgp-lrp-bgp-lr-my-chassis-to-bgp-ls-my-chassis-br-bgp"
    run = Mock(return_value='"my-chassis"')
    monkeypatch.setattr(ovn_bgp, "_run", run)
    northbound = Mock(
        side_effect=[
            [
                {
                    "ports": ["uuid", "lrp"],
                    "options": ["map", [["chassis", "my-chassis"]]],
                }
            ],
            [
                {
                    "_uuid": ["uuid", "lrp"],
                    "external_ids": ["map", []],
                    "mac": "00:00:5e:00:53:01",
                }
            ],
            [{"_uuid": ["uuid", "router-link"]}],
            [
                {
                    "ports": [
                        "set",
                        [["uuid", "router-link"], ["uuid", "localnet"]],
                    ]
                }
            ],
            [] if pending else [{"_uuid": ["uuid", "localnet"]}],
        ]
    )
    monkeypatch.setattr(ovn_bgp, "_northbound_rows", northbound)

    assert ovn_bgp.register_attach(config) is not pending
    northbound.assert_any_call(
        "ports,options", "find", "Logical_Router", f"name={router}"
    )
    if pending:
        assert run.call_count == 1
    else:
        run.assert_called_with(
            "microovn.ovn-nbctl",
            "--",
            "set",
            "Logical_Router_Port",
            port,
            "external_ids:microovn-bgp-attach=true",
            "external_ids:microovn-bgp-peers=4200000001@fe80::a",
        )


@pytest.fixture
def numbered_config(config):
    """Return a numbered configuration with an IPv4 peer."""
    config["peering-mode"] = "numbered"
    config["uplinks"][0].update(
        peer="4200000001@192.0.2.2",
        **{"local-address": "192.0.2.1/30"},
    )
    return config


def test_numbered_accepts_configured_or_unaddressed_bridge(
    numbered_config, monkeypatch
):
    """Accept a numbered bridge with the planned address or no IPv4 address."""
    assert (
        ovn_bgp.parse_bridge_config(
            json.dumps(numbered_config), "br-bgp:br-bgp:ens8:existing"
        )
        == numbered_config
    )
    responses = {
        ("microovn.ovs-vsctl", "list-br"): "br-bgp",
        ("microovn.ovs-vsctl", "list-ifaces", "br-bgp"): "ens8",
        ("ip", "-j", "addr", "show", "dev", "ens8"): '[{"addr_info":[]}]',
        ("ip", "-j", "addr", "show", "dev", "br-bgp"): (
            '[{"addr_info":[{"family":"inet","local":"192.0.2.1","prefixlen":30}]}]'
        ),
    }
    monkeypatch.setattr(ovn_bgp, "_run", lambda *args: responses[args])
    ovn_bgp.validate_host(numbered_config)
    responses[("ip", "-j", "addr", "show", "dev", "br-bgp")] = (
        '[{"addr_info":[]}]'
    )
    ovn_bgp.validate_host(numbered_config)


@pytest.mark.parametrize("anchor", ["br-bgp", "", "different-bridge"])
def test_numbered_only_marks_ovs_bridge_with_matching_anchor(
    numbered_config, monkeypatch, anchor
):
    """Publish a numbered peer only for the matching OVN anchor."""
    uplink = numbered_config["uplinks"][0]
    port = "bgp-peer-lrp"
    row = {
        "external_ids": ["map", []],
        "options": ["map", [["dynamic-routing-port-name", anchor]]],
    }
    monkeypatch.setattr(
        ovn_bgp, "_resolve_fabric_ports", lambda _: [(uplink, port, row)]
    )
    run = Mock()
    monkeypatch.setattr(ovn_bgp, "_run", run)
    if anchor == "br-bgp":
        assert ovn_bgp.register_bridge_peering(numbered_config)
        run.assert_called_once_with(
            "microovn.ovs-vsctl",
            "--",
            "set",
            "Bridge",
            "br-bgp",
            "external_ids:microovn-bgp-peers=4200000001@192.0.2.2",
        )
    elif not anchor:
        assert not ovn_bgp.register_bridge_peering(numbered_config)
        run.assert_not_called()
    else:
        with pytest.raises(ValueError, match="anchored to different-bridge"):
            ovn_bgp.register_bridge_peering(numbered_config)
        run.assert_not_called()


@pytest.mark.parametrize("ports_form", ["uuid", "set"])
def test_marks_neutron_flat_switch_with_localnet(monkeypatch, ports_form):
    """Mark the Neutron flat switch for either OVSDB port representation."""
    switch_id = "1990c4c8-1b55-488e-a3ac-2488716ad0ed"
    port_id = "22d113f7-1e62-4610-b386-2c8cee6b596c"
    port = ["uuid", port_id]
    ports = port if ports_form == "uuid" else ["set", [port]]
    switch_rows = {
        "headings": ["_uuid", "name", "external_ids", "ports"],
        "data": [
            [
                ["uuid", switch_id],
                "neutron-6dbb2080-f71b-47e3-95ab-3f5dca69fc1b",
                ["map", [["neutron:provnet-network-type", "flat"]]],
                ports,
            ],
            [
                ["uuid", "42b5f9a4-466b-44f1-b170-959bd194a3e5"],
                "bgp-ls-interconnect-neutron-6dbb2080-f71b-47e3-95ab-3f5dca69fc1b",
                ["map", [["neutron:provnet-network-type", "flat"]]],
                ports,
            ],
        ],
    }
    run = Mock(
        side_effect=[
            json.dumps(switch_rows),
            json.dumps(
                {
                    "headings": ["_uuid", "options"],
                    "data": [[port, ["map", [["network_name", "external"]]]]],
                }
            ),
            "",
        ]
    )
    monkeypatch.setattr(ovn_bgp, "_run", run)

    assert ovn_bgp.mark_provider("external")
    run.assert_called_with(
        "microovn.ovn-nbctl",
        "set",
        "Logical_Switch",
        switch_id,
        "external_ids:microovn-bgp-provider=true",
    )


@pytest.mark.parametrize(
    "localnet_state", ["absent", "other-physnet", "unattached", "ambiguous"]
)
def test_waits_for_selected_provider_or_reports_ambiguity(
    monkeypatch, localnet_state
):
    """Wait for the selected localnet port or reject multiple matches."""
    switches = [
        [
            ["uuid", f"9db10000-0000-0000-0000-{index:012d}"],
            f"neutron-00000000-0000-0000-0000-{index:012d}",
            ["map", [["neutron:provnet-network-type", "flat"]]],
            ["uuid", f"7ca10000-0000-0000-0000-{index:012d}"],
        ]
        for index in range(2 if localnet_state == "ambiguous" else 1)
    ]
    localnet = [
        [
            switch[3],
            [
                "map",
                [
                    [
                        "network_name",
                        (
                            "other"
                            if localnet_state == "other-physnet"
                            else "external"
                        ),
                    ]
                ],
            ],
        ]
        for switch in switches
        if localnet_state != "absent"
    ]
    if localnet_state == "unattached":
        localnet[0][0] = ["uuid", "c1da0000-0000-0000-0000-000000000000"]
    run = Mock(
        side_effect=[
            json.dumps(
                {
                    "headings": ["_uuid", "name", "external_ids", "ports"],
                    "data": switches,
                }
            ),
            json.dumps({"headings": ["_uuid", "options"], "data": localnet}),
        ]
    )
    monkeypatch.setattr(ovn_bgp, "_run", run)

    if localnet_state == "ambiguous":
        with pytest.raises(
            ValueError, match="Multiple Neutron flat provider switches on"
        ):
            ovn_bgp.mark_provider("external")
    else:
        assert not ovn_bgp.mark_provider("external")
    assert not any("set" in call.args for call in run.call_args_list)


def test_provider_mapping_waits_for_microovn_interconnect(monkeypatch):
    """Wait for MicroOVN to publish the provider interconnect mapping."""
    run = Mock(return_value='"br-bgp:br-bgp,physnet1:br-physnet1"')
    monkeypatch.setattr(ovn_bgp, "_run", run)

    assert not ovn_bgp.reconcile_provider_mappings()
    run.assert_called_once()


def test_provider_mapping_reconciles_duplicate_once(monkeypatch):
    """Reconcile duplicate provider mappings only once."""
    run = Mock(
        side_effect=[
            '"br-bgp:br-bgp,physnet1:br-physnet1,physnet1:microovn-ic"',
            "",
            '"br-bgp:br-bgp,physnet1:microovn-ic"',
            '"br-bgp:br-bgp,physnet1:microovn-ic"',
        ]
    )
    monkeypatch.setattr(ovn_bgp, "_run", run)

    assert ovn_bgp.reconcile_provider_mappings()
    assert ovn_bgp.reconcile_provider_mappings()
    assert [call.args for call in run.call_args_list].count(
        ("openstack-network-agents", "setup-bridge")
    ) == 1


def test_numbered_bridge_accepts_microovn_alias_but_not_other_ip(monkeypatch):
    """Allow the local host alias and reject unrelated IPv4 addresses."""
    addresses = Mock(
        side_effect=[
            {"198.18.1.1/30", "198.18.1.1/32"},
            {"198.18.1.1/32"},
            {"198.18.1.1/30", "198.18.1.2/32"},
        ]
    )
    monkeypatch.setattr(ovn_bgp, "_bridge_ipv4_addresses", addresses)
    ovn_bgp._validate_numbered_bridge("br-bgp", "198.18.1.1/30")
    ovn_bgp._validate_numbered_bridge("br-bgp", "198.18.1.1/30")
    with pytest.raises(ValueError, match="configured IPv4 address"):
        ovn_bgp._validate_numbered_bridge("br-bgp", "198.18.1.1/30")


@pytest.mark.parametrize("owner", [True, False])
def test_numbered_bridge_address_owner(monkeypatch, tmp_path, owner):
    """Keep owned Netplan addresses and provision missing addresses."""
    netplan = tmp_path / "92-sunbeam-ovn-bgp-numbered.yaml"
    monkeypatch.setattr(ovn_bgp, "NUMBERED_NETPLAN_PATH", netplan)
    monkeypatch.setattr(ovn_bgp, "NETWORKD_CONFIG", tmp_path)
    dropin = (
        tmp_path / "10-netplan-br-bgp.network.d" / "91-sunbeam-ovn-bgp.conf"
    )
    dropin.parent.mkdir()
    dropin.write_text(ovn_bgp.MANAGED_HEADER + "[Network]\n")
    netplan_bridge = {"openvswitch": {}}
    if owner:
        netplan_bridge["addresses"] = ["198.18.1.1/30"]
    run = Mock(return_value=json.dumps(netplan_bridge))
    monkeypatch.setattr(ovn_bgp, "_run", run)
    reconcile = Mock()
    monkeypatch.setattr(ovn_bgp.ndr_peering, "reconcile_interfaces", reconcile)

    ovn_bgp.configure_numbered_addresses(
        {
            "uplinks": [
                {
                    "bridge": "br-bgp",
                    "local-address": "198.18.1.1/30",
                    "peer": "4200000001@198.18.1.2",
                },
            ],
        }
    )

    managed = (
        {}
        if owner
        else {
            "br-bgp": {
                "addresses": ["198.18.1.1/32"],
                "routes": [{"to": "198.18.1.2/32", "scope": "link"}],
            },
        }
    )
    reconcile.assert_called_once_with(
        netplan, managed, header=ovn_bgp.MANAGED_HEADER, section="bridges"
    )
    assert not dropin.exists()
    run.assert_any_call("networkctl", "reconfigure", "br-bgp")
