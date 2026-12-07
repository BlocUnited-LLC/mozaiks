"""Exercise realm rendering and exact cleanup after a partial startup."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import sys

FAKE_DOCKER = r'''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys
args = sys.argv[1:]
state = Path(os.environ["NATIVE_TEST_STATE"])
if args[0] == "image":
    assert args == ["image", "inspect", "mongo:7", "quay.io/keycloak/keycloak:26.0"]
elif args[0] == "run":
    name = args[args.index("--name") + 1]
    label = args[args.index("--label") + 1]
    if name.endswith("-mongo"):
        state.write_text(json.dumps([name, label]))
    else:
        mount = args[args.index("--mount") + 1]
        realm = json.loads(Path(mount.split("source=", 1)[1].split(",", 1)[0]).read_text())
        assert realm["accessTokenLifespan"] == 45
        assert realm["users"][0]["username"].startswith("fixture-")
        assert realm["clients"][0]["redirectUris"] == ["http://127.0.0.1:4187/auth/callback"]
        assert realm["clients"][0]["attributes"]["pkce.code.challenge.method"] == "S256"
        sys.exit(23)
elif args[:2] == ["ps", "-aq"]:
    assert len(args) == 6 and args[2] == args[4] == "--filter"
    if state.exists():
        name, label = json.loads(state.read_text())
        if args[3] == f"name=^/{name}$" and args[5] == f"label={label}":
            print("synthetic-exact-container-id")
elif args == ["rm", "-fv", "synthetic-exact-container-id"]:
    state.unlink()
else:
    raise AssertionError(args)
'''

def check_private_identity_case(scratch):
    bootstrap = Path(".local/native-studio/bootstrap.sh").read_text()
    lines = bootstrap.splitlines()
    assignments = [next(line for line in lines if line.startswith(prefix))
                   for prefix in ("run=", "username=")]
    script = "\n".join([*assignments, 'printf "%s" "$username"'])
    username = subprocess.check_output(
        ["bash", "-c", script], env={"scratch": "native-fixture.AbC123"}, text=True,
    )
    realm_path = scratch / "realm.json"
    renderer = bootstrap.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
    subprocess.run([sys.executable, "-", str(realm_path), "http://127.0.0.1:4187",
                    username, "managed-private"], input=renderer, text=True, check=True,
                   env={**os.environ, "NATIVE_REALM_PASSWORD": "synthetic",
                        "NATIVE_REALM_REGISTRAR": "synthetic"}, timeout=10)
    realm = json.loads(realm_path.read_text())
    handoff = realm_path.with_name("private-identities.json")
    identities = json.loads(handoff.read_text())
    owner = "fixture-native-studio-abc123"
    names = [owner, owner + "-member-1", owner + "-member-2"]
    for user, identity, name in zip(
        (user for user in realm["users"] if user.get("email")), identities, names, strict=True,
    ):
        assert identity["username"] == user["username"] == name
        assert identity["email"] == user["email"] == name + "@example.test"
    assert len(identities) == 3 and handoff.stat().st_mode & 0o777 == 0o600


with tempfile.TemporaryDirectory() as directory:
    scratch = Path(directory)
    with tempfile.TemporaryDirectory() as identity_directory:
        check_private_identity_case(Path(identity_directory))
    docker = scratch / "docker"
    docker.write_text(FAKE_DOCKER)
    docker.chmod(0o700)
    state = scratch / "owned.json"
    env = {**os.environ, "PATH": f"{scratch}:{os.environ['PATH']}",
           "TMPDIR": directory, "NATIVE_TEST_STATE": str(state)}
    result = subprocess.run(["bash", ".local/native-studio/bootstrap.sh"],
                            env=env, capture_output=True, text=True, timeout=20)
    assert result.returncode == 23, (result.returncode, result.stdout, result.stderr)
    assert json.loads(result.stdout.splitlines()[-1]) == {
        "phase": "teardown", "rehearsal_exit": 23, "process_exit": 0,
        "container_exit": 0, "scratch_exit": 0,
    }
    assert not state.exists()
    assert sorted(path.name for path in scratch.iterdir()) == ["docker"]
    print("Mixed-case identity, realm, and exact partial-start teardown passed.")
