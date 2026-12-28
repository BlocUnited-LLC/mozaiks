# Self-Hosting

Mozaiks can run on your own machine, server, or cloud account. This guide walks
through every option from the simplest single-container start to a scalable
production setup — with plain explanations of the technology at each step.

To run an app you generated with Mozaiks, see
[Running a Generated App in Production](production-responsibilities.md) for
what Mozaiks provides and what you provide.

---

## What You're Running

When you self-host Mozaiks, three things need to run:

| What | Plain English | Required? |
| --- | --- | --- |
| **Mozaiks** | The main application — Studio, AI workflows, and the app runtime | Yes |
| **MongoDB** | A database that stores your apps, build history, and chat sessions | Yes |
| **OIDC provider** | A login server, such as Keycloak, that authenticates users | Required for authenticated deployments; optional for explicit local development |

The simplest local setup runs Mozaiks and MongoDB with authentication explicitly
disabled. Authenticated deployments configure an OIDC provider and a public
browser client. The included Compose stack provides Keycloak as one option.

!!! warning "Building apps needs Studio outside these containers"
    Studio running in a container from this guide cannot reach Docker, so the
    apps it builds end unverified and cannot be accepted, activated or
    downloaded. To build apps, run Studio from a source checkout as described
    in [Getting Started](../getting-started.md).

---

## Option 1: Single Container (Quickest)

If you already have MongoDB running — or are using
[MongoDB Atlas](https://www.mongodb.com/atlas) (free cloud tier) — you can
start Mozaiks with two commands from the repo root:

```bash
# Build the Mozaiks container image from one commit, recording that commit
rev="$(git rev-parse HEAD)"
git archive "$rev" | docker build -t mozaiks -f infra/docker/Dockerfile \
  --build-arg MOZAIKS_SOURCE_REVISION="$rev" -

# Run it locally with explicit development access
docker run -p 127.0.0.1:8000:8000 \
  -e ENV=development -e ENVIRONMENT=development \
  -e AUTH_ENABLED=false -e AUTH_ANON_ROLES=admin,user \
  -e AUTH_ANON_ACCESS=open \
  -e MONGO_URI="mongodb://your-mongo-host:27017/mozaiks" \
  -e GEMINI_API_KEY="your-gemini-api-key" \
  mozaiks
```

The backend listens at **http://localhost:8000**. To use Studio in a browser,
start the repository's web shell separately as described in Option 2.

`AUTH_ANON_ACCESS=open` gives every client that can connect development
access. A container needs it because your browser reaches the container
through Docker's network gateway, not as the container's own machine. Keep the
port published on `127.0.0.1` only, so that other machines cannot connect;
every container on the same Docker network still can. On Linux, use Docker
Engine 28.0 or later: older engines can let a machine on the same network
reach a container's address directly despite a `127.0.0.1` publish.

!!! note "Using another provider?"
    Google is the default provider, so the example passes `GEMINI_API_KEY`.
    For OpenAI, pass `OPENAI_API_KEY` with `LLM_PRIMARY_API_TYPE=openai` and
    your intended `LLM_PRIMARY_MODEL`. For Anthropic, set
    `LLM_PRIMARY_API_TYPE=anthropic`, add `ANTHROPIC_API_KEY="sk-ant-..."` and
    supply the intended model through `LLM_PRIMARY_MODEL`; install the
    `mozaiks[anthropic]` extra in the host environment or image first.
    Anthropic serves the Ask assistant and workflow chats; Studio's app builds
    use Gemini or OpenAI only, so keep one of those keys as well. An optional
    positive `LLM_MAX_TOKENS` sets the provider's output limit; leaving it unset
    preserves its default.

For authenticated access, configure the issuer, audience, public browser client,
and callback described in [Factory security](factory-security.md). The audience
(`AUTH_AUDIENCE`) is required: with JWT authentication enabled, Mozaiks refuses
to start without it.

**Record the commit you build.** Apps that Studio builds install the exact
Mozaiks commit Studio runs, downloaded from GitHub. The image has no Git
history, so `MOZAIKS_SOURCE_REVISION` is how it knows that commit, and Docker
cannot check the value. The command above makes it true: `git archive` sends
Docker the files of that commit and nothing else, so uncommitted, untracked
or ignored files in your checkout never reach the image. Do not pass the
argument to a build of the working folder (`docker build ... .`), and do not
keep it in an env file, where it outlives the next `git pull`. For Studio to
hand out the apps it builds, the commit must also be on the `main` branch of
the Mozaiks repository on GitHub. Without the build argument the image still
runs, but Studio refuses to hand out the apps it builds and names the reason
(`RUNTIME_REVISION_UNKNOWN`).

**What just happened:** Docker built a container image from the `Dockerfile` in
`infra/docker/`. Think of a container image like a self-contained box that has
Python, Mozaiks, and all its dependencies already installed. The `docker run`
command starts that box and connects it to your MongoDB.

---

## Option 2: Full Local Stack with Docker Compose

Docker Compose starts the Mozaiks backend, MongoDB, and Keycloak with a single
command. Run the repository's web shell separately for browser access.

**Docker Compose** is a tool that reads a recipe file (`docker-compose.yml`) and
starts these backend services in the right order.

### What starts

| Service | Port | What it does |
| --- | --- | --- |
| **Mozaiks** (app) | `8000` | Studio API and AI runtime |
| **MongoDB** | `27017` | Database |
| **Keycloak** | `8080` | User login and authentication |
| **Postgres** | internal | Keycloak's own database (you don't interact with this) |

