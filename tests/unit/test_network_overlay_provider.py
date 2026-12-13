"""Seamless Migrate SDD 7.2 (lab finding #21): an overlay network's segment is its cloud's own.

An admin credential exports a network's provider attributes - its type, physical network,
segmentation ID and segments -, and Neutron lets only an admin set them: a project credential's
import of a network an admin exported was refused (403). An overlay network's segment (geneve,
vxlan, gre) is allocated from its cloud's own ranges, so the source's means nothing at the
destination, which allocates one as it does for a network its project creates. A flat or VLAN
network's physical network is what it reaches: kept.
"""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import os
from unittest import mock

import pytest
import yaml

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import const, network
from ansible_collections.os_migrate.os_migrate.plugins.modules import import_network
from ansible_collections.os_migrate.os_migrate.tests.unit import fake_openstack as fake

PROVIDER = (
    "provider_network_type",
    "provider_physical_network",
    "provider_segmentation_id",
    "segments",
)
NO_REFS = {"qos_policy_id": None, "qos_policy_ref": None}
ROLE = os.path.join(os.path.dirname(__file__), os.pardir, os.pardir, "roles", "import_networks")


def exported(network_type, physical_network=None, segmentation_id="1995", segments=None):
    """A network as an admin credential exports it."""
    return {
        const.RES_TYPE: "openstack.network.Network",
        const.RES_PARAMS: {
            "availability_zone_hints": [],
            "description": "",
            "dns_domain": "",
            "is_admin_state_up": True,
            "is_default": None,
            "is_port_security_enabled": True,
            "is_router_external": False,
            "is_shared": False,
            "is_vlan_transparent": None,
            "mtu": 1442,
            "name": "app-net",
            "provider_network_type": network_type,
            "provider_physical_network": physical_network,
            "provider_segmentation_id": segmentation_id,
            "qos_policy_ref": None,
            "segments": segments,
            "tags": [],
        },
        const.RES_INFO: {"id": "src-net", "project_id": "src-project"},
    }


def vxlan_segment(segmentation_id):
    return {
        "provider:network_type": "vxlan",
        "provider:physical_network": None,
        "provider:segmentation_id": segmentation_id,
    }


@pytest.mark.parametrize(
    "data",
    [
        exported("geneve"),
        exported("vxlan"),
        exported("gre"),
        exported(None, segmentation_id=None, segments=[vxlan_segment(7), vxlan_segment(8)]),
    ],
    ids=["geneve", "vxlan", "gre", "overlay-segments"],
)
def test_an_overlay_networks_provider_attributes_are_left_to_the_destination(data):
    net = network.Network.from_data(data)
    assert net.drop_overlay_provider_attributes() is True
    sdk_params = net._to_sdk_params(NO_REFS)
    assert [p for p in PROVIDER if p in sdk_params] == []
    assert (sdk_params["name"], sdk_params["mtu"]) == ("app-net", 1442)

    # the destination's network of that name, with a segment of its own, is already right
    theirs = exported("geneve", segmentation_id="77")
    assert net._needs_update(network.Network.from_data(theirs)) is False
    theirs[const.RES_PARAMS]["description"] = "changed"
    assert net._needs_update(network.Network.from_data(theirs)) is True


@pytest.mark.parametrize(
    "data",
    [
        exported("flat", physical_network="physnet1", segmentation_id=None),
        exported("vlan", physical_network="physnet1", segmentation_id="101"),
        exported(None, segmentation_id=None, segments=[vxlan_segment(7), {
            "provider:network_type": "vlan",
            "provider:physical_network": "physnet1",
            "provider:segmentation_id": 101,
        }]),
        # a project credential's export: no provider attribute to drop
        exported(None, segmentation_id=None),
    ],
    ids=["flat", "vlan", "mixed-segments", "unexported"],
)
def test_a_physical_or_unexported_networks_provider_attributes_are_kept(data):
    net = network.Network.from_data(data)
    assert net.drop_overlay_provider_attributes() is False
    sdk_params = net._to_sdk_params(NO_REFS)
    params = data[const.RES_PARAMS]
    assert {p: sdk_params.get(p) for p in PROVIDER} == {
        p: params[p] for p in PROVIDER if params[p] is not None
    } | {p: None for p in PROVIDER if params[p] is None}


def _import(data, **options):
    conn = mock.MagicMock()
    conn.network.find_network.return_value = None
    conn.network.create_network.return_value = fake.Obj(id="dst-net", tags=[])
    args = dict({"cloud": "dst", "data": data}, **options)
    result = fake.run_module(import_network, args, conn)
    assert result["_exit_code"] in (None, 0), result
    [call] = conn.network.create_network.call_args_list
    return call.kwargs


def test_import_network_creates_an_overlay_network_without_its_segment_when_asked():
    created = _import(exported("geneve"), overlay_provider_attributes=False)
    assert [p for p in PROVIDER if p in created] == []
    assert created["name"] == "app-net"
    # upstream's behaviour by default: every exported attribute
    created = _import(exported("geneve"))
    assert (created["provider_network_type"], created["provider_segmentation_id"]) == (
        "geneve",
        "1995",
    )


def test_the_import_networks_role_passes_its_overlay_provider_attributes_variable():
    with open(os.path.join(ROLE, "defaults", "main.yml")) as f:
        defaults = yaml.safe_load(f)
    with open(os.path.join(ROLE, "tasks", "main.yml")) as f:
        tasks = yaml.safe_load(f)
    assert defaults["os_migrate_networks_overlay_provider_attributes"] is True
    [task] = [t for t in tasks if "os_migrate.os_migrate.import_network" in t]
    assert task["os_migrate.os_migrate.import_network"]["overlay_provider_attributes"] == (
        "{{ os_migrate_networks_overlay_provider_attributes }}"
    )
