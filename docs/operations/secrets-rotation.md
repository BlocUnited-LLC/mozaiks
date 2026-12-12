# Secrets Rotation

This page covers how the runtime reads each secret and what a rotation needs.
A running container keeps the environment it started with, so restart or
recreate each instance after you change a secret.

## Where Secret Values Come From

The runtime resolves a secret such as `GEMINI_API_KEY` in this order:

1. The environment variable itself, if it is set.
2. Otherwise, an Azure Key Vault secret, but only when a secret policy names
   it. The policy is either `<NAME>_SECRET_NAME` in the environment, or an
   `azure_key_vault.secret_name` entry for that name in the app's
   `security/secrets.yaml` (or the file at `MOZAIKS_SECRETS_CONFIG_PATH`). The
   vault is set by `AZURE_KEY_VAULT_URL` or `AZURE_KEY_VAULT_NAME`.

A value stored in Key Vault is not used until such a mapping exists.

On Kubernetes, the Helm chart passes only the keys listed in `secretRef.keys`.
`GEMINI_API_KEY` and `OPENAI_API_KEY` are listed there; add any other provider
key you use, such as `ANTHROPIC_API_KEY`.

## 1. Model Provider Key

The default provider is Google Gemini, because `LLM_PRIMARY_API_TYPE` defaults
to `google`. OpenAI and Anthropic are optional. The runtime looks for these
variables, in this order:

| Provider | Variables |
|---|---|
| `google` (default) | `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `LLM_PRIMARY_API_KEY` |
| `openai` | `LLM_PRIMARY_API_KEY`, `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY`, `LLM_PRIMARY_API_KEY` |

Keys for fallback models come from `LLM_FALLBACK_API_KEYS`.

1. Create the new key at the provider. Keep the old key active.
2. Update the variable, or the vault secret it maps to.
3. Restart the instances one at a time.
4. Run a workflow and confirm it gets a model response. Readiness does not
   check model keys.
5. Revoke the old key.

## 2. MongoDB (`MONGO_URI`)

The main MongoDB client resolves `MONGO_URI` in the order above. Two stores
read the environment variable directly and fall back to
`mongodb://localhost:27017` when it is unset: the GridFS artifact store
(`MOZAIKS_ARTIFACT_CONTENT_BACKEND=gridfs`) and the GridFS media store
(`MOZAIKS_MEDIA_CONTENT_BACKEND=gridfs`). If you use either one, set
`MONGO_URI` in the environment, not only in the vault.

1. Add the new password or user in MongoDB. Keep the old one valid.
2. Update `MONGO_URI`.
3. Restart the instances one at a time. After each, check that
   `GET /api/health/readiness` returns 200 with `"status": "ready"` and
   `"mongodb": "ok"`.
4. Remove the old credential.

`infra/compose/docker-compose.prod.yml` sets `MONGO_URI` to the bundled
MongoDB and ignores any value in the env file.

## 3. Access Tokens

The runtime holds no token-signing secret. It only verifies tokens issued by
the identity provider. Rotate signing keys in the provider. The runtime caches
the provider's JWKS and fetches it again when a token carries an unknown `kid`,
so new keys are picked up without a restart:

- The generic JWT adapter caches for `AUTH_JWKS_CACHE_TTL` seconds (default
  3600) and refetches at once on an unknown `kid`.
- The Keycloak and Supabase adapters use PyJWT's `PyJWKClient`, which caches
  the key set for 300 seconds and refetches on an unknown `kid`. The project
  allows `PyJWT>=2.8.0`; newer releases limit that refetch to once every 30
  seconds, older ones refetch on every unknown `kid`. `AUTH_JWKS_CACHE_TTL`
  does not apply to them.

Keep the old key published until the tokens signed with it have expired.

`SUPABASE_JWT_SECRET` is read only by the Supabase adapter, for HS256
validation.

## 4. `INTERNAL_API_KEY`

This shared secret travels in the `X-Internal-API-Key` header. The runtime
sends it on calls to an external app backend. It checks it on
`POST /api/workflows/{workflow_name}/trigger` and on
`POST /api/billing/fulfillment/apply`. Only one value is accepted at a time,
so a caller with the old key gets 401 until it is updated.

1. Generate a new key: `openssl rand -hex 32`.
2. Update every service that sends or checks the key.
3. Restart them together.

Startup logs a warning when the key is unset or shorter than 32 characters.

## 5. Azure Credentials

Key Vault access uses `DefaultAzureCredential`, which reads `AZURE_CLIENT_ID`,
`AZURE_CLIENT_SECRET` and `AZURE_TENANT_ID`, or uses a managed identity.

1. Add a new client secret to the service principal.
2. Update `AZURE_CLIENT_SECRET` (and `AZURE_CLIENT_ID` or `AZURE_TENANT_ID` if
   they changed).
3. Restart the instances one at a time.
4. Remove the old client secret.

## Verification Checklist

- `GET /api/health/readiness` returns 200 with `"status": "ready"`.
- `POST /api/chats/{app_id}/{workflow_name}/start` succeeds for a signed-in
  user on the platform or Studio host.
- A workflow gets a model response.
- The log shows no new `AUTH_FAILED`, `CIRCUIT_OPEN` or
  `Backend request failed` entries. See
  [Monitoring and Alerting](alerting.md).