### Start the stack

First, copy your environment file:

```bash
cp .env.example .env
# Edit .env: fill in GEMINI_API_KEY (Google is the default provider), then set
# AUTH_ENABLED=true and AUTH_AUDIENCE=mozaiks-api.
# Set AUTH_JWKS_URL=http://keycloak:8080/realms/mozaiks/protocol/openid-connect/certs
# For browser sign-in, set VITE_OIDC_CLIENT_ID=mozaiks-studio and
# VITE_OIDC_AUTHORITY=http://localhost:8080/realms/mozaiks.
```

To run the stack without authentication instead, set `AUTH_ENABLED=false`,
`AUTH_ANON_ACCESS=open` and `MOZAIKS_APP_PORTS=127.0.0.1:8000:8000` in `.env`,
for the same reason as in Option 1. `MOZAIKS_APP_PORTS` is how Compose
publishes the app port. Unset, it is `8000:8000` (every interface), which suits
the default authenticated stack; `127.0.0.1:8000:8000` keeps other machines
out, although every container on the same Docker network can still connect.
On Linux, use Docker Engine 28.0 or later: older engines can let a machine on
the same network reach a container's address directly despite a `127.0.0.1`
publish.

Then start:

```bash
cd infra/compose
docker compose --env-file ../../.env up
```

The first run takes 30–60 seconds while Keycloak initializes. Once everything is
healthy:

- **Mozaiks API:** http://localhost:8000
- **Keycloak admin console:** http://localhost:8080 (default login: `admin` / `admin`)

From the repo root, start the browser shell in another terminal:

```bash
npm --prefix web_shell ci
npm --prefix web_shell run dev -- --host localhost --port 3000 --strictPort
```

Open **Studio** at http://localhost:3000/apps. The shell proxies API requests
to the backend on port `8000`; the included Keycloak client accepts its login
callback at `http://localhost:3000/auth/callback`.

### Stop the stack

```bash
docker compose down          # stop containers, keep your data
docker compose down -v       # stop containers and delete all saved data
```

### Environment variables

The app service reads the repo-root `.env`; `--env-file` also makes its values
available for Compose variable substitution. With the included Keycloak realm,
set these values:

