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
