import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from issuer_relay import ISSUER, host_forward, request_allowed


@pytest.mark.parametrize("path", ["http://external.invalid/", "//external.invalid/path",
    "/realms/other/.well-known/openid-configuration", "/realms/native-fixture/../other",
    "/realms/native-fixture/%2e%2e/other", "/admin/realms/native-fixture/clients"])
def test_preview_cannot_forward_outside_its_identity_paths(path):
    assert not request_allowed("GET", path, registrar=False)


def test_registrar_can_access_only_exact_client_admin_path():
    assert request_allowed("POST", "/admin/realms/native-fixture/clients", registrar=True)
    assert not request_allowed("POST", "/admin/realms/native-fixture/clients-extra", registrar=True)
    assert not request_allowed("POST", "/admin/realms/native-fixture/users", registrar=True)
    assert not request_allowed("CONNECT", "/realms/native-fixture/token", registrar=True)


def test_host_uses_only_exact_preview_and_fixed_peer_without_secrets_in_args():
    owned = "e" * 64
    docker = Mock(return_value=SimpleNamespace(stdout=json.dumps([200, [], ""])))
    send = host_forward(docker, preview_id=owned, address="172.20.0.4")
    req = ["GET", "/realms/native-fixture/.well-known/openid-configuration",
           [["Authorization", "synthetic-only"]], ""]
    assert send(req) == [200, [], ""]
    args, = docker.call_args.args
    assert args[:3] == ["exec", "-i", owned]
    assert args[-1] == "172.20.0.4"
    assert "synthetic-only" not in args
    assert json.loads(docker.call_args.kwargs["input"]) == req
    assert ISSUER == "http://127.0.0.1:18182/realms/native-fixture"
