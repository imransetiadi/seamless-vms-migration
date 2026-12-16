# Modified by the Seamless Migrate project, 2026.
from __future__ import absolute_import, division, print_function
__metaclass__ = type

import http
import importlib

#: the module whose connection get_connection opened in this process, which fail_readably fails
_CONNECTED = []


def openstack_full_argument_spec(**kwargs):
    """Refined argument spec based on official Ansible OpenStack modules"""
    spec = dict(
        cloud=dict(type='raw'),
        auth_type=dict(type='str'),
        auth=dict(type='dict', no_log=True),
        region_name=dict(type='str'),
        validate_certs=dict(type='bool', aliases=['verify']),
        ca_cert=dict(type='str', aliases=['cacert']),
        client_cert=dict(type='str', aliases=['cert']),
        client_key=dict(type='str', no_log=True, aliases=['key']),
        wait=dict(default=True, type='bool'),
        timeout=dict(default=180, type='int'),
        api_timeout=dict(type='int'),
        interface=dict(
            default='public', choices=['public', 'internal', 'admin'],
            aliases=['endpoint_type']),
        sdk_log_path=dict(type='str'),
        sdk_log_level=dict(type='str', default='INFO', choices=['INFO', 'DEBUG']),
    )
    spec.update(kwargs)
    return spec


def get_connection(module):
    """Establishes connection using official Ansible logic (Simplified), signed in before the
    module's first call (sign_in)"""
    try:
        sdk = importlib.import_module('openstack')
    except ImportError:
        module.fail_json(msg='openstacksdk is required for this module')

    cloud_config = module.params.get('cloud')
    try:
        if isinstance(cloud_config, dict):
            # If cloud is a dict, other auth params must be None
            fail_message = (
                "A cloud config dict was provided to the cloud parameter"
                " but also a value was provided for {param}. If a cloud"
                " config dict is provided, {param} should be excluded.")
            for param in ('auth', 'region_name', 'validate_certs', 'ca_cert',
                          'client_cert', 'client_key', 'api_timeout', 'auth_type'):
                if module.params.get(param) is not None:
                    module.fail_json(msg=fail_message.format(param=param))
            conn = sdk.connect(**cloud_config)
        else:
            conn = sdk.connect(
                cloud=cloud_config,
                auth_type=module.params.get('auth_type'),
                auth=module.params.get('auth'),
                region_name=module.params.get('region_name'),
                verify=module.params.get('validate_certs'),
                cacert=module.params.get('ca_cert'),
                key=module.params.get('client_key'),
                cert=module.params.get('client_cert'),
                api_timeout=module.params.get('api_timeout'),
                interface=module.params.get('interface'),
            )
    except sdk.exceptions.SDKException as e:
        module.fail_json(msg=f"OpenStack Connection Error: {str(e)}")
    _CONNECTED[:] = [module]
    sign_in(module, conn, cloud_config if isinstance(cloud_config, str) else None)
    return conn


def cloud_errors():
    """The errors a call to a cloud raises: openstacksdk's, keystoneauth's - a connection
    refused or dropped, a token refused -, and requests' and urllib3's where they escape them."""
    errors = []
    for module_name, name in (
        ('openstack.exceptions', 'SDKException'),
        ('keystoneauth1.exceptions', 'ClientException'),
        ('requests.exceptions', 'RequestException'),
        ('urllib3.exceptions', 'HTTPError'),
    ):
        try:
            errors.append(getattr(importlib.import_module(module_name), name))
        except (ImportError, AttributeError):
            pass
    return tuple(errors)


def fail_readably(run_module):
    """Run a module's ``run_module``; a cloud's error that escapes it (cloud_errors) fails the
    module whose connection get_connection opened with the error's class and its words -
    ``ConnectFailure: Unable to establish connection to ...: ('Connection aborted.',
    RemoteDisconnected(...))`` - instead of a traceback (Seamless Migrate SDD 7.2, lab finding
    #47). A traceback's module failure says "MODULE FAILURE" first, and a reader that keeps the
    start of the failure - a step's error, the warm role's rescue - lost the reason. An error raised
    before the module connected is raised as before."""
    del _CONNECTED[:]
    try:
        run_module()
    except cloud_errors() as e:
        if not _CONNECTED:
            raise
        _CONNECTED[0].fail_json(msg=cloud_failure(e))


def cloud_failure(error):
    """A cloud's error as a module's failure names it: its class and its words."""
    return "%s: %s" % (type(error).__name__, str(error) or repr(error))


def sign_in(module, conn, cloud=None):
    """Sign in with the connection's credential before the module's first call; a sign-in that
    fails fails the module with sign_in_failure's words (Seamless Migrate SDD 7.1, lab finding
    #41). A connection signs in lazily, at its first call, and Keystone's refusal escaped as a
    traceback: an application credential that expired in the middle of a warm pass made the
    module die with "MODULE FAILURE", its reason cut off. The token serves the module's calls
    after it: no second sign-in."""
    sdk_exceptions = importlib.import_module('openstack.exceptions')
    ks_exceptions = importlib.import_module('keystoneauth1.exceptions')
    try:
        conn.authorize()
    except (sdk_exceptions.SDKException, ks_exceptions.ClientException) as e:
        module.fail_json(msg=sign_in_failure(cloud, e))


def sign_in_failure(cloud, error):
    """What a failed sign-in says (Seamless Migrate SDD 7.1): the cloud's name and Keystone's
    status - with a refused credential's likely causes for 401, Keystone's answer to an expired,
    revoked or wrong one, and 404, its answer to a deleted one -, else the failure's kind and its
    words (ConnectFailure, ConnectTimeout, ...). Never Keystone's own message, which names a
    deleted application credential's id."""
    where = "cloud %r" % cloud if cloud else "the cloud"
    # openstacksdk's authorize() raises its own error from keystoneauth's, which holds the status
    for cause in (error, error.__cause__, error.__context__):
        status = getattr(cause, 'http_status', None) or getattr(cause, 'status_code', None)
        if isinstance(status, int):
            try:
                words = "HTTP %d %s" % (status, http.HTTPStatus(status).phrase)
            except ValueError:
                words = "HTTP %d" % status
            if status in (401, 404):
                words += " - Keystone refused its credential (expired, deleted, revoked or wrong)"
            return "the sign-in to %s failed: %s" % (where, words)
    cause = error.__cause__ or error.__context__ or error
    return "the sign-in to %s failed: %s: %s" % (where, type(cause).__name__, cause)
