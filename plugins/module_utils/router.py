# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

try:
    import openstack
    HAS_OPENSTACK = True
    OPENSTACK_SDK_ROUTER = openstack.network.v2.router.Router
except ImportError:
    HAS_OPENSTACK = False
    OPENSTACK_SDK_ROUTER = None

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import (
    common,
    const,
    reference,
    osm_resource,
)


def gateway_network_id(conn, ref):
    """ID of the destination network a router's external gateway goes to (Seamless Migrate
    SDD 7.2, lab finding #10 of 2026-12-12): the network of `ref`'s name in `ref`'s project,
    as every other network reference is looked up; else - that project lacks it or does not
    exist here - the only external network of that name the credential sees. Which project
    owns an external network is each cloud's own choice (`service` on a Kolla cloud, `admin`
    on RHOSO), so the source's seldom names the destination's.

    Raises: openstack's ResourceNotFound when neither finds one, DuplicateResource when the
    credential sees more than one external network of that name
    """
    network_id = reference.network_id(conn, ref, required=False)
    if network_id:
        return network_id
    return conn.network.find_network(
        ref["name"], ignore_missing=False, is_router_external=True
    )["id"]


class Router(osm_resource.Resource):

    resource_type = const.RES_TYPE_ROUTER
    sdk_class = OPENSTACK_SDK_ROUTER

    info_from_sdk = [
        "availability_zones",
        "created_at",
        "external_gateway_info",
        "flavor_id",
        "id",
        "project_id",
        "revision_number",
        "routes",
        "status",
        "updated_at",
    ]
    params_from_sdk = [
        "availability_zone_hints",
        "description",
        "is_admin_state_up",
        "is_distributed",
        "is_ha",
        "name",
        "tags",
    ]
    sdk_params_from_params = [x for x in params_from_sdk if x not in ["tags"]]
    params_from_refs = [
        "external_gateway_refinfo",
        "flavor_ref",
    ]
    sdk_params_from_refs = [
        "external_gateway_info",
        "flavor_id",
    ]
    skip_falsey_sdk_params = [
        "availability_zone_hints",
    ]

    @classmethod
    def from_sdk(cls, conn, sdk_resource):
        obj = super(Router, cls).from_sdk(conn, sdk_resource)
        obj._sort_param("availability_zone_hints")
        obj._sort_info("availability_zones")
        return obj

    @staticmethod
    def _create_sdk_res(conn, sdk_params):
        return conn.network.create_router(**sdk_params)

    @staticmethod
    def _find_sdk_res(conn, name_or_id, filters=None):
        return conn.network.find_router(name_or_id, **(filters or {}))

    def _hook_after_update(self, conn, sdk_res, is_create):
        common.neutron_set_tags(conn, sdk_res, self.params()["tags"])

    @staticmethod
    def _refs_from_sdk(conn, sdk_res):
        refs = {}
        refs["external_gateway_info"] = sdk_res["external_gateway_info"]
        refs["flavor_id"] = sdk_res["flavor_id"]

        def _external_gateway_refinfo(conn, egi):
            if egi is None:
                return None

            egni = {}
            egni["network_ref"] = reference.network_ref(conn, egi["network_id"])
            # We currently do not put external_fixed_ips into params:
            # * As a tenant we cannot fetch subnet_name for a subnet in a public
            #   net, so we do not request a particular public IP for the router
            #   when recreating it. It may be worth circling back if there is a way
            #   to try and preserve the IPs.
            return egni

        refs["external_gateway_refinfo"] = _external_gateway_refinfo(
            conn, sdk_res["external_gateway_info"]
        )
        refs["flavor_ref"] = reference.network_flavor_ref(conn, sdk_res["flavor_id"])

        return refs

    def _refs_from_ser(self, conn):
        refs = {}
        params = self.params()
        refs["external_gateway_refinfo"] = params["external_gateway_refinfo"]
        refs["flavor_ref"] = params["flavor_ref"]

        def _external_gateway_info(conn, egni):
            if egni is None:
                return None

            egi = {}
            egi["network_id"] = gateway_network_id(conn, egni["network_ref"])
            return egi

        refs["external_gateway_info"] = _external_gateway_info(
            conn, params["external_gateway_refinfo"]
        )
        refs["flavor_id"] = reference.network_flavor_id(conn, params["flavor_ref"])

        return refs

    @staticmethod
    def _update_sdk_res(conn, sdk_res, sdk_params):
        return conn.network.update_router(sdk_res, **sdk_params)
