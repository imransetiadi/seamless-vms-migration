# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

try:
    import openstack
    HAS_OPENSTACK = True
    OPENSTACK_SDK_FLOATING_IP = openstack.network.v2.floating_ip.FloatingIP
except ImportError:
    HAS_OPENSTACK = False
    OPENSTACK_SDK_FLOATING_IP = None
import time

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import (
    exc,
    const,
    reference,
    osm_resource,
)
from ansible_collections.os_migrate.os_migrate.plugins.module_utils.server_port import (
    credential_roles,
)

# the owners of a router's interface ports that Neutron's get_router_for_floatingip takes
# (neutron-lib ROUTER_INTERFACE_OWNERS, 2023.1 to master): an HA router's own
# network:router_ha_interface and a centralized SNAT port route no floating IP (SDD 6.6)
ROUTER_INTERFACE_OWNERS = (
    "network:router_interface",
    "network:ha_router_replicated_interface",
    "network:router_interface_distributed",
)


def server_floating_ips(conn, server_ports):
    sdk_fips = []

    # Typically a server will have one or a few ports, while there can
    # be many listable FIPs. It is expected to be better to query FIPs
    # attached to a given port, rather than to query all FIPs visible
    # to the user and filter them on client side.
    for port in server_ports:
        port_fips = list(conn.network.ips(port_id=port.info()["id"]))
        sdk_fips.extend(port_fips)

    return sdk_fips


def _gateway_network_ids(conn, router):
    """The networks a router's gateway ports are on, as Neutron's get_router_for_floatingip
    finds them (SDD 6.6): its ports owned by network:router_gateway - every gateway, with
    Neutron's gateway multihoming too, where the token may list them - and the network of
    its external_gateway_info, the first gateway, which the router's own project sees."""
    networks = {
        sdk_port["network_id"]
        for sdk_port in conn.network.ports(
            device_id=router["id"], device_owner="network:router_gateway"
        )
    }
    gateway = router.get("external_gateway_info")
    if gateway and gateway.get("network_id"):
        networks.add(gateway["network_id"])
    return networks


