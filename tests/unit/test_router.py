# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

import openstack
import unittest
from unittest import mock

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import router


def sdk_router():
    return openstack.network.v2.router.Router(
        availability_zone_hints=["nova", "zone2"],
        availability_zones=["nova", "zone3"],
        created_at="2020-02-26T15:50:55Z",
        description="test router",
        external_gateway_info={
            "network_id": "uuid-test-external-net",
            "external_fixed_ips": [
                {"subnet_id": "uuid-test-external-subnet", "ip_address": "172.24.4.79"},
                {
                    "subnet_id": "uuid-test-external-subnet-ipv6",
                    "ip_address": "2001:db8::1",
                },
            ],
            "enable_snat": True,
        },
        flavor_id="uuid-test-network-flavor",
        id="uuid-test-net",
        is_admin_state_up=True,
        is_distributed=True,
        is_ha=True,
        name="test-router",
        project_id="uuid-test-project",
        revision_number=3,
        routes=[
            {"destination": "192.168.50.0/24", "nexthop": "10.0.0.50"},
            {"destination": "192.168.50.0/24", "nexthop": "10.0.0.51"},
        ],
        status="ACTIVE",
        updated_at="2020-02-26T15:51:00Z",
    )


def router_refs():
    return {
        "external_gateway_refinfo": {
            "network_ref": {
                "name": "test-external-net",
                "project_name": "test-project",
                "domain_name": "Default",
            },
            "external_fixed_ips": [
                {
                    "subnet_ref": {
                        "name": "test-external-subnet",
                        "project_name": "test-project",
                        "domain_name": "Default",
                    },
                    "ip_address": "172.24.4.79",
                },
                {
                    "subnet_ref": {
                        "name": "test-external-subnet-ipv6",
                        "project_name": "test-project",
                        "domain_name": "Default",
                    },
                    "ip_address": "2001:db8::1",
                },
            ],
            "enable_snat": True,
        },
        "external_gateway_info": {
            "network_id": "uuid-test-external-net",
            "external_fixed_ips": [
                {"subnet_id": "uuid-test-external-subnet", "ip_address": "172.24.4.79"},
                {
                    "subnet_id": "uuid-test-external-subnet-ipv6",
                    "ip_address": "2001:db8::1",
                },
            ],
            "enable_snat": True,
        },
        "flavor_ref": {
            "name": "test-network-flavor",
            "project_name": "test-project",
            "domain_name": "Default",
        },
        "flavor_id": "uuid-test-network-flavor",
    }


# "Disconnected" variant of Network resource where we make sure not to
# make requests using `conn`.
class Router(router.Router):

    def _refs_from_ser(self, conn):
        return router_refs()

    @staticmethod
    def _refs_from_sdk(conn, sdk_res):
        return router_refs()


class TestRouter(unittest.TestCase):

    def test_serialize_router(self):
        rtr = Router.from_sdk(None, sdk_router())  # conn=None
        params, info = rtr.params_and_info()

        self.assertEqual(rtr.type(), "openstack.network.Router")
        self.assertEqual(params["availability_zone_hints"], ["nova", "zone2"])
        self.assertEqual(params["description"], "test router")
        self.assertEqual(params["is_admin_state_up"], True)
        self.assertEqual(params["is_distributed"], True)
        self.assertEqual(params["is_ha"], True)
        self.assertEqual(params["name"], "test-router")
        self.assertEqual(
            params["external_gateway_refinfo"],
            {
                "network_ref": {
                    "name": "test-external-net",
                    "project_name": "test-project",
                    "domain_name": "Default",
                },
                "external_fixed_ips": [
                    {
                        "subnet_ref": {
                            "name": "test-external-subnet",
                            "project_name": "test-project",
                            "domain_name": "Default",
                        },
                        "ip_address": "172.24.4.79",
                    },
                    {
                        "subnet_ref": {
                            "name": "test-external-subnet-ipv6",
                            "project_name": "test-project",
                            "domain_name": "Default",
                        },
                        "ip_address": "2001:db8::1",
                    },
                ],
                "enable_snat": True,
            },
        )
        self.assertEqual(params["flavor_ref"]["name"], "test-network-flavor")
        self.assertEqual(params["tags"], [])

        self.assertEqual(info["availability_zones"], ["nova", "zone3"])
        self.assertEqual(info["created_at"], "2020-02-26T15:50:55Z")
        self.assertEqual(
            info["external_gateway_info"],
            {
                "network_id": "uuid-test-external-net",
                "external_fixed_ips": [
                    {
                        "subnet_id": "uuid-test-external-subnet",
                        "ip_address": "172.24.4.79",
                    },
                    {
                        "subnet_id": "uuid-test-external-subnet-ipv6",
                        "ip_address": "2001:db8::1",
                    },
                ],
                "enable_snat": True,
            },
        )
        self.assertEqual(info["flavor_id"], "uuid-test-network-flavor")
        self.assertEqual(info["project_id"], "uuid-test-project")
        self.assertEqual(info["revision_number"], 3)
        self.assertEqual(
            info["routes"],
            [
                {"destination": "192.168.50.0/24", "nexthop": "10.0.0.50"},
                {"destination": "192.168.50.0/24", "nexthop": "10.0.0.51"},
            ],
        )
        self.assertEqual(info["status"], "ACTIVE")
        self.assertEqual(info["updated_at"], "2020-02-26T15:51:00Z")


