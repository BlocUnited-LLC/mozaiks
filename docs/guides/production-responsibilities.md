# Running a Generated App in Production

You generated an app with Mozaiks and want to run it on your own
infrastructure. This page answers one question: what does Mozaiks do for you,
and what do you have to provide yourself?

It covers an app bundle served by the Mozaiks runtime with
`mozaiks serve . --host platform`, which is how the generated `Dockerfile`
starts it. To run Mozaiks itself, including Studio, see
[Self-Hosting](self-hosting.md).

---

## Who Does What

| Area | What Mozaiks provides | What you provide |
| --- | --- | --- |
| **Database (MongoDB)** | Connects through `MONGO_URI`. At startup it creates the indexes declared in `app/data/contract.json` and applies the additive migrations in `app/data/migrations/`. The CLI refuses to start the app when MongoDB is unreachable. | The MongoDB server or service, sized for the number of collections. A dedicated database user. Network access rules. |
| **Secrets** | A names-only contract in `app/security/secrets.yaml`. Generated files carry variable names, never values. `MONGO_URI`, the model keys (including `LLM_FALLBACK_API_KEYS`) and app code that reads through the contract can resolve from Azure Key Vault; everything else is read from the environment. | The real values, a place to keep them, and a way to inject them into the container. Azure credentials if you use Key Vault. |
| **Authentication (OIDC)** | Validates access tokens: issuer, signing keys, audience and token type. Refuses to start with an incomplete auth configuration or none at all. Grants Admin to verified emails listed in `app/app.json` `admins`. | An OIDC provider, the API audience, a public browser client, exact callback URLs, user accounts and email verification. |
| **Hosting, containers and scaling** | A `Dockerfile` that runs as a non-root user on port `8000`, an optional `docker-compose.yml` with the app service only, health endpoints, and a MongoDB lease so only one instance runs a given chat. | A container registry, a place to run the image, a load balancer, the instance count, Redis for shared rate limits, and persistent storage for local files. |
| **Domain and TLS** | Plain HTTP on port `8000`. | The domain, DNS, certificate, and a reverse proxy or load balancer that terminates HTTPS and forwards WebSockets. |
| **LLM provider keys and spend** | Selects the provider with `LLM_PRIMARY_API_TYPE` and reads its key through the secret contract. Per-client rate limits on chat endpoints. Optional token wallets checked before each model call. | A provider account, its API key, and spending limits at the provider. |
| **Payments and subscriptions** | Plan catalog in `app/config/subscriptions.yaml`, entitlement gates on module actions, the assignment-store adapter, and a fulfillment endpoint for verified billing facts. | A payment provider, checkout, webhook verification, and the integration that records a verified payment. Taxes, invoices, payouts and settlement. |
| **Backups** | A list of what holds state. No backup script or schedule. | Scheduled backups, off-site storage, and tested restores. |
| **Monitoring and alerting** | Health and readiness probes, a log file (optionally JSON), log events worth alerting on, and optional OpenTelemetry traces. No Prometheus metrics. | Log collection, uptime checks, alert rules and a tracing backend. |
| **Secret rotation** | Reads secrets when the process starts. Picks up new identity-provider signing keys without a restart. | Rotating each secret, restarting instances, and revoking old values. |
| **Upgrades and data migrations** | An exact pin in the generated `requirements.txt` to the Mozaiks commit that built and validated the app, additive migrations recorded per app, and `mozaiks migrations status` to check them. | Changing the pin, rebuilding, rolling out, backing up first, and any destructive data change. |

The rest of this page gives the details and a checklist for each area.

---

## What the Generated Bundle Gives You

A production build writes these files at the bundle root:

| File | What it does |
| --- | --- |
| `Dockerfile` | Builds on `python:3.13-slim`, installs `requirements.txt`, runs as user `10001`, exposes `8000`, and starts `mozaiks serve . --host platform --listen 0.0.0.0 --port 8000`. |
| `.dockerignore` | Keeps `.env` and `.env.*` files (except the generated placeholders), `.git`, `.venv`, Python caches and `logs/` out of the image. |
| `docker-compose.yml` (optional) | One `app` service built from the `Dockerfile`, reading `.env`, publishing `8000:8000`. It contains no database. |
| `.env.example`, `.env.staging.example`, `.env.production.example` | Variable names with placeholders. Never real values. |
| `deployment.manifest.json` | Required, secret and public variable names, auth requirements, port, health path and readiness checks. |
| `.github/workflows/readiness.yml` | A manual workflow for a `staging` environment. It checks that `MONGO_URI` answers a ping and that the OIDC provider is reachable, builds and smoke-tests the image, and can check a deployed URL. |
| `.github/workflows/deploy.yml` (optional) | Builds the image and, when you pass `app_url`, checks its health path. It does **not** push the image or roll it out. Add those steps for your platform. |

