"""A module signs in before its first call, and one whose sign-in Keystone refuses fails with the cloud's
name and Keystone's status, never a traceback (Seamless Migrate SDD 7.1, lab finding #41): an application
credential that expired in the middle of a warm pass made auth_info, and a module of the pass, die with
"MODULE FAILURE: No start of json char found", the reason cut off in the traceback's tail. The modules
here are the real ones on the real openstacksdk and keystoneauth, signing in at a Keystone in the test
process. A module whose connection drops names the error by its class and its words (SDD 7.2, lab finding
#47)."""

from __future__ import absolute_import, division, print_function

__metaclass__ = type

import contextlib
import copy
import io
import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import pytest

from ansible_collections.os_migrate.os_migrate.plugins.modules import (
    auth_info as auth_info_module,
)
from ansible_collections.os_migrate.os_migrate.plugins.modules import (
    import_network as import_network_module,
)
from ansible_collections.os_migrate.os_migrate.plugins.modules import (
    import_security_group_rule as import_security_group_rule_module,
)
from ansible_collections.os_migrate.os_migrate.tests.unit.test_network import (
    serialized_network,
)
from ansible_collections.os_migrate.os_migrate.tests.unit.test_security_group_rule import (
    serialized_security_group_rule,
)

#: the application credential's id: Keystone's 404 names it, a failure here never does
CREDENTIAL_ID = "0f1e2d3c4b5a69788796a5b4c3d2e1f0"

TOKEN = {
    "token": {
        "methods": ["application_credential"],
        "expires_at": "2099-01-01T00:00:00.000000Z",
        "issued_at": "2026-12-15T19:21:00.000000Z",
        "user": {"id": "user-tc01", "name": "tc01-user", "domain": {"id": "default", "name": "Default"}},
        "project": {"id": "project-tc01", "name": "tc01-a", "domain": {"id": "default", "name": "Default"}},
        "roles": [{"id": "role-member", "name": "member"}],
        "catalog": [],
    }
}

#: what Keystone answers a sign-in it refuses, by status: an expired or revoked credential (401), a
#: deleted one (404, naming its id), and a Keystone that cannot serve (503)
REFUSALS = {
    401: "The request you have made requires authentication.",
    404: "Could not find Application Credential: %s." % CREDENTIAL_ID,
    503: "Service Unavailable",
}


class _Keystone(BaseHTTPRequestHandler):
    """Keystone's POST /v3/auth/tokens: the token - its catalog the server's ``catalog`` -, or the
    server's ``status`` with its error."""

    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self.server.posts.append(self.path)
        status = self.server.status
        if status == 201:
            body = copy.deepcopy(TOKEN)
            body["token"]["catalog"] = self.server.catalog
            headers = {"X-Subject-Token": "synthetic-token"}
        else:
            body = {"error": {"code": status, "title": "refused", "message": REFUSALS[status]}}
            headers = {}
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # pylint: disable=arguments-differ
        pass


@pytest.fixture
def keystone():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Keystone)
    server.status, server.posts, server.catalog = 201, [], []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


def _clouds(tmp_path, monkeypatch, port):
    """A clouds.yaml whose cloud ``dst`` signs in with an application credential at ``port``, as a
    Seamless run's does (SDD 7.2, 27.4)."""
    path = tmp_path / "clouds.yaml"
    path.write_text(
        "clouds:\n"
        "  dst:\n"
        "    auth_type: v3applicationcredential\n"
        "    auth:\n"
        "      auth_url: http://127.0.0.1:%d/v3\n"
        "      application_credential_id: %s\n"
        "      application_credential_secret: synthetic-not-a-secret\n"
        "    region_name: regionOne\n" % (port, CREDENTIAL_ID)
    )
    monkeypatch.setenv("OS_CLIENT_CONFIG_FILE", str(path))
    for name in ("OS_CLOUD", "http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY"):
        monkeypatch.delenv(name, raising=False)


def _run(module, args):
    """The module's main() in this process, its connection its own: the JSON it printed, with
    ``_exit_code``."""
    from ansible.module_utils import basic

    try:
        from ansible.module_utils.testing import patch_module_args
    except ImportError:  # ansible-core < 2.19

        def patch_module_args(module_args):
            payload = json.dumps({"ANSIBLE_MODULE_ARGS": module_args}).encode()
            return mock.patch.object(basic, "_ANSIBLE_ARGS", payload)

    stdout = io.StringIO()
    with contextlib.ExitStack() as stack:
        stack.enter_context(patch_module_args(args))
        stack.enter_context(mock.patch.object(sys, "stdout", stdout))
        try:
            module.main()
            code = None
        except SystemExit as exit_info:
            code = exit_info.code
    result = json.loads(stdout.getvalue())
    result["_exit_code"] = code
    return result


