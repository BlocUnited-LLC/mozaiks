import pytest

from keycloak_fixture import keycloak_command
from scripted_model import MODEL, PLAN, reply


def test_keycloak_advertises_canonical_issuer_without_published_ports():
    args = keycloak_command(job="reading-net-" + "c" * 32, network_id="d" * 64,
        image_id="sha256:" + "a" * 64, private_realm_path="/tmp/run/realm.json")
    assert args[args.index("--hostname") + 1] == "http://127.0.0.1:18182"
    assert "-p" not in args and "--publish" not in args
    assert args[args.index("--network") + 1] == "d" * 64


def test_scripted_approval_and_correlated_continuation():
    request = {"model": MODEL, "messages": [{"role": "user", "content": "fixture"}],
               "tools": [{"function": {"name": "approve_plan"}}]}
    result, = reply(request, 1)["choices"]
    tool, = result["message"]["tool_calls"]
    assert tool["function"]["name"] == "approve_plan"
    assert PLAN in tool["function"]["arguments"]
    request["messages"].append({"role": "tool", "tool_call_id": tool["id"]})
    assert reply(request, 2)["choices"][0]["finish_reason"] == "stop"
    request["messages"][-1]["tool_call_id"] = "foreign"
    with pytest.raises(ValueError, match="continuation"):
        reply(request, 3)
