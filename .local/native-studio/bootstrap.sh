#!/usr/bin/env bash
set -euo pipefail
umask 077
root=$(git -C "$(dirname "$0")" rev-parse --show-toplevel)
cd "$root"
mode=${1:-dashboard}
case "$mode" in dashboard|managed-preview|managed-private) ;; *) exit 2 ;; esac
python_bin=$(command -v python)
node_bin=$(command -v node)
command -v docker >/dev/null
mongo_image=mongo:7
keycloak_image=quay.io/keycloak/keycloak:26.0
timeout 10 docker image inspect "$mongo_image" "$keycloak_image" >/dev/null
if [[ "$mode" != dashboard ]]; then
    source=25be603fed81bdb004cc91aee8095e2260e36b09
    git merge-base --is-ancestor "$source" HEAD
    if git diff --name-only "$source" HEAD | grep -Ev '^(\.github/workflows/native-rehearsal\.yml|\.local/native-studio/(bootstrap\.sh|dashboard-renewal\.mjs|test-bootstrap\.py)|\.local/managed-preview/(rehearse\.py|test_rehearse\.py|private-preview\.mjs))$' | grep -q .; then exit 1; fi
    git diff --quiet HEAD --
    [[ ${NATIVE_PREVIEW_IMAGE_ID:-} =~ ^sha256:[0-9a-f]{64}$ ]]
    timeout 10 docker image inspect "$NATIVE_PREVIEW_IMAGE_ID" >/dev/null
    gateway=$(timeout 10 docker network inspect bridge --format '{{(index .IPAM.Config 0).Gateway}}')
    [[ "$gateway" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]
fi
scratch=$(mktemp -d)
run="native-studio-${scratch##*.}"
label="mozaiks.native-demo=$run"
mongo="$run-mongo"
keycloak="$run-keycloak"
api_pid=
web_pid=

cleanup() {
    rehearsal_status=$?
    process_status=0
    container_status=0
    scratch_status=0
    trap - EXIT
    trap '' INT TERM
    for pid in "$web_pid" "$api_pid"; do
        if [[ -n "$pid" ]]; then
            kill -TERM -- "-$pid" 2>/dev/null || true
        fi
    done
    for pid in "$web_pid" "$api_pid"; do
        if [[ -n "$pid" ]]; then
            for _ in {1..40}; do
                kill -0 -- "-$pid" 2>/dev/null || break
                sleep .1
            done
            kill -KILL -- "-$pid" 2>/dev/null || true
            wait "$pid" 2>/dev/null || true
            if kill -0 -- "-$pid" 2>/dev/null; then process_status=1; fi
        fi
    done
    for name in "$keycloak" "$mongo"; do
        if ids=$(timeout 10 docker ps -aq --filter "name=^/$name$" --filter "label=$label"); then
            if [[ -n "$ids" ]]; then
                timeout 15 docker rm -fv "$ids" >/dev/null || container_status=1
            fi
            if ! remaining=$(timeout 10 docker ps -aq --filter "name=^/$name$" --filter "label=$label") || [[ -n "$remaining" ]]; then container_status=1; fi
        else
            container_status=1
        fi
    done
    rm -f -- "$scratch/realm.json" "$scratch/api.log" "$scratch/web.log" || scratch_status=1
    if [[ "$mode" != dashboard ]]; then
        "$python_bin" -c 'import shutil,sys; shutil.rmtree(sys.argv[1])' "$scratch" || scratch_status=1
    else
        rmdir -- "$scratch" || scratch_status=1
    fi
    printf '{"phase":"teardown","rehearsal_exit":%s,"process_exit":%s,"container_exit":%s,"scratch_exit":%s}\n' \
        "$rehearsal_status" "$process_status" "$container_status" "$scratch_status"
    if (( process_status || container_status || scratch_status )); then exit 1; fi
    exit "$rehearsal_status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# All host ports are loopback. A port collision fails the run.
web=http://127.0.0.1:4187
api=http://127.0.0.1:8187
identity=http://127.0.0.1:8188
issuer="$identity/realms/native-fixture"
username="fixture-${run,,}"
password=$("$python_bin" -c 'import secrets; print(secrets.token_urlsafe(24))')
registrar_secret=
if [[ "$mode" != dashboard ]]; then
    registrar_secret=$("$python_bin" -c 'import secrets; print(secrets.token_urlsafe(32))')
fi
NATIVE_REALM_PASSWORD="$password" NATIVE_REALM_REGISTRAR="$registrar_secret" \
    "$python_bin" - "$scratch/realm.json" "$web" "$username" "$mode" <<'PY'
import json
import os
import sys
from pathlib import Path
target, web, username, mode = sys.argv[1:]
password = os.environ["NATIVE_REALM_PASSWORD"]
registrar = os.environ["NATIVE_REALM_REGISTRAR"]
mappers = [
    {"name": "native audience", "protocol": "openid-connect", "protocolMapper": "oidc-audience-mapper",
     "config": {"included.client.audience": "native-studio", "access.token.claim": "true"}},
    {"name": "Factory app", "protocol": "openid-connect", "protocolMapper": "oidc-hardcoded-claim-mapper",
     "config": {"claim.name": "app_id", "claim.value": "mozaiks-factory", "jsonType.label": "String",
                "access.token.claim": "true", "id.token.claim": "true"}},
]
realm = {
    "realm": "native-fixture", "enabled": True, "sslRequired": "none", "accessTokenLifespan": 45,
    "clients": [{"clientId": "native-studio", "publicClient": True, "standardFlowEnabled": True,
                 "directAccessGrantsEnabled": False, "redirectUris": [web + "/auth/callback"],
                 "webOrigins": [web], "attributes": {"pkce.code.challenge.method": "S256"},
                 "protocolMappers": mappers}],
    "users": [{"username": username, "enabled": True, "emailVerified": True,
               "firstName": "Fixture", "lastName": "Operator", "email": username + "@example.test",
               "credentials": [{"type": "password", "value": password, "temporary": False}]}],
}
if registrar:
    realm["accessTokenLifespan"] = 300
    realm["clients"].append({"clientId": "fixture-registrar", "protocol": "openid-connect",
                             "enabled": True, "secret": registrar, "serviceAccountsEnabled": True,
                             "publicClient": False, "standardFlowEnabled": False,
                             "directAccessGrantsEnabled": False})
    realm["users"].append({"username": "service-account-fixture-registrar", "enabled": True,
                           "serviceAccountClientId": "fixture-registrar",
                           "clientRoles": {"realm-management": ["manage-clients"]}})
if mode == "managed-private":
    import secrets
    from copy import deepcopy
    owner = realm["users"][0]
    identities = [{"username": username, "email": owner["email"], "password": password}]
    for number in (1, 2):
        member = deepcopy(owner)
        member["username"] = f"{username}-member-{number}"
        member["email"] = member["username"] + "@example.test"
        member["credentials"][0]["value"] = secrets.token_urlsafe(24)
        realm["users"].append(member)
        identities.append({"username": member["username"], "email": member["email"],
                           "password": member["credentials"][0]["value"]})
    # The admitted paired fixture grants Messaging only to role user.
    # This disposable realm emits that baseline role and never emits admin.
    baseline = json.loads(Path("examples/canonical-apps/community/tests/identity-realm.json").read_text())
    realm["clientScopes"] = [scope for scope in baseline["clientScopes"]
                             if scope["name"] in {"basic", "profile", "email"}]
    assert {scope["name"] for scope in realm["clientScopes"]} == {"basic", "profile", "email"}
    profile = next(scope for scope in realm["clientScopes"] if scope["name"] == "profile")
    profile["protocolMappers"].append({"name": "paired fixture user", "protocol": "openid-connect",
        "protocolMapper": "oidc-hardcoded-claim-mapper",
        "config": {"claim.name": "roles", "claim.value": "user",
                   "jsonType.label": "String", "access.token.claim": "true"}})
    realm["defaultDefaultClientScopes"] = ["basic", "profile", "email"]
    fd = os.open(Path(target).with_name("private-identities.json"),
                 os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(identities, stream)
Path(target).write_text(json.dumps(realm))
PY
# The Keycloak container runs as a different user. Parent scratch stays private.
chmod 644 "$scratch/realm.json"
timeout 20 docker run --pull=never -d --name "$mongo" --label "$label" -p 127.0.0.1:27028:27017 "$mongo_image" >/dev/null
keycloak_ports=()
if [[ "$mode" != dashboard ]]; then keycloak_ports=(-p "$gateway:8188:8080"); fi
timeout 20 docker run --pull=never -d --name "$keycloak" --label "$label" -p 127.0.0.1:8188:8080 "${keycloak_ports[@]}" \
    --mount "type=bind,source=$scratch/realm.json,target=/opt/keycloak/data/import/native-fixture.json,readonly" \
    "$keycloak_image" start-dev --import-realm --hostname "$identity" >/dev/null
ready() {
    for _ in {1..60}; do
        if curl --noproxy '*' --max-time 1 -fsS "$1" >/dev/null 2>&1; then return; fi
        sleep 1
    done
    printf 'Readiness failed for %s\n' "$1" >&2
    return 1
}
ready "$issuer/.well-known/openid-configuration"

isolated=(env -i "PATH=$PATH" "TMPDIR=/tmp" PYTHON_DOTENV_DISABLED=1 AUTH_ENABLED=true AUTH_PROVIDER=keycloak
    "PLATFORM_PATH=$root/factory_app/app" "PYTHONPATH=$root" "KEYCLOAK_URL=$identity"
    KEYCLOAK_REALM=native-fixture KEYCLOAK_CLIENT_ID=native-studio
    "MOZAIKS_OIDC_AUTHORITY=$issuer" "VITE_OIDC_AUTHORITY=$issuer" VITE_OIDC_CLIENT_ID=native-studio
    "VITE_OIDC_REDIRECT_URI=$web/auth/callback" "FRONTEND_URL=$web" "REACT_DEV_ORIGIN=$web"
    "MOZAIKS_BACKEND_URL=$api" MONGO_URI=mongodb://127.0.0.1:27028/mozaiksai)
if [[ "$mode" != dashboard ]]; then
    isolated+=(MOZAIKS_PREVIEW_PROVIDER=docker "DOCKER_SANDBOX_IMAGE=$NATIVE_PREVIEW_IMAGE_ID"
        MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID=fixture-registrar
        "MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET=$registrar_secret"
        "MOZAIKS_PREVIEW_ENV_AUTH_JWKS_URL=http://$gateway:8188/realms/native-fixture/protocol/openid-connect/certs"
        "LOGS_BASE_DIR=$scratch/runtime-logs")
fi
setsid "${isolated[@]}" "$python_bin" -B -m uvicorn mozaiksai.hosts.studio:app --host 127.0.0.1 --port 8187 >"$scratch/api.log" 2>&1 &
api_pid=$!
ready "$api/api/shell-config"
(
    cd "$root/web_shell"
    exec setsid "${isolated[@]}" npm run dev -- --host 127.0.0.1 --port 4187 --strictPort
) >"$scratch/web.log" 2>&1 &
web_pid=$!
ready "$web/login"
if [[ "$mode" != dashboard ]]; then
    timeout --kill-after=5 50 env -i "PATH=$PATH" "PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" \
        AUTH_PROVIDER=keycloak "NATIVE_STUDIO_ORIGIN=$web" "NATIVE_KEYCLOAK_ORIGIN=$identity" \
        "NATIVE_FIXTURE_USERNAME=$username" "NATIVE_FIXTURE_PASSWORD=$password" \
        "NATIVE_OWNER_SESSION=$scratch/owner-session.json" "$node_bin" .local/native-studio/dashboard-renewal.mjs
    if [[ "$mode" == managed-private ]]; then
        isolated+=("NATIVE_PRIVATE_NODE=$node_bin" "NATIVE_PRIVATE_ISSUER=$issuer"
                   "PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}")
    fi
    timeout --kill-after=35 300 "${isolated[@]}" "$python_bin" -B .local/managed-preview/rehearse.py "$scratch"
    exit
fi
# Playwright uses the existing browser installation; no provider settings are inherited.
timeout --kill-after=5 180 env -i "PATH=$PATH" "PLAYWRIGHT_BROWSERS_PATH=${PLAYWRIGHT_BROWSERS_PATH:-$HOME/.cache/ms-playwright}" \
    AUTH_PROVIDER=keycloak "NATIVE_STUDIO_ORIGIN=$web" "NATIVE_KEYCLOAK_ORIGIN=$identity" \
    "NATIVE_FIXTURE_USERNAME=$username" "NATIVE_FIXTURE_PASSWORD=$password" \
    "$node_bin" .local/native-studio/dashboard-renewal.mjs
