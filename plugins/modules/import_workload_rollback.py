#!/usr/bin/python

from __future__ import absolute_import, division, print_function

__metaclass__ = type

ANSIBLE_METADATA = {
    "metadata_version": "1.1",
    "status": ["preview"],
    "supported_by": "community",
}

DOCUMENTATION = r"""
---
module: import_workload_rollback

short_description: Roll back the destination side of a migrated workload

extends_documentation_fragment:
  - os_migrate.os_migrate.openstack

version_added: "1.1.0"

author: "Seamless Migrate contributors (!UNKNOWN)"

description:
  - "Deletes the destination server recorded as C(destination_server_id) in the
    workload's warm state file C({state_dir}/{source_server_id}.json) and
    clears the record, so a later cutover can create it again. When the file
    records no server, or Nova no longer has the recorded one, it deletes the
    single server named like the workload that holds one of the recorded
    volumes, attached through Nova and not to the destination conversion host:
    built from them, it is the migration's own even when Nova's answer to its
    create was lost. It fails if several such servers hold them."
  - "With I(delete_dest_volumes) the destination volumes are deleted too (the
    ones recorded in the warm state, or, for a workload without a state file,
    every volume attached to the deleted server), and the warm state is
    emptied: the file stays, holding no volume, pass or server, as the sign
    that the workload's migration recorded it (C(state_cleared)). A volume
    that is still attached to another server is detached only when that
    server is the destination conversion host (I(conversion_host)); otherwise
    it is kept and listed in C(kept_volume_ids). A pending source snapshot's
    record stays, so its temporary resources can be cleaned up with
    M(os_migrate.os_migrate.import_workload_warm_snapshot)."
  - "Then deletes the destination ports created through Neutron for the
    workload's ports (C(port_creation_mode=neutron)): Nova keeps them when it
    deletes their server, and a cutover can fail between creating them and
    creating the server. A port another server uses is kept."
  - "Starting the source server again is left to the caller."

options:
  data:
    description:
      - Data structure with server parameters as loaded from OS-Migrate workloads YAML file.
    required: true
    type: dict
  state_dir:
    description:
      - Directory of the warm state files, normally C({{ os_migrate_data_dir }}/workload_warm).
    required: true
    type: str
  delete_dest_volumes:
    description:
      - Also delete the destination volumes and empty the warm state.
    required: false
    default: false
    type: bool
  match_by_name:
    description:
      - When the workload has no warm state file at all (a workload migrated
        before anything was recorded for it), delete the only destination
        server whose name is exactly the workload's name. Fails if several
        servers have that name. With a state file, even an empty one, no
        server is taken by its name alone.
    required: false
    default: false
    type: bool
  dst_filters:
    description:
      - Additional filters for the destination server lookup by name (e.g. C(project_id)).
    required: false
    default: {}
    type: dict
  timeout:
    description:
      - Timeout for long running operations, in seconds.
    required: false
    default: 1800
    type: int
  conversion_host:
    description:
      - Name or ID of the destination conversion host. Volumes left attached
        to it by an interrupted pass are detached before deletion; volumes
        attached to any other server are kept.
    required: false
    type: str
  delete_ports:
    description:
      - Delete the destination ports created through Neutron for the
        workload's source ports. False for a cleanup that made no port, where
        an unbound port keyed to the source port may belong to another
        migration of the same VM.
    required: false
    default: true
    type: bool
"""

EXAMPLES = r"""
- name: Delete the destination server of a workload
  os_migrate.os_migrate.import_workload_rollback:
    cloud: dst
    data: "{{ item }}"
    state_dir: "{{ os_migrate_data_dir }}/workload_warm"
    delete_dest_volumes: "{{ os_migrate_rollback_delete_dest_volumes }}"
"""

RETURN = r"""
deleted_server_id:
  description: ID of the deleted destination server.
  returned: success
  type: str
  sample: 2d2afe57-ace5-4187-8fca-5f10f9059ba1
deleted_volume_ids:
  description: IDs of the deleted destination volumes.
  returned: success
  type: list
  elements: str
  sample: [3b7a57d7-8210-47f9-b592-a6627ae52d13]
kept_volume_ids:
  description: Destination volumes kept because another server than the conversion host uses them.
  returned: success
  type: list
  elements: str
  sample: []
deleted_port_ids:
  description: IDs of the deleted destination ports that were created through Neutron.
  returned: success
  type: list
  elements: str
  sample: [6f2b0c1e-2d0a-4f4e-9a55-0d1f8c3b7a21]
state_cleared:
  description:
    - Whether the workload's warm state record holds no destination volume, pass or server
      after the rollback. The file itself stays, as the sign that the workload's migration
      recorded it, so no later rollback takes a same-named server for the migration's.
  returned: success
  type: bool
  sample: true
"""

from ansible.module_utils.basic import AnsibleModule

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import os_auth
from ansible_collections.os_migrate.os_migrate.plugins.module_utils import server
from ansible_collections.os_migrate.os_migrate.plugins.module_utils.volume_common import (
    DEFAULT_TIMEOUT,
)
from ansible_collections.os_migrate.os_migrate.plugins.module_utils.warm_migration import (
    WarmRollback,
    WarmState,
)


def run_module():
    argument_spec = os_auth.openstack_full_argument_spec(
        data=dict(type="dict", required=True),
        state_dir=dict(type="str", required=True),
        delete_dest_volumes=dict(type="bool", default=False),
        match_by_name=dict(type="bool", default=False),
        dst_filters=dict(type="dict", default={}),
        timeout=dict(type="int", default=DEFAULT_TIMEOUT),
        conversion_host=dict(type="str", default=None),
        delete_ports=dict(type="bool", default=True),
    )

    module = AnsibleModule(argument_spec=argument_spec)
    params = module.params

    ser_server = server.Server.from_data(params["data"])
    server_id = ser_server.info()["id"]
    source_port_ids = [
        (port.get("_info") or {}).get("id") for port in ser_server.params().get("ports") or []
    ]
    try:
        state = WarmState.load(params["state_dir"], server_id)
    except ValueError as err:
        module.fail_json(msg=str(err))

    conn = os_auth.get_connection(module)
    try:
        result = WarmRollback(
            conn,
            state,
            server_name=ser_server.params().get("name"),
            match_by_name=params["match_by_name"],
            dst_filters=params["dst_filters"],
            timeout=params["timeout"],
            conversion_host=params["conversion_host"],
            source_port_ids=(
                [port_id for port_id in source_port_ids if port_id] if params["delete_ports"] else []
            ),
        ).run(delete_volumes=params["delete_dest_volumes"])
    except Exception as err:  # pylint: disable=broad-except
        module.fail_json(msg="Rollback of server %s failed: %s" % (server_id, err))

    module.exit_json(**result)


def main():
    os_auth.fail_readably(run_module)


if __name__ == "__main__":
    main()