# kolla-src's lab-router of lab finding #10 (2026-12-12): its gateway on `public`, which the
# source cloud's `service` project owns; RHOSO's `public` is its `admin` project's.
SOURCE_GATEWAY_REF = {"name": "public", "project_name": "service", "domain_name": "Default"}


def _destination(in_project=None, external=(), project="uuid-service"):
    """A destination whose project named as the reference's (`service`, `project` its id, None
    when Keystone has none) holds the network `in_project` (or none), and whose credential
    sees the external networks `external`, all named `public`."""
    conn = mock.Mock()
    conn.identity.find_domain.return_value = {"id": "uuid-default"}
    conn.identity.find_project.return_value = {"id": project} if project else None

    def find_network(name, ignore_missing=True, **query):
        if query.get("is_router_external"):
            found = list(external)
        else:
            assert query == {"project_id": project}, query
            found = [in_project] if in_project else []
        if len(found) > 1:
            raise openstack.exceptions.DuplicateResource(
                f"More than one Network exists with the name '{name}'."
            )
        if not found:
            if ignore_missing:
                return None
            raise openstack.exceptions.ResourceNotFound(f"No Network found for {name}")
        return found[0]

    conn.network.find_network.side_effect = find_network
    return conn


class TestRouterGateway(unittest.TestCase):
    """Seamless Migrate SDD 7.2, lab finding #10: the destination network of a pre-staged
    router's external gateway."""

    def test_gateway_network_in_the_references_project_is_used(self):
        conn = _destination(
            in_project={"id": "uuid-service-public"}, external=[{"id": "uuid-admin-public"}]
        )
        self.assertEqual(
            router.gateway_network_id(conn, SOURCE_GATEWAY_REF), "uuid-service-public"
        )

    def test_gateway_network_of_another_project_is_the_only_external_one_of_its_name(self):
        conn = _destination(external=[{"id": "uuid-admin-public"}])
        self.assertEqual(
            router.gateway_network_id(conn, SOURCE_GATEWAY_REF), "uuid-admin-public"
        )
        conn.network.find_network.assert_called_with(
            "public", ignore_missing=False, is_router_external=True
        )

    def test_gateway_network_whose_project_is_missing_here_is_found_by_name(self):
        conn = _destination(external=[{"id": "uuid-admin-public"}], project=None)
        self.assertEqual(
            router.gateway_network_id(conn, SOURCE_GATEWAY_REF), "uuid-admin-public"
        )

    def test_gateway_network_found_nowhere_is_not_found(self):
        conn = _destination()
        with self.assertRaises(openstack.exceptions.ResourceNotFound):
            router.gateway_network_id(conn, SOURCE_GATEWAY_REF)

    def test_gateway_network_among_several_external_ones_of_its_name_is_refused(self):
        conn = _destination(external=[{"id": "uuid-public-1"}, {"id": "uuid-public-2"}])
        with self.assertRaises(openstack.exceptions.DuplicateResource):
            router.gateway_network_id(conn, SOURCE_GATEWAY_REF)

    def test_import_puts_the_gateway_on_another_projects_external_network(self):
        rtr = router.Router.from_data(
            {
                "type": "openstack.network.Router",
                "params": {
                    "name": "lab-router",
                    "external_gateway_refinfo": {"network_ref": dict(SOURCE_GATEWAY_REF)},
                    "flavor_ref": None,
                },
            }
        )
        conn = _destination(external=[{"id": "uuid-admin-public"}])
        refs = rtr._refs_from_ser(conn)
        self.assertEqual(refs["external_gateway_info"], {"network_id": "uuid-admin-public"})
