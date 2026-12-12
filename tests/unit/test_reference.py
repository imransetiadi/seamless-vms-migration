# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function

__metaclass__ = type

import unittest
from unittest import mock

import openstack

from ansible_collections.os_migrate.os_migrate.plugins.module_utils import reference


def _conn_without_project():
    """A destination whose Keystone has no project named as the reference's."""
    conn = mock.Mock()
    conn.identity.find_domain.return_value = {"id": "uuid-default"}
    conn.identity.find_project.return_value = None
    return conn


SERVICE_PUBLIC = {"name": "public", "project_name": "service", "domain_name": "Default"}


class TestReference(unittest.TestCase):

    def test_user_id_with_auth(self):
        ref = {
            "project_name": None,
            "name": "%auth%",
            "domain_name": "%auth%",
        }
        conn = mock.Mock()
        conn.current_user_id = "current_user_id"
        self.assertEqual(reference.user_id(conn, ref), "current_user_id")
        self.assertEqual(reference.user_id(conn, ref, none_if_auth=True), None)

    def test_user_ref_with_auth(self):
        expected_ref = {
            "project_name": None,
            "name": "%auth%",
            "domain_name": "%auth%",
        }
        conn = mock.Mock()
        conn.current_user_id = "current_user_id"
        self.assertEqual(reference.user_ref(conn, "current_user_id"), expected_ref)

    # Seamless Migrate SDD 7.2, lab finding #10 of 2026-12-12: a reference whose project the
    # destination lacks names no resource there - before, the lookup subscripted Keystone's None.
    def test_network_id_in_a_project_missing_here_is_none_when_not_required(self):
        conn = _conn_without_project()
        self.assertIsNone(reference.network_id(conn, SERVICE_PUBLIC, required=False))
        conn.network.find_network.assert_not_called()

    def test_network_id_in_a_project_missing_here_is_not_found_when_required(self):
        conn = _conn_without_project()
        with self.assertRaises(openstack.exceptions.ResourceNotFound) as caught:
            reference.network_id(conn, SERVICE_PUBLIC)
        self.assertIn("service", str(caught.exception))
        conn.network.find_network.assert_not_called()

    def test_image_id_in_a_project_missing_here_is_none_when_not_required(self):
        conn = _conn_without_project()
        ref = {"name": "img", "project_name": "service", "domain_name": "Default"}
        self.assertIsNone(reference.image_id(conn, ref, required=False))
        conn.image.images.assert_not_called()