Generated apps do not get the repository's Helm chart, Keycloak realm files or
Compose stack. Those run Mozaiks itself. See
[OSS Infra and Generated App Deployment](../architecture/deployment/oss-infra-and-generated-app-deployment.md).

Two app files list what the app needs from you:

- `deployment.manifest.json`: `required_env`, `secret_env` and `public_env`.
  Capability packs the app uses add their own names here.
- `app/config/integrations.yaml`: the external services the app integrates
  with and the credential fields each one needs.

The manifest's `readiness_requirements` section names the variables and
evidence stamps each check needs. Evaluate it against the current environment:

```python
import json
from mozaiksai.core.runtime.readiness import evaluate_readiness_requirements

with open("deployment.manifest.json", encoding="utf-8") as f:
    manifest = json.load(f)

report = evaluate_readiness_requirements(manifest["readiness_requirements"])
print(report["ready"], report["blocking_checks"])
```

It only checks that each named variable is set and not empty. It does not test
the values, and it does not read Key Vault. If you resolve `MONGO_URI` or the
model key from Key Vault (see [Secrets](#secrets)), the default
`runtime_environment` check reports them missing: adjust the manifest's
readiness requirements to match your secret configuration, and verify the
mapping yourself. `STARTUP_CHECK_OK: MongoDB reachable` in the startup log
confirms the database connection. The model-key line only confirms that some
model configuration is available, which can also come from an environment
variable or from a configuration stored in MongoDB. For each value you keep in
Key Vault, leave its environment variable unset (an environment value always
wins) and make sure the app's Azure identity can read the vault secret. For
the model key, the runtime tries the provider's variables in the order listed
under [LLM Provider Keys and Spend](#llm-provider-keys-and-spend) and uses the
first one that resolves, so also leave every variable ahead of your mapped one
unset and unmapped. Set an evidence stamp such as `APP_HEALTHCHECK_VERIFIED_AT` only
after the check it names has passed. The
[deployment contract](../architecture/deployment/generated-app-deployment-contract.md#readiness-requirements)
describes each default check.

---

## Startup Checks

The generated image starts with `mozaiks serve`. Before the host starts, it
resolves `MONGO_URI` and pings MongoDB. If either fails, it prints the reason
and exits. `MONGO_URI` is never optional: the host cannot start without it.

The host then checks its configuration. `MOZAIKS_STARTUP_CHECKS` decides how
strict that is: `warn` (the default) or `strict`. Use `strict` in production.

| Condition | `warn` | `strict` |
| --- | --- | --- |
| `app/security/secrets.yaml` (or the file at `MOZAIKS_SECRETS_CONFIG_PATH`) is invalid | Stops | Stops |
| Authentication is enabled but incomplete, no auth configuration exists at all, `ENV` and `ENVIRONMENT` conflict, or auth is off while `ENV` or `ENVIRONMENT` names a deployed environment (anything but `development`, `local` or `test`) | Stops | Stops |
| `MONGO_URI` or the model key is mapped to Key Vault but cannot be read | Stops | Stops |
| No key for the selected model provider, and no model configuration stored in MongoDB | Warns | Stops |
| MongoDB does not answer a ping | Warns | Stops |
| `RATE_LIMIT_ENABLED=false` with `ENV=production` | Warns | Stops |
| `INTERNAL_API_KEY` is unset or shorter than 32 characters | Warns | Warns |
| `REDIS_URL` is set but Redis is unreachable | Warns | Warns |

Results are logged with the prefixes `STARTUP_CHECK_OK`, `STARTUP_CHECK_FAILED`
and `STARTUP_CHECKS_INCOMPLETE`.

---

## Database

**What Mozaiks does.** The runtime connects with `MONGO_URI`. At startup the
platform host:

1. creates and verifies every index declared in `app/data/contract.json`. An
   existing index with the same name or keys but a different definition counts
   as a conflict;
2. applies the JSON files in `app/data/migrations/`, in filename order. Only
   `ensure_collection` and `ensure_index` operations are allowed, and each
   migration is recorded in `mozaiksai.AppDataMigrations`.

Each module entity of each app gets its own collection, named
`app_<slug>_<hash>__<module>__<entity>` in the app database (`mozaiks_apps` by
default, or `MOZAIKS_APP_DATABASE_NAME`). Mozaiks keeps its own state in
separate collections, mostly in the `mozaiksai` database.

**Database startup policy.** `MOZAIKS_DATABASE_STARTUP_POLICY` is
`best_effort` (the default) or `required`. Any other value stops startup.

| Event at startup | `best_effort` | `required` |
| --- | --- | --- |
| MongoDB does not answer a ping | Warns and continues | Stops |
| A declared index cannot be created or verified | Stops | Stops |
| A data migration fails | Logs `data_migrations_NOT_APPLIED` and continues | Stops |

The index step runs whenever persistence is on: with `required`, with
`ENV=production`, or whenever `MONGO_URI` is configured. In a production
container that is always. **If the app cannot create the indexes it declares,
it refuses to start.** With `required`, the same holds for the collections and
indexes its migrations create. Set `required` in production so a failed
migration stops the rollout instead of leaving the app running on an
incomplete schema.

!!! warning "Collection limits on hosted MongoDB"
    Free and shared tiers of hosted MongoDB services can cap the number of
    collections per cluster. MongoDB Atlas's free and shared tiers, for
    example, allow 500. Every app adds collections, and Mozaiks itself uses
    some. Several apps on one small cluster can reach the cap, and the next
    app or upgrade that needs a new collection can then fail to start. Check
    your provider's current limits and size the cluster for every app that
    shares it.

**Checklist**

- Run MongoDB yourself or use a managed service. The generated
  `docker-compose.yml` contains no database.
- Create a dedicated database user for each app instead of an administrator
  account. It must read and write data and create collections and indexes. If
  you restrict it to named databases, include every database the runtime uses.
  The default names include `mozaiksai`, `mozaiks_apps`, `mozaiks_audit` and
  `mozaiks`, plus `mozaiksai_artifacts`, `mozaiksai_media` and
  `mozaiks_events` when you turn on the GridFS artifact or media store or the
  MongoDB event bus.
- Allow connections only from the hosts that run the app.
- Set `MOZAIKS_DATABASE_STARTUP_POLICY=required`.
- Schedule backups. See [Backups](#backups).

---

## Secrets

**What Mozaiks does.** An app declares the secrets it reads in
`app/security/secrets.yaml`. The file holds names only; validation rejects
unknown fields and never echoes submitted values. A minimal contract that reads
everything from the environment:

```yaml
version: 1
provider:
  type: env
secrets:
  - env: MONGO_URI
    required: true
  - env: OPENAI_API_KEY
```

Code that reads a secret through this contract (`resolve_secret` in
`mozaiksai.core.secrets`) resolves it in this order:

1. The environment variable itself, if it is set.
2. With `provider.type: env`, nothing else: the value is missing.
3. Otherwise, an Azure Key Vault secret, when `<NAME>_SECRET_NAME` is set in
   the environment or the entry declares `azure_key_vault.secret_name`. If
   both are set, the environment variable wins. The vault is, in order: `AZURE_KEY_VAULT_URL`, a `vault_url` declared under
   `provider.azure_key_vault`, then a vault name from `AZURE_KEY_VAULT_NAME` or
   a declared `vault_name` (as `https://<name>.vault.azure.net/`).

These variable names are defaults. `provider.azure_key_vault` in the contract
can rename them (`vault_url_env`, `vault_name_env`) and the `_SECRET_NAME`
suffix (`secret_name_env_suffix`), so check an existing contract before you
look for a mapping.

```yaml
version: 1
provider:
  type: azure_key_vault
secrets:
  - env: MONGO_URI
    required: true
    azure_key_vault:
      secret_name: my-app-mongo-uri
```

Key Vault access uses `DefaultAzureCredential` and needs the `azure` extra:
add the extra to the runtime line in `requirements.txt`, keeping the same
commit: `mozaiks[azure] @ https://github.com/BlocUnited-LLC/mozaiks/archive/<commit>.zip`.

`required: true` documents a deployment need. It does not make startup fetch
the value; the feature that uses the secret enforces it.

**Only some settings go through the contract.** `MONGO_URI`, the selected model
provider's key, `LLM_FALLBACK_API_KEYS` when fallback models are configured,
and app code that calls `resolve_secret` (for example the notifications pack's
`SMTP_PASSWORD`) can come from Key Vault. Every other
setting, including `INTERNAL_API_KEY`, is read straight from the environment,
so mapping it to Key Vault has no effect: inject it as an environment variable.

**Keep `.env` out of the image.** The generated `Dockerfile` copies the whole
bundle directory into the image (`COPY . .`). At startup, `mozaiks serve`
loads `.env` from that directory without overriding variables already set, and
creates it from `.env.example` when it is missing.

The generated `.dockerignore` keeps `.env` and `.env.*` files out of the image,
in every folder, while keeping the three generated placeholders. When an
export finds an existing `.dockerignore`, it keeps your rules and puts these
exclusions last, so they still apply: in a `.dockerignore` the last matching
rule wins. A bundle generated before this file existed has none. Add one that
ends with these rules:

```text
.env
.env.*
**/.env
**/.env.*
!.env.example
!.env.staging.example
!.env.production.example
```

Inject values through your platform's secret store instead.

**Checklist**

- Collect every name from `deployment.manifest.json` (`required_env`,
  `secret_env`) and `app/config/integrations.yaml`.
- Store the values in your platform's secret store and inject them as
  environment variables. You may map `MONGO_URI`, the model key and values your
  app code reads with `resolve_secret` to Key Vault instead.
- Set `INTERNAL_API_KEY` to a random value of at least 32 characters, for
  example `openssl rand -hex 32`. It protects service-to-service endpoints such
  as billing fulfillment.
- Never commit values to the app repository. The generated workflows reference
  secrets by name (`${{ secrets.NAME }}`) only.

!!! note "If you also run Studio"
    Studio stores connector credentials in its own backend
    (`MOZAIKS_CONNECTOR_SECRET_BACKEND`). Its connector routes live on the
    Studio host, not the platform host that serves a generated app. With the
    MongoDB backend, set `MOZAIKS_CONNECTOR_SECRET_KEY`: without it or
    `SECRET_KEY`, values are encrypted with a fixed development key. Stored
    values cannot be decrypted after that key changes.

---

## Authentication

Generated apps declare `authRequired` in `app/app.json`, and the manifest's
`auth` section follows it.

**Authenticated apps** (`authRequired: true`). Mozaiks validates access tokens
from your OIDC provider. It checks the audience against `AUTH_AUDIENCE`
(built-in `jwt` provider) or `KEYCLOAK_CLIENT_ID` (built-in `keycloak`
provider), checks the access-token type, and rejects ID tokens. With JWT
authentication enabled and no audience, it refuses to start.

You provide:

- an OIDC provider, configured either with discovery
  (`MOZAIKS_OIDC_DISCOVERY_URL` or `MOZAIKS_OIDC_AUTHORITY`) or with
  `AUTH_ISSUER` plus `AUTH_JWKS_URL`;
- an API audience separate from the browser client ID;
- a public browser client (`VITE_OIDC_*` values) with the exact HTTPS callback
  URL of your deployment;
- user accounts. An email in `app/app.json` `admins` grants Admin only once the
  provider marks it verified. See
  [Admin access and email verification](self-hosting.md#admin-access-and-email-verification).

Set `ENV=production` and `ENVIRONMENT=production`. The runtime reads both and
refuses to start if they disagree. A deployed environment never runs without
authentication, and `ENVIRONMENT=production` switches to production logging.

**Public apps** (`authRequired: false`). The bundle sets
`AUTH_ANON_ACCESS=public` in the `Dockerfile` and every `.env*.example`.
Visitors are anonymous, have no roles, and stay subject to module permissions
and entitlement gates. Leave both `ENV` and `ENVIRONMENT` unset, or set them
to `development`, `local` or `test`: the runtime refuses to start without
authentication when either names a deployed environment such as `production`.
Admin pages of a public app still need real authentication.
See the [public app contract](../architecture/deployment/generated-app-deployment-contract.md#public-app-contract).

Provider setup, social login and other identity providers:
[Auth Setup](../architecture/verified/auth-setup.md).

---

## Hosting and Scaling

**What Mozaiks does.** The generated image serves the app on port `8000` as
the unprivileged user `10001`, and writes logs to `/app/logs`. The runtime
serves these probes without authentication:

| Endpoint | Use it for |
| --- | --- |
| `GET /api/health/live` | Liveness. It checks only that the process answers. |
| `GET /api/health/readiness` | Readiness. Returns 503 when MongoDB, the transport or app startup is unhealthy. |
| `GET /api/health` | The manifest's health path. It pings MongoDB and returns 503 when MongoDB is down, so do not use it for liveness. |

With database persistence on, a MongoDB lease lets only one instance start,
resume or restart a given chat at a time. A restart interrupts runs active on
that instance; chat history stays in MongoDB.

**More than one instance.** Each instance keeps some state in its own memory:

- **Rate limits.** Set `REDIS_URL` so limits apply across instances, and
  install a Redis client (the `mozaiks[monitoring]` extra includes one). If
  Redis is unreachable when an instance starts, that instance limits on its
  own for as long as it runs, even after Redis recovers: restart it. If Redis
  becomes unreachable after startup, requests are not limited until it
  recovers, so monitor Redis like the database.
- **Module events.** A module event reaches only the reactions in the instance
  that emitted it. Mozaiks does not yet deliver module events across
  instances, so do not rely on an event raised on one instance being handled
  on another.
- **Files.** Generated media (`MOZAIKS_MEDIA_CONTENT_BACKEND`, default
  `local`) and chat uploads (`UPLOAD_STORAGE_DIR`, default `uploads/` in the
  working directory, `/app` in the image) live on the container's disk. They
  are not shared and are lost when the container is replaced. Use
  `MOZAIKS_MEDIA_CONTENT_BACKEND=gridfs` or `azure_blob`, and mount persistent
  storage for uploads.

**Checklist**

- Build the image from the generated `Dockerfile` and push it to your own
  registry.
- Point liveness at `/api/health/live` and readiness at
  `/api/health/readiness`.
- Run at least two instances behind a load balancer if you need rolling
  deploys. See
  [Deploying a New Version](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/zero-downtime-deploy.md).
- For more than one instance, set `REDIS_URL`, monitor Redis, and move media
  and uploads off the container disk.

---

## Domain and TLS

The container speaks plain HTTP on port `8000`. Mozaiks does not obtain
certificates or configure DNS.

**Checklist**

- Point your domain at a reverse proxy, ingress or load balancer that
  terminates HTTPS and forwards to port `8000`. It must pass WebSocket
  upgrades: chat uses `/ws/` connections.
- The generated `docker-compose.yml` publishes `8000:8000` on every interface.
  Publish it on `127.0.0.1` only, or keep it on an internal network, when a
  proxy on the same host is in front.
- Behind a proxy, every request appears to come from the proxy. Set
  `RATE_LIMIT_CLIENT_HEADER` (for example `X-Forwarded-For`) so rate limits
  apply per client. The limiter uses the leftmost value, so make your proxy
  replace any value the client sent rather than append to it.
- If the browser client is served from a different origin than the API, list
  it in `CORS_ORIGINS`.
- Register the HTTPS callback URL with your OIDC provider.

---

## LLM Provider Keys and Spend

`LLM_PRIMARY_API_TYPE` selects the provider and defaults to `google`. The
runtime looks for these keys:

| Provider | Variables, in order |
| --- | --- |
| `google` (default) | `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `LLM_PRIMARY_API_KEY` |
| `openai` | `LLM_PRIMARY_API_KEY`, `OPENAI_API_KEY` |
| `anthropic` | `ANTHROPIC_API_KEY`, `LLM_PRIMARY_API_KEY` |
| `ollama` | none |

The generated manifest lists `OPENAI_API_KEY` as required. If you use that
key, set `LLM_PRIMARY_API_TYPE=openai`; otherwise the runtime looks for a Google
key. With another provider, set its key; the generated `runtime_environment`
readiness check still names `OPENAI_API_KEY` until you change it. Anthropic
needs the `mozaiks[anthropic]` extra.

**What limits cost.** The rate limiter is on by default
(`RATE_LIMIT_ENABLED=true`) with 60 requests per minute per client, and tighter
limits on the endpoints that start model work: 10 per minute for
`/api/chats`, 30 for `/chat` and 10 for `/ws/`. A chat message is capped at
8,000 characters (`CHAT_MESSAGE_MAX_CHARS`). If `app/config/subscriptions.yaml`
declares token wallets charged for model usage (`auto_debit_usage: true`), the
runtime checks the caller's balance before each model call.

**Checklist**

- Set `LLM_PRIMARY_API_TYPE`, the matching key and, if you want a specific
  model, `LLM_PRIMARY_MODEL`.
- Set a budget or spending limit in your provider account.
- Keep rate limiting on. Tune it with `RATE_LIMIT_REQUESTS_PER_MINUTE` and
  `RATE_LIMIT_PATH_LIMITS`.

---

## Payments and Subscriptions

This applies only when the app has `app/config/subscriptions.yaml`.

**What Mozaiks does.**

- Plans grant capability ids, and module actions declare an
  `entitlement_gate`. A gated call that no active plan covers returns HTTP 402
  with `ENTITLEMENT_REQUIRED`. See [Subscriptions](configs/subscriptions.md).
- `ConfiguredEntitlementAdapter` reads subscription assignments from the
  collection that `assignment_store.data_alias` names.
- `POST /api/billing/fulfillment/apply` takes a `BillingFulfillmentCommand`
  for a payment your integration has already verified, and updates the
  assignment store and token wallets. It accepts the `X-Internal-API-Key`
  header (matching `INTERNAL_API_KEY`) or a signed-in principal with the
  `admin` role or a `billing.admin` or `billing.fulfillment.apply` scope.
- The optional `entitlement_dispatch` module writes assignments from
  normalized subscription events instead. See
  [Entitlement Dispatch](entitlement/entitlement-dispatch-archetype.md).
- The `commerce` pack owns products, cart, orders and checkout requests. It
  leaves payment mechanics to a payment integration you select or write.
- A managed capability pack adds only a thin client under
  `app/services/integrations/`. The service it calls runs outside the app. See
  [Managed Capability Packs](../architecture/modules-systems/managed-capability-packs.md).

**What you provide.**

- A payment provider account, checkout, and a webhook endpoint that verifies
  the provider's signature before anything is recorded.
- The integration that turns a verified payment into a fulfillment command or
  an assignment record, holding `INTERNAL_API_KEY` if it calls the
  fulfillment endpoint.
- Taxes, invoices, payouts and settlement. Mozaiks leaves these to the payment
  integration.
- For a managed capability pack, the service's URL and credentials under the
  names the pack declares.

Plan usage limits are display-only: the runtime does not enforce a task count
or other quota yet. Test that a user without a plan gets 402 on a gated action
before you charge anyone.

---

## Backups

Mozaiks ships no backup script or schedule.

Back up:

- **MongoDB.** Every database the app uses: app data, chat sessions,
  migration history, audit log, subscription assignments and token wallets.
  Dumping all databases on the cluster covers them.
- **Local files**, if media or uploads stay on local disk (see
  [Hosting and Scaling](#hosting-and-scaling)).
- **Your identity provider**: its users and client configuration.
- **Your secret store.**

[Backup and Recovery](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/backup.md)
lists what each database holds and shows `mongodump` and `mongorestore`
commands. For a MongoDB outside Compose, run them with `--uri "$MONGO_URI"`.
Practice a restore before you need one.

---

## Monitoring and Alerting

Mozaiks exposes health probes, a log file and optional traces. It exports no
Prometheus metrics.

- Logs go to `mozaiks.log` under `LOGS_BASE_DIR` (`/app/logs` in the generated
  image) and to the console. `LOGS_AS_JSON=true` writes the file as JSON lines.
- With `ENVIRONMENT=production`, the console shows only WARNING and above; the
  file keeps INFO and above, rotated at 50 MB with 10 old files.
- Alert on `AUTH_FAILED`, `CIRCUIT_OPEN name=app_backend` and
  `data_migrations_NOT_APPLIED`, and on startup lines with
  `STARTUP_CHECK_FAILED`.
- For traces, set `AG2_OTEL_ENABLED=true`, `AG2_OTEL_EXPORTER=otlp` and
  `OTEL_EXPORTER_OTLP_ENDPOINT`, and install `mozaiks[tracing]`.

**You provide** log collection (mount `/app/logs` or ship the file), an uptime
check on `/api/health/readiness`, alert rules, and a tracing backend.
[Monitoring and Alerting](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/alerting.md)
lists every setting and log event.

---

## Secret Rotation

A running container keeps the environment it started with, so restart each
instance after you change a secret. Identity-provider signing keys are the
exception: the runtime fetches the provider's key set again when a token
carries an unknown key id.

- **Model keys and `MONGO_URI`:** create the new credential, keep the old one
  valid, update the value, restart instances one at a time, then revoke the
  old one.
- **`INTERNAL_API_KEY`:** only one value is accepted at a time. Update every
  service that sends or checks it, and restart them together.

[Secrets Rotation](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/secrets-rotation.md)
has the step-by-step procedure for each secret.

---

## Upgrades and Data Migrations

**Mozaiks version.** The generated `requirements.txt` starts with the exact
Mozaiks commit that built and validated the app:
`mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/<commit>.zip`.
`provenance.yaml` records the same commit under `runtime`. The commit, not a
version number, identifies the runtime, so the deployed app runs the code its
checks ran against. Installing it needs GitHub to be reachable from the image
build. Studio refuses to hand out a bundle whose runtime it cannot pin this
way, and says why. `mozaiks export --vendor-runtime` ships the runtime as a
wheel inside the bundle instead; see the [CLI reference](../cli-reference.md).

Keep an exact pin. Mozaiks is pre-1.0: a minor release (`0.x`) may include
breaking changes, and patch releases (`0.x.y`) are additive only. To upgrade,
read the Mozaiks `CHANGELOG.md`, rebuild the app in Studio from the newer
Mozaiks (or change the commit in the pin yourself), rebuild the image and deploy
it like any other release. See
[Stability and Compatibility](stability-and-compatibility.md).

**App data migrations.** Put additive changes in `app/data/migrations/*.json`.
The platform host applies them at startup and records each one by id and
content hash:

- A migration already applied with the same hash is skipped.
- Changing the file of an applied migration fails with "different hash". Add a
  new migration instead.
- A failed migration is retried only after its `AppDataMigrations` record is
  cleared.
- Destructive operations, such as dropping or renaming a collection or field,
  are rejected. Do those yourself, after a backup.

After a deploy, check migration health:

```bash
mozaiks migrations status --app-id <your-app-id>
```

It only reads. It exits `1` when a migration failed or is stuck in progress,
or has an unknown status, and `2` when it cannot read MongoDB, so it can gate a
CI step. See the [CLI reference](../cli-reference.md#migrations-status).

---

## Before You Go Live

1. Image built from the generated `Dockerfile`, with no `.env` inside it,
    pushed to your registry, and `mozaiks` pinned to an exact version.
2. MongoDB sized for its collection limit, with a dedicated user and
    network access limited to the app's hosts.
3. Every name in `required_env`, `secret_env` and
    `app/config/integrations.yaml` set from your secret store.
4. `LLM_PRIMARY_API_TYPE` and its key set, and a spending limit set at the
    provider.
5. Authenticated app: OIDC issuer, API audience, browser client and HTTPS
    callback configured, `ENV=production` and `ENVIRONMENT=production` set,
    and a real sign-in tested. Public app: `AUTH_ANON_ACCESS=public`, with
    `ENV` and `ENVIRONMENT` unset or set to a local value.
6. `MOZAIKS_STARTUP_CHECKS=strict` and
    `MOZAIKS_DATABASE_STARTUP_POLICY=required`.
7. `INTERNAL_API_KEY` set to at least 32 random characters.
8. HTTPS in front of port `8000`, WebSockets forwarded, and
    `RATE_LIMIT_CLIENT_HEADER` set for the proxy.
9. Liveness on `/api/health/live`, readiness on `/api/health/readiness`.
10. More than one instance: `REDIS_URL` set and monitored, media and uploads
    off the container disk, and no reliance on module events crossing
    instances.
11. Logs collected, alerts on the events above, and an uptime check.
12. Backups scheduled and one restore tested.
13. `evaluate_readiness_requirements` reports `ready` (with its requirements
    adjusted if secrets come from Key Vault), and
    `mozaiks migrations status` exits `0` after the first start.
14. Payments: a verified test payment grants the plan, and a user without
    one gets 402 on a gated action.
