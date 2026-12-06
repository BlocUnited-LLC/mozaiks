"""Exercise realm rendering and exact cleanup after a partial startup."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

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

with tempfile.TemporaryDirectory() as directory:
    scratch = Path(directory)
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
    print("Realm and exact partial-start teardown passed.")
