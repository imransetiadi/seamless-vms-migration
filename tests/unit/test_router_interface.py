# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

import openstack
import unittest

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import (
    router_interface,
)


def sdk_router_interface():
    return openstack.network.v2.port.Port(
        **{
            "allowed_address_pairs": [],
            "binding_host_id": None,
            "binding_profile": None,
            "binding_vif_details": None,
            "binding_vif_type": None,
            "binding_vnic_type": "normal",
            "created_at": "2020-02-24T17:01:49Z",
            "data_plane_status": None,
            "description": "",
            "device_id": "uuid-test-router",
            "device_owner": "network:router_interface",
            "dns_assignment": None,
            "dns_domain": None,
            "dns_name": None,
            "extra_dhcp_opts": [],
            "fixed_ips": [
                {
                    "subnet_id": "uuid-test-subnet",
                    "ip_address": "192.168.0.10",
                },
            ],
            "is_admin_state_up": True,
            "is_port_security_enabled": True,
            "mac_address": "fa:16:3e:ab:cd:ef",
            "name": "",
            "network_id": "uuid-test-net",
            "project_id": "uuid-test-project",
            "propagate_uplink_status": None,
            "qos_network_policy_id": None,
            "qos_policy_id": None,
            "resource_request": None,
            "revision_number": 6,
            "security_group_ids": ["uuid-test-security-group"],
            "status": "ACTIVE",
            "trunk_details": None,
            "updated_at": "2020-02-24T17:02:05Z",
            "id": "uuid-test-router-interface",
            "tags": [],
        }
    )


def router_interface_refs():
    return {
        "device_id": "uuid-test-router",
        "device_ref": {
            "name": "test-router",
            "project_name": "test-project",
            "domain_name": "Default",
        },
        "fixed_ips": [
            {
                "subnet_id": "uuid-test-subnet",
                "ip_address": "192.168.0.10",
            },
        ],
        "fixed_ips_refs": [
            {
                "subnet_ref": {
                    "name": "test-subnet",
                    "project_name": "test-project",
                    "domain_name": "Default",
                },
                "ip_address": "192.168.0.10",
            },
        ],
        "network_id": "uuid-test-net",
        "network_ref": {
            "name": "test-net",
            "project_name": "test-project",
            "domain_name": "Default",
        },
    }


# "Disconnected" variant of Network resource where we make sure not to
# make requests using `conn`.
class RouterInterface(router_interface.RouterInterface):

    def _refs_from_ser(self, conn):
        return router_interface_refs()

    @staticmethod
    def _refs_from_sdk(conn, sdk_res):
        return router_interface_refs()


class TestRouterInterface(unittest.TestCase):

    def test_serialize_router_interface(self):
        rtr = RouterInterface.from_sdk(None, sdk_router_interface())
        params, info = rtr.params_and_info()

        self.assertEqual(rtr.type(), "openstack.network.RouterInterface")
        self.assertEqual(params["device_ref"]["name"], "test-router")
        self.assertEqual(params["device_owner"], "network:router_interface")
        self.assertEqual(
            params["fixed_ips_refs"],
            [
                {
                    "subnet_ref": {
                        "name": "test-subnet",
                        "project_name": "test-project",
                        "domain_name": "Default",
                    },
                    "ip_address": "192.168.0.10",
                },
            ],
        )
        self.assertEqual(params["network_ref"]["name"], "test-net")

        self.assertEqual(info["id"], "uuid-test-router-interface")

    def test_serialize_router_interface_distributed(self):
        sdk_rtr = sdk_router_interface()
        sdk_rtr["device_owner"] = "network:router_interface_distributed"
        rtr = RouterInterface.from_sdk(None, sdk_rtr)
        params, info = rtr.params_and_info()

        self.assertEqual(rtr.type(), "openstack.network.RouterInterface")
        self.assertEqual(params["device_ref"]["name"], "test-router")
        self.assertEqual(params["device_owner"], "network:router_interface_distributed")
        self.assertEqual(
            params["fixed_ips_refs"],
            [
                {
                    "subnet_ref": {
                        "name": "test-subnet",
                        "project_name": "test-project",
                        "domain_name": "Default",
                    },
                    "ip_address": "192.168.0.10",
                },
            ],
        )
        self.assertEqual(params["network_ref"]["name"], "test-net")

        self.assertEqual(info["id"], "uuid-test-router-interface")


