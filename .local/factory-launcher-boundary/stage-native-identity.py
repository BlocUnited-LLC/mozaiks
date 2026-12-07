"""Render the saved native dashboard realm with a fresh synthetic identity."""
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys

here = Path(__file__).resolve().parent
directory = Path(sys.argv[1])
directory.mkdir(mode=0o700, exist_ok=False)
studio = "http://127.0.0.1:4187"
identity = "http://fixture-keycloak:8080"
username = "fixture-" + secrets.token_hex(8)
password = secrets.token_urlsafe(24)
realm = directory / "realm.json"
subprocess.run([sys.executable, "-B", str(here / "render-native-realm.py"), str(realm),
                studio, username, "dashboard"],
               env={"NATIVE_REALM_PASSWORD": password, "NATIVE_REALM_REGISTRAR": ""},
               check=True, timeout=5)
# The parent remains private. Keycloak's non-root user reads this via a scoped mount.
realm.chmod(0o444)
fd = os.open(directory / "owner.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
with os.fdopen(fd, "w") as stream:
    json.dump({"studio": studio, "issuer": identity + "/realms/native-fixture",
               "username": username, "password": password}, stream)