| Variable | What it's for |
| --- | --- |
| `GEMINI_API_KEY` | Your Gemini key for the default provider. For OpenAI, set `OPENAI_API_KEY` with `LLM_PRIMARY_API_TYPE=openai` and `LLM_PRIMARY_MODEL` instead; see the provider note in Option 1. |
| `AUTH_AUDIENCE` | `mozaiks-api`, the API audience added to access tokens by the included browser client. |
| `AUTH_JWKS_URL` | `http://keycloak:8080/realms/mozaiks/protocol/openid-connect/certs` lets the backend container fetch Keycloak signing keys on the Compose network. |
| `VITE_OIDC_CLIENT_ID` | `mozaiks-studio`, the public browser client in the included realm. |
| `VITE_OIDC_AUTHORITY` | `http://localhost:8080/realms/mozaiks` for the local browser. |

Keycloak publishes its browser-facing `localhost` URL in OIDC discovery. The
backend uses `AUTH_JWKS_URL` for signing keys while discovery still provides
the expected token issuer. The MongoDB connection and Keycloak discovery URL
are pre-wired in the Compose file for local use.

### Upgrade an existing local Keycloak realm

Keycloak's `--import-realm` skips a realm already stored in its database. If
this stack existed before the `mozaiks-api` audience was added, restarting it
does not apply the new realm export. Keep the volumes and update only the
clients in the Keycloak admin console at http://localhost:8080:

1. Open the `mozaiks` realm. Keep its users, roles, and existing clients.
2. Under **Clients**, create `mozaiks-api` as an OpenID Connect client. Turn
   client authentication, standard flow, direct access grants, and service
   accounts off. It identifies the API audience and has no browser callback.
3. If `mozaiks-studio` does not exist, create it as a public OpenID Connect
   client with standard flow on, client authentication off, redirect URI
   `http://localhost:3000/auth/callback`, and web origin
   `http://localhost:3000`. If it exists, preserve its registered browser
   URLs and other settings.
4. On `mozaiks-studio`, open **Client scopes → mozaiks-studio-dedicated →
   Mappers**. Add an **Audience** mapper with **Included Client Audience**
   `mozaiks-api`, **Add to access token** on, and **Add to ID token** off. If
   the old `mozaiks-studio-audience` mapper exists, edit that mapper to use
   `mozaiks-api` and rename it; do not leave it adding the browser client as
   an API audience.
5. Set `AUTH_AUDIENCE=mozaiks-api` and keep
   `VITE_OIDC_CLIENT_ID=mozaiks-studio`. Restart the app service. In Keycloak's
   client-scope evaluator, verify an access token has `aud: mozaiks-api` and
   `typ: Bearer`, while the ID token has `aud: mozaiks-studio` and no API
   audience. Sign in again to obtain new tokens.

Do not remove the Keycloak or MongoDB volumes to apply this change; that would
delete local users or app data. Apply equivalent client and mapper changes to
your persistent realm before enabling the updated production host.

---

## Option 3: Production Server

The production compose file (`infra/compose/docker-compose.prod.yml`) is the same
stack but hardened for a real server:

- No default passwords — all secrets must be set explicitly
- Keycloak runs in production mode (faster, no dev-mode warnings)
- You must set `KC_HOSTNAME` to your actual domain
- Keycloak requires a separate operator-owned realm import with HTTPS browser
  callbacks and origins. The included local realm cannot pass the production check.
- The bundled MongoDB has no authentication, so it is published on `127.0.0.1`
  only, which keeps other machines out. The runtime reaches it over the Compose
  network. On Linux, use Docker Engine 28.0 or later: older engines can let a
  machine on the same network reach a container's address directly despite a
  `127.0.0.1` publish.

Copy `factory_app/app/brand/realm-export.json` to a file **outside this repository**.
In that copy, replace the `mozaiks-studio` client's local `redirectUris` and
`webOrigins` with the exact HTTPS callback and origin for your deployed browser.
Set `MOZAIKS_PROD_REALM_IMPORT_PATH` to the absolute path of that JSON file in
the Compose `--env-file`. Keep the file private if it contains provider secrets.
Set `KC_HOSTNAME` to the public Keycloak hostname and configure the browser's
`VITE_OIDC_*` values and backend `AUTH_AUDIENCE` for those clients. The
`keycloak-realm-check` service rejects missing imports, localhost or wildcard
callbacks, non-HTTPS origins, and a local Keycloak hostname before Keycloak starts.