@pytest.mark.parametrize(
    "status, phrase",
    [(401, "401 Unauthorized"), (404, "404 Not Found")],
    ids=["expired", "deleted"],
)
def test_auth_info_names_the_cloud_whose_sign_in_keystone_refuses(
    keystone, tmp_path, monkeypatch, status, phrase
):
    """SDD 7.1 (lab finding #41): the prelude's auth_info with a credential that expired (Keystone
    answers 401) or was deleted (404) since the step signed in fails as a module does - its msg
    names the cloud and Keystone's status -, not with a traceback; Keystone's message, which names
    a deleted credential's id, stays out of it."""
    keystone.status = status
    _clouds(tmp_path, monkeypatch, keystone.server_address[1])
    result = _run(auth_info_module, {"cloud": "dst"})
    assert result["_exit_code"] == 1 and result["failed"] is True
    assert result["msg"] == (
        "the sign-in to cloud 'dst' failed: HTTP %s - Keystone refused its credential (expired, "
        "deleted, revoked or wrong)" % phrase
    )
    assert "auth_info" not in result
    assert CREDENTIAL_ID not in json.dumps(result)
    assert keystone.posts == ["/v3/auth/tokens"]


def test_a_sign_in_keystone_cannot_answer_says_so_for_a_retry(keystone, tmp_path, monkeypatch):
    """SDD 7.1, 7.2: a Keystone that answers 503, or that cannot be reached, fails the sign-in with
    its status or the failure's kind - the words Seamless Migrate retries a step on (HTTP 503, a
    timeout) -, not a traceback."""
    keystone.status = 503
    _clouds(tmp_path, monkeypatch, keystone.server_address[1])
    result = _run(auth_info_module, {"cloud": "dst"})
    assert result["_exit_code"] == 1
    assert result["msg"] == "the sign-in to cloud 'dst' failed: HTTP 503 Service Unavailable"

    with contextlib.closing(socket.socket()) as unused:
        unused.bind(("127.0.0.1", 0))
        closed = unused.getsockname()[1]
    _clouds(tmp_path, monkeypatch, closed)
    result = _run(auth_info_module, {"cloud": "dst"})
    assert result["_exit_code"] == 1
    assert result["msg"].startswith("the sign-in to cloud 'dst' failed: ConnectFailure: ")


def test_a_module_signs_in_once_before_its_first_call(keystone, tmp_path, monkeypatch):
    """SDD 7.1: the sign-in before the first call is the module's only one - its token serves the
    calls after it -, and auth_info reads the project and user from it."""
    _clouds(tmp_path, monkeypatch, keystone.server_address[1])
    result = _run(auth_info_module, {"cloud": "dst"})
    assert result["_exit_code"] == 0
    assert result["auth_info"] == {"project_id": "project-tc01", "user_id": "user-tc01"}
    assert keystone.posts == ["/v3/auth/tokens"]


class _Dropping(_Keystone):
    """Keystone, and the cloud's APIs, behind a route that drops requests: the sign-in and the
    services' version discovery are answered, and every other request's connection is closed
    without a response - the request reached no service, as RHOSO's route dropped one of a
    pre-staging while Neutron answered every request it got (lab finding #47)."""

    def do_GET(self):
        path = self.path.split("?")[0].rstrip("/")
        url = "http://%s:%d" % self.server.server_address[:2]
        if path == "/v3":
            body = {"version": _version("v3.14", "stable", url + "/v3/")}
        elif path in ("/network", "/network/v2.0"):
            body = {"versions": [_version("v2.0", "CURRENT", url + "/network/v2.0/")]}
        else:
            return  # no response: the server closes the connection
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path == "/v3/auth/tokens":
            _Keystone.do_POST(self)

    def do_PUT(self):
        pass

    def do_DELETE(self):
        pass


def _version(version_id, status, href):
    """A version as an API's version discovery lists it."""
    return {"id": version_id, "status": status, "links": [{"rel": "self", "href": href}]}


@pytest.fixture
def dropping():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Dropping)
    server.status, server.posts = 201, []
    url = "http://127.0.0.1:%d" % server.server_address[1]
    server.catalog = [
        {
            "id": "service-%s" % kind,
            "type": kind,
            "name": kind,
            "endpoints": [
                {"id": "endpoint-%s" % kind, "interface": "public", "region": "regionOne",
                 "region_id": "regionOne", "url": url + path},
            ],
        }
        for kind, path in (("identity", "/v3"), ("network", "/network"))
    ]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    "module, data",
    [
        (import_security_group_rule_module, serialized_security_group_rule),
        (import_network_module, serialized_network),
    ],
    ids=["import_security_group_rule", "import_network"],
)
def test_a_module_whose_connection_drops_names_the_error(dropping, tmp_path, monkeypatch, module, data):
    """Seamless Migrate SDD 7.2 (lab finding #47): a pre-staging's import whose request the route
    dropped - the connection closed with no response - fails as a module does, its msg the error's
    class and its words, which Seamless Migrate retries a step on ("Unable to establish
    connection", "Connection aborted"), not "MODULE FAILURE" and a traceback cut off at urllib3."""
    _clouds(tmp_path, monkeypatch, dropping.server_address[1])
    result = _run(module, {"cloud": "dst", "data": data()})
    assert result["_exit_code"] == 1 and result["failed"] is True
    msg = result["msg"]
    url = "http://127.0.0.1:%d/" % dropping.server_address[1]
    assert msg.startswith("ConnectFailure: Unable to establish connection to %s" % url), msg
    assert "('Connection aborted.', RemoteDisconnected('Remote end closed connection without " \
        "response'))" in msg, msg
    assert "changed" not in result or result["changed"] is False
    assert dropping.posts == ["/v3/auth/tokens"]