class _Network(object):
    """A fake `conn.network`: the subnet's gateway, no port on the network yet, and the port a
    create returns as Neutron makes it outside a router - with the address of the network's SLAAC
    subnet added (lab finding #39, Seamless Migrate SDD 7.2)."""

    def __init__(self, gateway_ip, created_fixed_ips=None):
        self.gateway_ip = gateway_ip
        self.created_fixed_ips = created_fixed_ips
        self.calls = []

    def ports(self, **kwargs):
        return iter([])

    def get_subnet(self, subnet_id):
        return {"id": subnet_id, "gateway_ip": self.gateway_ip}

    def create_port(self, **kwargs):
        self.calls.append(("create_port", kwargs))
        return {
            "id": "uuid-new-port",
            "device_owner": "",
            "device_id": "",
            "fixed_ips": self.created_fixed_ips or kwargs["fixed_ips"],
        }

    def add_interface_to_router(self, router, **kwargs):
        self.calls.append(("add_interface_to_router", router, kwargs))

    def update_port(self, port_id, **kwargs):
        self.calls.append(("update_port", port_id, kwargs))
        return {
            "id": port_id,
            "device_owner": "network:router_interface",
            "device_id": "uuid-test-router",
            "fixed_ips": kwargs.get("fixed_ips"),
        }


class _Conn(object):
    def __init__(self, network):
        self.network = network


def _interface():
    return RouterInterface.from_sdk(None, sdk_router_interface())


class TestRouterInterfaceImport(unittest.TestCase):

    def test_an_interface_on_its_subnets_gateway_is_added_by_subnet(self):
        # a port created first is not yet the router's: on a SLAAC subnet Neutron refuses the
        # gateway address on it (400), and adds that subnet's address to any other port
        net = _Network(gateway_ip="192.168.0.10")
        self.assertTrue(_interface().create_or_update(_Conn(net)))
        self.assertEqual(
            net.calls,
            [
                (
                    "add_interface_to_router",
                    "uuid-test-router",
                    {"subnet_id": "uuid-test-subnet"},
                )
            ],
        )

    def test_an_ipv6_gateway_is_compared_as_an_address(self):
        refs = router_interface_refs()
        refs["fixed_ips"] = [
            {"subnet_id": "uuid-test-subnet6", "ip_address": "fd00:71:30:0::"}
        ]

        class V6(RouterInterface):
            def _refs_from_ser(self, conn):
                return refs

        net = _Network(gateway_ip="fd00:71:30::")
        V6.from_sdk(None, sdk_router_interface()).create_or_update(_Conn(net))
        self.assertEqual(
            net.calls,
            [
                (
                    "add_interface_to_router",
                    "uuid-test-router",
                    {"subnet_id": "uuid-test-subnet6"},
                )
            ],
        )

    def test_an_interface_off_the_gateway_keeps_only_its_own_addresses(self):
        slaac = {"subnet_id": "uuid-test-subnet6", "ip_address": "fd00:1::f816:3eff:feab:cdef"}
        own = {"subnet_id": "uuid-test-subnet", "ip_address": "192.168.0.10"}
        net = _Network(gateway_ip="192.168.0.1", created_fixed_ips=[own, slaac])
        self.assertTrue(_interface().create_or_update(_Conn(net)))
        self.assertEqual([c[0] for c in net.calls],
                         ["create_port", "add_interface_to_router", "update_port"])
        self.assertEqual(net.calls[1], ("add_interface_to_router", "uuid-test-router",
                                        {"port_id": "uuid-new-port"}))
        self.assertEqual(net.calls[2], ("update_port", "uuid-new-port", {"fixed_ips": [own]}))

    def test_an_interface_off_the_gateway_without_extra_addresses_is_not_updated(self):
        net = _Network(gateway_ip="192.168.0.1")
        _interface().create_or_update(_Conn(net))
        self.assertEqual([c[0] for c in net.calls], ["create_port", "add_interface_to_router"])

    def test_a_router_port_found_is_updated_to_its_own_addresses_alone(self):
        # a retry over an earlier import's port that Neutron gave a SLAAC address: Neutron
        # refuses network_id in a port update (400 "Cannot update read-only attribute")
        own = {"subnet_id": "uuid-test-subnet", "ip_address": "192.168.0.10"}
        slaac = {"subnet_id": "uuid-test-subnet6", "ip_address": "fd00:1::f816:3eff:feab:cdef"}
        found = sdk_router_interface()
        found["fixed_ips"] = [own, slaac]

        class Found(RouterInterface):
            @staticmethod
            def _refs_from_sdk(conn, sdk_res):
                refs = router_interface_refs()
                refs["fixed_ips_refs"] = [
                    {
                        "subnet_ref": {
                            "name": "test-subnet"
                            if ip["subnet_id"] == "uuid-test-subnet"
                            else ip["subnet_id"],
                            "project_name": "test-project",
                            "domain_name": "Default",
                        },
                        "ip_address": ip["ip_address"],
                    }
                    for ip in sdk_res["fixed_ips"]
                ]
                return refs

        net = _Network(gateway_ip="192.168.0.1")
        net.ports = lambda **kwargs: iter([found])
        self.assertTrue(Found.from_sdk(None, sdk_router_interface()).create_or_update(_Conn(net)))
        self.assertEqual(
            net.calls,
            [("update_port", "uuid-test-router-interface", {"fixed_ips": [own]})],
        )