```bash
# Build the runtime image from one commit, as in Option 1
rev="$(git rev-parse HEAD)"
git archive "$rev" | docker build -t mozaiks/runtime:latest -f infra/docker/Dockerfile \
  --build-arg MOZAIKS_SOURCE_REVISION="$rev" -

cd infra/compose
docker compose --env-file ../../.env -f docker-compose.prod.yml up -d
```

The `-d` flag runs everything in the background. Start the stack without
`--build`: the Compose file does not pass `MOZAIKS_SOURCE_REVISION`, so an
image it builds from the working folder records no commit, and Studio then
refuses to hand out the apps it builds (`RUNTIME_REVISION_UNKNOWN`). For those
apps to be handed out, the commit must be on the `main` branch of the Mozaiks
repository on GitHub. The production Studio runs the Factory and workflows
built into the image at that commit; it does not mount `factory_app/workflows`
from the host and ignores `MOZAIKS_WORKFLOWS_PATH` and
`MOZAIKS_FACTORY_APP_PATH` from the env file, so a workflow change needs an
image rebuild.

Required environment variables for production (set these in `.env`):

| Variable | What it's for |
| --- | --- |
| `GEMINI_API_KEY`, or `OPENAI_API_KEY` with `LLM_PRIMARY_API_TYPE=openai` and `LLM_PRIMARY_MODEL` | Model provider key. Studio builds need Gemini or OpenAI; see the provider note in Option 1 for Anthropic. |
| `KC_ADMIN_USER` | Keycloak admin username |
| `KC_ADMIN_PASSWORD` | Keycloak admin password |
| `KC_DB_PASSWORD` | Password for Keycloak's internal Postgres database |
| `KC_HOSTNAME` | Your public domain (e.g. `mozaiks.yourdomain.com`) |
| `MOZAIKS_PROD_REALM_IMPORT_PATH` | Absolute path to the operator-owned Keycloak realm JSON, outside this repository. |
| `AUTH_AUDIENCE` | `mozaiks-api` for the included realm, or your dedicated API audience. Compose requires this value and the runtime verifies it on every token. |

This compose file always connects the runtime to its bundled MongoDB
(`mongodb://mongo:27017/mozaiksai`). A `MONGO_URI` in `.env` is not read by
it. To use your own MongoDB, run the image directly (Option 1) or with Helm
(Option 4), where `MONGO_URI` is honored.

Keycloak's `--import-realm` applies the file only when the realm does not already
exist in its database. On an existing deployment, inspect and update the live
Keycloak client redirects and origins through the Keycloak administration path;
changing the JSON file alone does not migrate that realm. Verify an actual
browser login and the expected token audience before opening access.

!!! tip "Put Mozaiks behind a reverse proxy"
    In production, put a reverse proxy (nginx, Caddy, Traefik) in front of port
    `8000` to handle HTTPS, certificates, and domain routing. The container
    exposes HTTP — the proxy handles TLS.

---

## Option 4: Kubernetes with Helm (for scale)

!!! note "You probably don't need this yet"
    If you're running Mozaiks for one team or a small number of users, Docker
    Compose is simpler and sufficient. Come back to this when you need to run
    across multiple servers or handle significant load.

**Kubernetes** is a system for running containers across multiple servers
automatically. It handles restarts when something crashes, scales up when load
increases, and distributes traffic across copies of your app.

**Helm** is the package manager for Kubernetes — similar to how `pip` installs
Python packages. Instead of writing dozens of Kubernetes config files yourself,
Helm lets you install and configure Mozaiks using a pre-built chart and a single
settings file.

The Mozaiks Helm chart lives at `infra/helm/mozaiks/`. It handles:

| What | Plain English |
| --- | --- |
| Deployment | How many copies of Mozaiks to run (default: 2) |
| Auto-scaling | Spin up more copies when CPU or memory is high |
| Ingress | Route your domain name to the app |
| Health checks | Restart a copy automatically if it stops responding |
| Storage | Optional persistent disk for generated artifacts |
| Availability guarantee | Always keep at least 1 copy running during updates |

### Install