class ServerFloatingIP(osm_resource.Resource):

    resource_type = const.RES_TYPE_SERVER_FLOATING_IP
    sdk_class = OPENSTACK_SDK_FLOATING_IP

    info_from_sdk = [
        "created_at",
        "floating_network_id",
        "id",
        "port_id",
        "qos_policy_id",
        "router_id",
        "tags",
        "updated_at",
    ]
    params_from_sdk = [
        "description",
        "dns_domain",
        "dns_name",
        "fixed_ip_address",
        "floating_ip_address",
    ]
    params_from_refs = [
        "floating_network_ref",
        "qos_policy_ref",
    ]
    sdk_params_from_params = [
        "description",
        "dns_domain",
        "dns_name",
        "fixed_ip_address",
    ]
    sdk_params_from_refs = [
        "floating_network_id",
        "qos_policy_id",
    ]

    def create_or_update(self, conn, filters=None):
        raise exc.Unsupported(
            "Direct ServerFloatingIP.create_or_update call is unsupported."
        )

    def create(self, conn, sdk_srv, mode):
        mode_choices = ["auto", "skip", "new", "existing"]
        if mode not in mode_choices:
            raise exc.UnexpectedChoice("floating_ip_mode", mode_choices, mode)

        my_port = self._find_my_server_port(conn, sdk_srv)
        if mode == "skip":
            self.outcome = "skipped"
            return None
        # A re-run finishing a server it created before (SDD §6.5) keeps the
        # floating IP already on the port for this fixed address: never a second.
        on_port = list(
            conn.network.ips(
                port_id=my_port["id"],
                fixed_ip_address=self.params()["fixed_ip_address"],
            )
        )
        if on_port:
            self.outcome = "kept"
            return on_port[0]

        if mode == "existing":
            self.outcome = "attached"
            return self._attach_existing(conn, my_port, sdk_srv, required=True)
        elif mode == "new":
            self.outcome = "created"
            return self._create_new(conn, my_port, sdk_srv)
        elif mode == "auto":
            return self._create_auto(conn, my_port, sdk_srv)

    def _create_auto(self, conn, my_port, sdk_srv):
        attached = self._attach_existing(conn, my_port, sdk_srv, required=False)
        if attached:
            self.outcome = "attached"
            return attached
        else:
            self.outcome = "created"
            return self._create_new(conn, my_port, sdk_srv)

    def report(self, sdk_fip):
        """What `create` did with this floating IP (Seamless Migrate SDD 7.2, plan task N6b):
        the source's address, its fixed IP, the outcome - kept, attached, created or skipped -
        and the destination floating IP's address, None when skipped."""
        params = self.params()
        outcome = getattr(self, "outcome", None)
        new_address = None
        if sdk_fip is not None:
            new_address = sdk_fip.get("floating_ip_address")
            if new_address is None and outcome == "attached":
                # attached by its address: the source's
                new_address = params.get("floating_ip_address")
        return {
            "address": params.get("floating_ip_address"),
            "fixed_ip_address": params.get("fixed_ip_address"),
            "outcome": outcome,
            "new_address": new_address,
        }

    def _create_new(self, conn, my_port, sdk_srv):
        sdk_params = self._to_sdk_params(self._refs_from_ser(conn))
        sdk_params["port_id"] = my_port["id"]
        return conn.network.create_ip(**sdk_params)

    def _attach_existing(self, conn, my_port, sdk_srv, required=False):
        existing = self._find_specified_detached_floating_ip(conn, required=required)
        if existing:
            conn.network.update_ip(existing, port_id=my_port["id"])
            return existing
        return None

    def dst_errors(self, conn, mode, server_ports=()):
        """What would make the import fail on this floating IP after the source stops,
        looked up now as `create` will look it up (SDD 6.6): the detached floating IP it
        attaches, or the network (and QoS policy) of the one it creates, and the route
        Neutron associates either through (lab finding #13): a router with an interface on
        the subnet of the server port's fixed IP and its gateway on that floating IP's
        network (`_route_refusal`). `server_ports` are the server's ports (ServerPort, as
        exported); the one holding the floating IP's fixed IP is the port it goes to.

        Returns: list of strings (error messages), empty when the import can proceed
        """
        params = self.params()
        where = "floating IP {0} on network '{1}'".format(
            params.get("floating_ip_address"),
            (params.get("floating_network_ref") or {}).get("name"),
        )
        try:
            attached = None
            if mode in ("auto", "existing"):
                attached = self._find_specified_detached_floating_ip(
                    conn, required=mode == "existing"
                )
            if attached:
                network_id = attached["floating_network_id"]
            elif mode in ("auto", "new"):
                network_id = self._refs_from_ser(conn)["floating_network_id"]
            else:  # skip
                return []
        except (
            exc.InconsistentState,
            exc.CannotConverge,
            osm_resource.OPENSTACK_EXC.ResourceFailure,
            osm_resource.OPENSTACK_EXC.ResourceNotFound,
            osm_resource.OPENSTACK_EXC.DuplicateResource,
        ) as e:
            return [f"Destination prerequisites not met: {where}: {e}"]
        refused = self._route_refusal(conn, server_ports, network_id)
        if refused:
            return [f"Destination prerequisites not met: {where}: {refused}"]
        return []

    def _route_refusal(self, conn, server_ports, external_network_id):
        """Why Neutron would refuse to associate this floating IP, on the network
        `external_network_id`, with its port, or None (SDD 6.6, lab finding #13).

        Neutron's get_router_for_floatingip (2023.1 to master) takes any project's router
        that has an interface (ROUTER_INTERFACE_OWNERS) on the subnet of the port's fixed
        IP and a gateway port on the floating IP's network, for a new floating IP and for
        one associated later alike, and otherwise refuses it
        (ExternalGatewayForFloatingIPNotFound): after Nova created the server, the source
        stopped. Its lookup is no project's, so a router of the credential's project
        whose gateway is on an admin's external network counts. The check refuses only
        what it sees whole: every port of the subnet's network (an admin's token, or the
        credential's own network) and every router of those interfaces. A router it may
        not see, or another project's network seen without the admin role, leaves the
        route to Neutron. None too when no exported port holds the fixed IP, or its port's
        references do not resolve: the port's own check, and the control plane's NIC
        override rule (SDD 7.2), report those.
        """
        address = self.params().get("fixed_ip_address")
        port = next((p for p in server_ports if p.holds_address(address)), None)
        found = port.dst_subnet(conn, address) if port is not None else None
        if found is None:
            return None
        network_id, subnet = found
        router_ids = sorted(
            {
                sdk_port["device_id"]
                for sdk_port in conn.network.ports(
                    network_id=network_id, fixed_ips=[f"subnet_id={subnet['id']}"]
                )
                if sdk_port.get("device_owner") in ROUTER_INTERFACE_OWNERS
                and any(
                    ip.get("subnet_id") == subnet["id"] for ip in sdk_port["fixed_ips"] or []
                )
            }
        )
        unseen = False
        for router_id in router_ids:
            router = conn.network.find_router(router_id, ignore_missing=True)
            if router is None:
                unseen = True
            elif external_network_id in _gateway_network_ids(conn, router):
                return None
        if unseen:
            return None
        # a token lists every port of its own project's networks; of another project's, an
        # admin's alone
        owner = conn.network.get_network(network_id)["project_id"]
        if owner != conn.current_project_id and "admin" not in credential_roles(conn):
            return None
        return (
            f"no router has both an interface on subnet {subnet['id']} ({subnet['cidr']}), "
            f"which holds fixed IP {address}, and its gateway on network {external_network_id}, "
            "so Neutron would refuse to associate the floating IP after the server is created "
            "(ExternalGatewayForFloatingIPNotFound); add the subnet to such a router"
        )

    def _find_my_server_port(self, conn, sdk_srv, delay=5, retries=5):
        params = self.params()
        for try_number in range(retries):
            srv_ports = conn.network.ports(device_id=sdk_srv["id"])
            for port in srv_ports:
                port_fixed_ips = [item["ip_address"] for item in port["fixed_ips"]]
                if params["fixed_ip_address"] in port_fixed_ips:
                    return port

            # wait and retry
            time.sleep(delay)

        # still failing after max retries
        raise exc.CannotConverge(
            f"Floating IP for server '{sdk_srv['name']}' ('{sdk_srv['id']}') is meant to attach "
            f"to a port with fixed IP '{params['fixed_ip_address']}', but no such port was found "
            "on that server."
        )

    def _find_specified_detached_floating_ip(self, conn, required=False):
        fip_address = self.params()["floating_ip_address"]
        query = {"floating_ip_address": fip_address}
        fips = list(conn.network.ips(**query))
        if len(fips) == 1:
            fip = fips[0]
        elif len(fips) > 1:
            raise exc.InconsistentState(
                f"More than one floating IP found with address {fip_address}"
            )
        elif required:  # but not found
            raise exc.CannotConverge(
                f"No floating IPs found with address {fip_address}"
            )
        else:  # not found and not required
            return None

        if fip["port_id"] is not None:
            raise exc.CannotConverge(
                f"Floating IP with address {fip_address} is already"
                f"attached to port {fip['port_id']}"
            )
        return fip

    @staticmethod
    def _refs_from_sdk(conn, sdk_res):
        refs = {}
        refs["floating_network_id"] = sdk_res["floating_network_id"]
        refs["floating_network_ref"] = reference.network_ref(
            conn, sdk_res["floating_network_id"]
        )
        refs["qos_policy_id"] = sdk_res["qos_policy_id"]
        refs["qos_policy_ref"] = reference.qos_policy_ref(
            conn, sdk_res["qos_policy_id"]
        )
        return refs

    def _refs_from_ser(self, conn):
        refs = {}
        refs["floating_network_ref"] = self.params()["floating_network_ref"]
        refs["floating_network_id"] = reference.network_id(
            conn, self.params()["floating_network_ref"]
        )
        refs["qos_policy_ref"] = self.params()["qos_policy_ref"]
        refs["qos_policy_id"] = reference.qos_policy_id(
            conn, self.params()["qos_policy_ref"]
        )
        return refs