```bash
# Install into a Kubernetes cluster
helm install mozaiks ./infra/helm/mozaiks

# Or override settings
helm install mozaiks ./infra/helm/mozaiks \
  --set ingress.enabled=true \
  --set ingress.hosts[0].host=mozaiks.yourdomain.com \
  --set replicaCount=3
```

### Secrets

Helm does not store secrets in its chart. Before deploying, create a Kubernetes
secret with your credentials:

```bash
kubectl create secret generic mozaiks-secrets \
  --from-literal=GEMINI_API_KEY=... \
  --from-literal=MONGO_URI=mongodb+srv://... \
  --from-literal=INTERNAL_API_KEY=$(openssl rand -hex 32)
```

The chart picks up that secret automatically via `secretRef.name: mozaiks-secrets`
in `values.yaml`.

### Customize settings

Copy `infra/helm/mozaiks/values.yaml` and edit what you need:

```yaml
# my-values.yaml
replicaCount: 3

ingress:
  enabled: true
  hosts:
    - host: mozaiks.yourdomain.com
      paths:
        - path: /
          pathType: Prefix
  tls:
    - secretName: mozaiks-tls
      hosts:
        - mozaiks.yourdomain.com

autoscaling:
  enabled: true
  minReplicas: 2
  maxReplicas: 10
```

Then deploy with your overrides:

```bash
helm install mozaiks ./infra/helm/mozaiks -f my-values.yaml
```

---

## Monitoring

Mozaiks exposes health probes, a log file and optional traces. It exports no
Prometheus metrics.

- Use `GET /api/health/live` for liveness and `GET /api/health/readiness` for
  readiness. Readiness returns 503 when MongoDB, the transport or app startup is
  not healthy.
- Logs are written to `mozaiks.log` under `LOGS_BASE_DIR` (`/app/logs` in the
  container). Set `LOGS_AS_JSON=true` to write that file as JSON lines for a
  log collector.
- To send agent and LLM-call traces to an OpenTelemetry collector, set
  `AG2_OTEL_ENABLED=true`, `AG2_OTEL_EXPORTER=otlp` and
  `OTEL_EXPORTER_OTLP_ENDPOINT`, and install `pip install "mozaiks[tracing]"`.

[Monitoring and Alerting](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/alerting.md)
lists the log events to alert on and every setting.

---

## About Keycloak

**Keycloak** is an open-source authentication server. When enabled, it manages
user accounts, handles login pages, issues tokens, and controls who can access
what — so Mozaiks doesn't have to build any of that itself.

### Do you need it?

| Situation | Auth setting |
| --- | --- |
| Local development, just you | Explicit development environment, `AUTH_ENABLED=false`, and intended local roles |
| Team internal use | Configure an OIDC provider, such as Keycloak, and the browser client |
| Public-facing production | Authentication enabled with a configured provider and backend token validation |

### What Mozaiks pre-configures

Local Compose imports `factory_app/app/brand/realm-export.json`. It is a
repo-local Keycloak seed with a public `mozaiks-studio` browser client, a
separate `mozaiks-api` audience client, and localhost browser callbacks.
Production Compose imports only the operator-owned file named by
`MOZAIKS_PROD_REALM_IMPORT_PATH`, after validating its HTTPS callbacks and
origins. Configure public `VITE_OIDC_*` settings alongside backend auth settings.
Generated apps carry provider-neutral auth behavior in `app/config/auth.yaml`;
provider-specific realm export or social-login setup remains an operator/host
concern.

### Token audience

The imported `mozaiks-studio` client has standard OIDC flow enabled, client
authentication off, and an Audience mapper that adds `mozaiks-api` to access
tokens' `aud` claim, but not to ID tokens. Set `AUTH_AUDIENCE=mozaiks-api`
and `VITE_OIDC_CLIENT_ID=mozaiks-studio`. Its callback is
`http://localhost:3000/auth/callback`; update the client redirect URI and web
origin before using another browser URL. Keep the browser client public and use
authorization code flow with PKCE.

If you register another client, add an **Audience** mapper to it (**Client
scopes → <client-id>-dedicated → Add mapper → By configuration → Audience**).
Set **Included Client Audience** to a separate API client, turn **Add to access
token** on and **Add to ID token** off, and set `AUTH_AUDIENCE` to that API
client ID. The Compose backend also requires Keycloak's signed `typ: Bearer`
access-token claim; the built-in `keycloak` adapter enforces it directly.

With the `jwt` provider, Mozaiks checks the access token's `aud` claim against `AUTH_AUDIENCE`.
It refuses to start with JWT authentication enabled and no `AUTH_AUDIENCE`,
and it rejects tokens whose `aud` does not include that value, such as tokens
issued to the realm's other clients. With the
`keycloak` provider (`KEYCLOAK_URL` + `KEYCLOAK_REALM`) the same rule applies to
`KEYCLOAK_CLIENT_ID`, which must name the API audience client.

Do not use Keycloak's shared `account` audience for either setting. Tokens
issued to unrelated clients can carry it, so it does not bind a token to
the Mozaiks API.

### Admin access and email verification

Factory's **Open as owner** action opens the generated app's configured login
route with `?owner=1`. For a self-hosted export, configure the OIDC environment
settings and register its callback URL, then open that same route on your app.
Create or invite the owner account through your identity provider and choose
its password there. Use the owner email listed in `app/app.json` `admins`.
After sign-in, the app checks Admin access with its backend and offers
**Open Admin** when that check succeeds. **Sign in again** requests provider
reauthentication after a denied check.

An address in `app/app.json` `admins` grants admin only once Keycloak marks
that email verified (the token's `email_verified` claim is `true`). The
included local realm allows self-registration and has no mail server, so it
does not verify email: a freshly registered account is not an admin, even with
an allowlisted address. Otherwise anyone who registered first with an admin's
address would become an admin.

On the packaged Compose stack, mark the admin's email verified by hand:

1. Open the Keycloak admin console at `http://localhost:8080/admin/` and sign
   in as `KC_ADMIN_USER` with `KC_ADMIN_PASSWORD`. That account belongs to the
   `master` realm.
2. Open the realm list at the top of the left sidebar and choose **mozaiks**.
   Accounts created through the Mozaiks sign-in page live in `mozaiks`, not in
   `master`.
3. Go to **Users**, search for the admin's address, and click the username.
4. On the **Details** tab, turn **Email verified** on and click **Save**.
5. Sign out of Mozaiks and sign in again. The new access token carries
   `email_verified: true`.

A role in the token is the other way to grant admin, but the packaged setup
does not provide one. The realm defines no `admin` role, and the Compose
backend uses the generic `jwt` provider. That provider reads roles only from
the top-level claim named by `AUTH_ROLES_CLAIM` (default `roles`), not from
Keycloak's `realm_access.roles`. To grant admin by role, in the `mozaiks`
realm:

1. **Realm roles → Create role**: name it `admin` and save.
2. **Users → the user → Role mapping → Assign role**: assign the realm role
   `admin`.
3. **Clients → mozaiks-studio → Client scopes → mozaiks-studio-dedicated →
   Add mapper → By configuration → User Realm Role**: set **Name** and
   **Token Claim Name** to `roles`, keep **Multivalued** on, turn **Add to
   access token** on, and save.
4. Sign in again.

The `keycloak` provider (`AUTH_PROVIDER=keycloak` with `KEYCLOAK_URL`,
`KEYCLOAK_REALM` and `KEYCLOAK_CLIENT_ID`) reads `realm_access.roles` itself,
so it needs the role but not the mapper.

For a deployed realm, configure SMTP (**Realm settings → Email**) and turn on
**Realm settings → Login → Verify email**, or turn off **User registration**
and create accounts yourself. The packaged realm leaves verification off
because Compose ships no mail server and Keycloak would block every login on
an email it cannot send. See
[Admin allowlist needs a verified email](../architecture/verified/auth-setup.md#admin-allowlist-needs-a-verified-email)
for other providers.

For detailed Keycloak configuration (custom domains, social login, external IdPs)
see [Auth Setup](../architecture/verified/auth-setup.md).
