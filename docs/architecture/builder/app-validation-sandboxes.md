# App Validation Sandboxes

How generated apps are built, validated, and previewed before deploy — the
three strategies, every environment variable, and hosted activation. The
ownership boundary against AG2's agent-level execution is defined in
[ag2-ownership-boundary.md](../workflows/ag2-ownership-boundary.md)
(Sandbox Execution Boundary).

## Strategies

Resolution precedence: explicit `MOZAIKS_APP_VALIDATION_STRATEGY` environment
setting → tool argument → `app_validation_strategy` context variable → automatic (`docker` when a
daemon is reachable → `skip`). E2B is never selected
automatically: Docker is the default when available. E2B is selected only when
the workflow or operator explicitly selects it. Build validation uses
`MOZAIKS_APP_VALIDATION_STRATEGY=e2b`; artifact preview uses the separate
`MOZAIKS_PREVIEW_PROVIDER=e2b`. Both require `E2B_API_KEY`.
An operator setting is authoritative: generated tool arguments cannot bypass it
by selecting `skip` or another provider. Invalid operator values fail.
`AppValidationAgent` copies a supplied context strategy; otherwise its nullable
request defers to this resolver. It does not infer `skip` from a test-like brief.

| Strategy | Runs where | Preview URL | Cost | Intended for |
|----------|-----------|-------------|------|--------------|
| `e2b` | Hosted e2b cloud sandbox | separate Studio session | per sandbox-minute (COGS) | Hosted product — browser-only users |
| `docker` | Local Docker container | separate Studio session | free | OSS self-hosters / local dev |
| `skip` | — | no | — | Deterministic tests only; unverified build blocks export and promotion |

Readiness requires both deterministic acceptance and build execution to pass.
Skipped or pending required checks cannot certify readiness. When no bounded
recovery or repair can run next, the validation tool writes the protected
`app_validation_ends_run` flag and a failure message; the existing AG2 graph ends
the run once rather than asking for a reply that would repeat the same checks.
Messages distinguish incomplete validation from an unavailable environment and
do not assert that an unverified app is defect-free.

When the gate requests task recovery or assigns an artifact repair, the Studio
auto-tool reports `pending` to chat. The failed checks remain in the validation
evidence and export stays blocked. This keeps an intermediate rejection from
leaving a permanent failure warning after the correction succeeds. If the gate
ends the run, the tool reports `failed` and the blocking message remains visible.

Build execution failures use that same approved-task repair policy after acceptance
passes. TypeScript, webpack and supported Vite diagnostics resolve only against the
actual staged app root and build working directory; ANSI formatting grants no path
authority. A repair requires one approved owner and accepted task/prerequisite
evidence, within the existing attempt and no-progress limits. Unknown or unowned
paths, exhausted repair, and incomplete/unavailable validation end as failed with
an explanation, without an empty request for user input. Acceptance remains a
separate passed result when only the later build failed; combined readiness stays
false until both gates pass. A successful static acceptance does not erase build
errors or authorize export.

All sandbox strategies route through the `SandboxPort` seam
(`mozaiksai/core/ports/sandbox.py`, Tier 1 stable) and its adapters.
Sandboxes are **ephemeral workspaces, never truth stores** — outcomes
persist into build records; the sandbox itself is disposable.

The Docker adapter connects only to the local daemon. Its CLI subprocess
ignores inherited `DOCKER_HOST`, `DOCKER_CONTEXT`, Docker CLI config, and model
credentials.
One-shot `app_validation` sessions have no network and publish no ports; the
validation tool sets that purpose itself even when supplied other metadata.
Before candidate files are staged, build validation requires a locally inspected
immutable image ID in `MOZAIKS_APP_RUNTIME_IMAGE_ID` and runs that exact image.
No image is pulled automatically. On Windows, `scripts/run-studio.ps1` and
`scripts/run-backend.ps1` build `infra/docker/Dockerfile.preview` as
`mozaiks-sandbox:local` and start the backend with that image's ID,
unless the ID is already set in the shell or `.env`
(`scripts/validator-image.ps1`). When no packaged Mozaiks file in the checkout
has an uncommitted, hidden or ignored change, the script builds the image from
that commit's files (`git archive`) and labels it
`org.mozaiks.source-revision=<commit>`; otherwise it builds the working files
and records no commit. Studio pins a generated app to its own
commit only when that label equals it, so the app installs the runtime its
checks ran on (otherwise `RUNTIME_REVISION_MISMATCH`). When the operator explicitly selects
`MOZAIKS_APP_VALIDATION_STRATEGY=docker` and no well-formed image ID is set,
AppPlanAgent's second auto tool (`require_app_validation_setup`, which runs
after `review_app_build_plan` in the same turn) withdraws the reviewed plan and
ends the run with a setup message before any build task is dispatched, because
such a build could only end unverified. Plan review stays a pure validator, so
retry re-admission and planning-only callers are unaffected. Automatic and E2B
strategies keep reporting a missing image at validation. The Docker image filesystem is read-only;
generated files and build output are confined to bounded disposable tmpfs space
as a non-root user. A missing image, unavailable sandbox or unconfirmed cleanup
fails build validation and blocks promotion. Generated package scripts never
execute as host npm subprocesses.
Canonical builds also mount a 16 MiB writable Tailwind source-link directory in
the read-only shared shell. Link setup is required for validation: a failed link
fails the build instead of silently omitting generated UI classes from CSS.
App build requests are limited to 120 seconds per command and session; larger
values are capped, and nonpositive values fail before allocation. The Docker CLI
adapter captures at most 1 MiB from each output stream and terminates commands
that exceed the limit, so candidate output cannot grow host memory without bound.
Validation receives only the fixed nonsecret sandbox resource paths. Explicit
`MOZAIKS_PREVIEW_ENV_*` values are reserved for interactive preview sessions and
are never forwarded into build validation.
Canonical compilation and the shared shell build use dependencies already in
the preview image. Interactive Studio preview sessions remain separate and
network-capable, so this isolation does not authorize private repository
candidate previews.

Canonical app bundles do not own an npm project. Build validation stages bundle
members into the existing standalone workspace layout, compiles generated Python,
and builds the packaged shared web shell against that app workspace. Agent-provided
commands cannot replace these checks. The same checks run for Docker and E2B.
Compilation does not bind or invent app identity before export. Static acceptance
still checks schemas, references, module implementation, and runtime loading.
Interactive runtime/browser acceptance is a separate step, not implied by a build.

Studio runs AppGenerator's validation tool after each candidate and sends
verified failures back through the approved task inventory. The compiler
fallback accepts a single source location from the failed canonical Python or
Vite command after sandbox teardown. A successful static scan preserves the
last repair outcome. If a worker saves a response and the same diagnostic
recurs, Factory stops selecting that task for the unchanged failure.

For local Docker validation with a pinned preview image, install Python
Playwright and its Chromium browser in the Studio environment and set
`MOZAIKS_APP_BROWSER_CHECKS=1` before starting Studio. This optional check
runs automatically after a passing build, including saved draft revalidation.
It boots an offline candidate under the build owner. Chromium fills supported
public, text-only schema forms with a unique value and intercepts the submit
before it writes data. A missing required key or a forbidden extra key must
match both the observed payload and a defect in that page's submit mapping.
Only the page's approved task can be selected. Factory gives that worker its
accepted prerequisites and repeats validation after the response. The page
compiler folds typed modal targets into action payloads before checking
reachability so a repair preserves existing controls without adding duplicates.

The result lives in `app_validation_result.generated_ui_browser`. Export
requires matching snapshot and image evidence and repeats the check when
export scaffolding changes the snapshot. Unsupported apps, including apps
requiring sign-in, get `not_applicable` with zero checks. A missing runner,
stale snapshot, timeout or failed cleanup blocks export without dispatching
a worker. This check covers request construction. A separate journey must
still verify writes, reloads, authorization and other user-visible behavior.

AppGenerator's runtime smoke seeds subscription assignments in its disposable
database from the configured assignment store and the declared data-contract
fields and unique indexes. This gives each synthetic user a distinct valid
assignment without relaxing the app's index checks. Unknown required fields
without declared defaults fail the smoke instead of receiving invented values.
Restore and activation read the owned artifact through the canonical content store,
verify its archive identity and SHA-256, and consume those same verified bytes.
Records without this identity must be validated and saved as a new canonical
artifact before activation. A saved inline refinement draft can be revalidated
with `POST /api/studio/build/artifacts/{artifact_version_id}/revalidate`, which
verifies its archive identity and reruns validation; any other record needs the
build workflow to produce that new artifact. Source checks on a refinement alone
do not certify the whole app build.
One-shot validation always terminates its sandbox and returns `preview_url: null`.
For Docker, a caller may supply a unique 32-character lowercase hexadecimal
`allocation_id` in sandbox metadata. The adapter validates it and labels the
container `mozaiks.sandbox.allocation` before allocation. This optional label
identifies an allocation for recovery; it does not replace preview-manager
identity or establish authorization by itself.
The shared shell bundles its fallback logo and does not require undeclared
app-owned background images. Existing preview templates must be rebuilt to pick
up frontend changes; host-side lifecycle updates do not update template contents.

## Operating Rule

The Factory uses two intentionally separate sandbox paths. AG2
`SandboxShellTool` and `SandboxCodeTool` execute commands or code for an agent's
bounded assignment. Mozaiks `SandboxPort` starts and validates the complete
generated application. An agent's successful command is not application
acceptance, and application preview is not an agent shell. The authoritative
decision and configuration matrix is [ADR 0010](../../adr/0010-agent-and-app-sandbox-execution-boundary.md).

## Live preview sessions (AppWorkbench)

The internal sealed candidate path is an offline boot check before an
interactive review surface exists. A trusted host passes a canonical archive,
its exact digest, owner/build identity, and a local `sha256:` preview image ID
to `ArtifactPreviewSessionManager.create_sealed_candidate`. The archive accepts
only `app/`, `workflows/`, and root `requirements.txt` files. The input ZIP is
limited to 80,000,000 bytes; its files are limited to 2,000 entries,
64,000,000 total bytes, and 8,000,000 bytes each, matching App Zero's
candidate preparation limits. It is validated before Docker allocation.
`requirements.txt` is staged as identity-bound read-only source and is never
installed at runtime. The trusted caller must attest the local image's build
source and installed dependencies against the candidate's framework pin and
provenance before claiming exact candidate behavior. Source is staged once,
read-only to the app UID. Docker has no network or published ports, and the
per-app Vite dependency cache uses a bounded disposable `.vite-apps` tmpfs.
The sealed container reserves up to 512 MiB of temporary space for MongoDB
journal files and diagnostics within its existing 2 GiB memory limit.
The manager returns health and identity without a preview URL. This does not
provide a browser preview or authorize promotion. It boots the framework
platform host. Hosted product entrypoints need a trusted fixed host selection
before their behavior can be claimed. A trusted caller must verify the owner and build
identity before stopping the session through the existing manager. Generic
preview routes hide sealed sessions. Boot health is a point-in-time result:
repeated create calls can return the cached active state. An authorized caller
must use `status()` and account for its ten-second health-check interval before
reporting a session as currently live.

For [automatic private record checks](../foundations/app-intelligence-user-journey.md#automatic-private-record-checks),
Factory supplies a fresh public verification key to the internal sealed
candidate manager. The pinned preview image must include
`mozaiksai.core.sandbox.preview_identity`. The image serves that key on
loopback for the platform JWT verifier. The host keeps the signing key and
issues short-lived test identities for one app and workspace. Each browser
context verifies its own ordinary profile through `/api/me` before testing.
There is no Studio sign-in, operator credential, external identity provider
or live app data in this check. Interactive preview sign-in is unchanged.

The manager checks the authenticated manifest and auth contract before
allocation. It refuses to reuse an active session for a new key. A missing
verifier or an incomplete run leaves permission coverage unverified. The
preview ledger and journey report contain no signing keys or user tokens.

The E2B adapter also recognizes the internal sealed candidate purpose. It
requires a specific `template:build_id` reference and rejects guest environment
values at creation and command execution,
requests denied internet egress, token-gated port access, and kill-on-timeout,
confirms those settings through E2B's session information, and withholds the
provider URL. After a worker restart, every sealed session is refused on
reconnect because E2B's connect operation may resume it after inspection.
Teardown kills by ID without resuming the sandbox. Missing provider purpose
metadata also fails closed. A future owner proxy must keep
E2B's traffic token server-side. The manager remains Docker-only until E2B has equivalent
immutable staging, product-host boot, private owner-authorized proxying, and
live acceptance evidence. Ordinary E2B artifact previews retain their existing
interactive behavior and must not be used for private repository candidates.

Beyond one-shot validation, the Studio host mounts an artifact preview session
API so the AppWorkbench can boot and restart a saved generated bundle on demand.
A refinement selects a new artifact version and clears the old preview; the
user starts the new version explicitly.

### Preview and brand context

The build workspace keeps the management app's branding while the generated
app runs in its own iframe with its own shell, theme, fonts, and assets.
Selecting a build does not apply the generated app's theme to the workspace.
The shared theme loader applies declared fonts and colors from that app's
`brand/theme_config.json`. It accepts an additional theme overlay only from a
`source: custom` response whose `app_id` matches the active app. A standalone
host returning its full declarative config from `/api/themes/{app_id}` does
not replace those explicit brand values with the config's shorthand defaults.
Omitted brand tokens inherit the app's selected light/dark appearance and font
presets so a partial color override keeps readable background and text colors.
The preview header says **Draft app preview**, identifies the saved version,
and explains that the preview is temporary. Starting or interacting with a
preview does not publish the app.

**Open draft preview** opens the running app in a separate tab, leaving the
build workspace open in the original tab. The shared shell shows a small
**Draft preview** indicator in the app, including after navigation or while
sign-in settings load. Sandbox sessions set `VITE_MOZAIKS_PREVIEW=true` through
their resource environment; preview environment overrides cannot turn it off.
The indicator uses a neutral style and does not intercept clicks. Normal app
and management launches do not display it.

**Stop preview** confirms sandbox teardown and releases its capacity. Starting
a different saved version from the same workbench stops its previous preview
first. Leaving the workspace alone does not stop a preview opened separately;
its absolute lifetime still applies.
When a saved-review chat opens another app, the preview hook is recreated. If
the owner's preview quota is full, Start reads the owner's durable preview
handles, stops the older session, then retries allocation once. An unavailable
recovery read or failed stop leaves the quota occupied and shows an error.

App Zero follows the same rule: its preview can share the Mozaiks logo while
the draft indicator identifies the separate runtime. Its own admin pages do
not serve as a return link to the original build workspace. Existing sandbox
templates must be rebuilt to include the indicator in the shared shell.

Hosted management apps can reuse the Studio app directory and dashboard with
explicit navigation and Factory identity inputs. Management links retain the
hosted app record's route identity; build reads validate the target app and
registry binding, and workflow launches use that registry's execution host.
These identities do not change the management shell's branding.

### Session ownership

- Manager: `mozaiksai/core/sandbox/preview_sessions.py`
  (`ArtifactPreviewSessionManager` over `SandboxPort`; one session per
  host/user/artifact version, with an absolute `SANDBOX_TTL_MINUTES` deadline).
- Routes (Studio host, `mozaiksai/hosts/routers/sandbox.py`):
  `POST /api/artifacts/{artifactId}/sandbox?build_registry_id=...` (create/reuse),
  `POST /api/sandbox/{id}/sync`, `POST /api/sandbox/{id}/start`,
  `GET /api/sandbox/{id}/status`, `POST /api/sandbox/{id}/stop`,
  `GET /api/sandbox` (owner's sessions across builds),
  `GET /api/sandbox?build_registry_id=...` (one owned build),
  `WS /ws/sandbox/{id}` (status stream). Every operation checks the authenticated
  host and owner, including the WebSocket before acceptance. Creation resolves
  the registry's target and verifies the saved app-bundle binding and archive
  digest before allocating a sandbox. Binary assets are retained.
- Provider resolution mirrors the validation ladder's preview-capable rungs:
  e2b only when `MOZAIKS_PREVIEW_PROVIDER=e2b` and its key are configured,
  otherwise local Docker. With neither, the create call returns 503 with a
  clear message (`skip` builds have no live preview).

The canonical supervisor runs the existing platform host, shared web shell,
and a private MongoDB in the sandbox. App files mount under `app/`, workflows
remain beside `app/`, and deployment support files stay at workspace root.
When the selected app record pins a workflow bundle, Studio verifies that
exact record against the same app, owner and build registry. Studio checks the
archive digest and mounts the declared workflows under `workflows/<name>/`.
Missing, conflicting, or out-of-scope files block allocation. An app without a
separate workflow bundle uses its own archive. Stop and reopen an existing
preview to load this composition into a fresh workspace.
The preview URL is returned only after backend, frontend, and the frontend's
shell-config proxy pass health and target-identity checks. Status checks clear
the URL after failure or expiry. A health check is not functional acceptance:
exercise the generated screens, actions, permissions, and persistence too.

For both sealed and editable previews, readiness checks share a deadline
of 120 seconds by default, capped by the remaining session lifetime. The
manager gives each probe the remaining time, rejects late results and retries
only a completed `check` reporting that startup is still in progress (exit 4).
Exit 0 signals readiness and exit 3 reports a configuration error. A timeout
or other command failure triggers cleanup without launching another probe.
This avoids overlapping checks when a provider disconnects.

Rebuild the Docker preview image or E2B template with the matching runtime
before adopting the manager. The probe now skips Studio and app startup
imports. Older probes return exit 1 while starting, which the manager treats
as a command failure because it can also indicate a lost connection.

Preview pins both `MOZAIKS_APP_DATABASE_NAME` and
`MOZAIKS_APP_DATA_DATABASE_NAME` to `mozaiks_preview` inside its private Mongo.
Generated module `ctx.persistence` reads the first setting; account export and
deletion resolve their database through `app_data_from_context(None, contract={})`,
which prefers the second. Different values silently send account handlers to an
empty database instead of the app's records. This is preview-only composition;
normal host database precedence and explicitly bound app-data contracts remain
unchanged. The standard module executor does not supply `app_slug`, so account
handlers using the same module/entity IDs with `collection_name_for` also use
its default slug. Custom naming inputs are not inferred from app display names.

### Preview auth posture

A public app (no auth contract) is previewed as its visitors see it. The
preview environment sets `AUTH_ENABLED=false`, `AUTH_PROVIDER=none` and
`AUTH_ANON_ACCESS=public` unconditionally and drops `AUTH_ANON_ROLES`, so a
forwarded `MOZAIKS_PREVIEW_ENV_*` value can neither give the preview
development access nor stop it starting. `AUTH_ANON_SCOPES` is kept, so a
preview matches its deployment: pages and module actions run with the
visitor's scopes and admin pages stay closed. An app with an auth contract
keeps authentication on in its preview.

This matters most on E2B: the SDK makes a sandbox's ports public by default,
so anyone who holds a preview URL can reach the preview. The posture is set
inside the sandbox by the packaged runtime, so it takes effect only in a
`mozaiks-sandbox:local` image and an E2B template rebuilt from a revision that
includes it; rebuild both after upgrading.

The preview regression writes through the executor's real scoped persistence
context, then calls the account routes through a registered canonical handler
against an in-memory Mongo substitute. It checks export, owned deletion, repeat
deletion, and preservation of other users/apps. Direct helper tests with a
preselected database do not cover this environment-resolution boundary. Existing
preview images must be rebuilt to pick up supervisor changes; live functional
acceptance must recheck account routes against stored app data.

File synchronization rejects destination aliases before provider writes. Docker
extracts files as its configured sandbox user so later replacement and deletion
work without root privileges. A partial or cancelled sync invalidates the session;
recreate it rather than launching a partially updated app. Cleanup retains state
  unless the provider confirms termination or that the sandbox is already absent.

### Local Docker setup

Build the preview image from the commit the Factory host runs, recording that
commit, from the root of that checkout:

```bash
rev="$(python -m mozaiksai.source_revision --clean-head)" &&
git archive "$rev" | docker build -t mozaiks-sandbox:local -f infra/docker/Dockerfile.preview   --build-arg MOZAIKS_SOURCE_REVISION="$rev" -
```

`--clean-head` prints the checkout's commit only when no packaged Mozaiks file
has an uncommitted, hidden or ignored change, the same check Studio applies,
and `git archive` sends exactly that commit's files. Then set
`MOZAIKS_APP_RUNTIME_IMAGE_ID` to the ID from
`docker image inspect --format '{{.Id}}' mozaiks-sandbox:local`. An image
built without `MOZAIKS_SOURCE_REVISION`, or from another commit, still
validates apps, but they cannot be downloaded (`RUNTIME_REVISION_MISMATCH`):
Studio pins an app only to a commit the image records. On Windows,
`scripts/run-studio.ps1` builds the image this way.

The image includes the installed OSS runtime, frontend dependencies, and Mongo.
Generated `requirements.txt` installs against the image's dependency constraints.
The preview drops the bundle's Mozaiks runtime line before installing, because
the image already is the runtime; only the app's other packages are installed.
The requirements scanner maps `bson` imports to `pymongo`, which supplies the
MongoDB driver's BSON implementation.
The install runs in the sandbox user's site directory with pip's
`--break-system-packages` option because the disposable image uses Debian's
externally managed Python. It does not install into the operator's Python.
Containers use an unprivileged user, dropped capabilities, resource limits, and
random loopback-only frontend/backend ports. No Docker socket, host workspace,
or Factory database is mounted into the app.

### Hosted E2B template setup

The hosted E2B template must be derived from the same canonical preview image,
not a second hand-maintained environment. Run the repository helper in dry-run
mode to inspect the build:

```bash
python scripts/build_e2b_preview_template.py
```

After the operator has approved the hosted-provider cost, submit the explicit
build:

```bash
python scripts/build_e2b_preview_template.py --name mozaiks-preview --confirm-paid-build
```

The helper consumes the committed `infra/docker/Dockerfile.preview`, requires
`E2B_API_KEY` and a clean Git checkout, and prints build progress, template/build
identifiers, the OSS source SHA, and a SHA-256 digest of the staged context. Save
those values together and compare the source SHA with the App Zero OSS pin used
for live acceptance. An alternate `--dockerfile` must also be tracked in the
same checkout. The resulting name or ID belongs in `E2B_TEMPLATE` or
`SANDBOX_TEMPLATE`; credentials remain in the operator environment. The helper
does not run automatically during app generation or CI.

The staged upload is built from tracked files in the commit's declared
framework, frontend, `logs` package, and packaging paths. Tracked screenshot
fixtures under `web_shell/logs` are included. Files ignored by Git, including
local `.env` values, `node_modules`, generated Tailwind source junctions,
caches, build output, browser reports, and runtime logs, are not staged.
Tracked links are rejected. Uncommitted changes or untracked files require a
fresh clean checkout before the paid build. Dry-run mode does not stage or
upload files.

Use `MOZAIKS_PREVIEW_ENV_<NAME>` to configure the interactive preview
environment. Factory API keys, credentials, and database URLs stay in Studio.
The manager also supplies the canonical image's three nonsecret
frontend/Factory resource paths, because E2B template-build ENV is not retained
as session environment. Public apps may declare `authRequired: false`.
Authenticated apps require a configured OIDC provider.

### Studio-managed Keycloak clients

For local Docker previews, Studio can create a public OIDC client for each
authenticated preview. Configure Studio with the native Keycloak adapter and
create a dedicated confidential service-account client in the same realm.
Grant the account the realm's `realm-management` client role `manage-clients`
for registration and cleanup. Disable browser and password flows on this
service account.

Set `MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID` and
`MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET` in the Studio host environment.
Keep both values in Studio's configuration outside `MOZAIKS_PREVIEW_ENV_*`.
If the public Keycloak URL is unreachable from Docker, set
`MOZAIKS_PREVIEW_ENV_AUTH_JWKS_URL` to the same realm's container-reachable
signing keys endpoint.

Studio registers the exact Docker loopback origin and callback path declared
in the app's auth contract. Each preview client requires PKCE and receives its
own API audience and target app identity. The browser can reuse the Studio
realm session. Studio revokes the client when the preview stops, expires, or
fails to start. Keep the registrar configuration available until managed
previews are cleaned up. Studio retains the cleanup record if revocation fails.
Use the realm's standard `basic`, `profile`, and `email` client scopes with
their standard mappers. These scopes must keep the Studio API audience out of
preview tokens.

With registration enabled, local Docker allocations give Studio two extra
minutes to revoke the callback while Docker still owns the port. The app
runtime keeps the original preview expiry. A Docker stop outside Studio or an
outage longer than this grace period can leave a callback registered after the
port is released. Studio retries revocation when it can reach Keycloak again.

### Manually configured OIDC clients

For other preview configurations, register the app's browser client with the
published preview callback origin. One local JWT configuration is shown below.

```dotenv
MOZAIKS_PREVIEW_ENV_AUTH_PROVIDER=jwt
MOZAIKS_PREVIEW_ENV_AUTH_ISSUER=http://localhost:8080/realms/local-preview
MOZAIKS_PREVIEW_ENV_AUTH_JWKS_URL=http://host.docker.internal:8080/realms/local-preview/protocol/openid-connect/certs
MOZAIKS_PREVIEW_ENV_VITE_OIDC_AUTHORITY=http://localhost:8080/realms/local-preview
MOZAIKS_PREVIEW_ENV_AUTH_AUDIENCE=my-app-preview-api
MOZAIKS_PREVIEW_ENV_VITE_OIDC_CLIENT_ID=my-app-preview
```

When Studio resolves to the native Keycloak adapter and the preview's
`AUTH_ISSUER` and `VITE_OIDC_AUTHORITY` match that realm,
the interactive preview automatically validates Keycloak's signed `typ=Bearer`
claim. The preview API audience must differ from the preview browser client ID
and the Studio API audience. Register the dedicated preview client and its exact
callback URI in Keycloak, and configure its audience mapper so preview tokens
exclude the Studio API audience. The callback path follows the app's auth
contract. The browser can reuse the realm session to obtain a preview access
token through OIDC. An explicitly configured token-type claim or value takes
precedence over automatic configuration. Newly created previews pick up these
settings.

Configure additional claims and app-owned AI credentials for the chosen provider
and app. Test data survives a runtime restart within one session and is discarded
when that sandbox stops or expires.

For a provider whose JWT carries permissions in the space-delimited `scope`
claim, set `MOZAIKS_PREVIEW_ENV_AUTH_SCOPES_CLAIM=scope`; the generic JWT
adapter otherwise defaults to `scp`. Configure the role and app-identity claim
names to match the actual token too. Register only the target app's declared
permissions on its test client. A successful sign-in does not prove module
authorization: test an ordinary app user, a second user, and anonymous requests.

Keep live Factory acceptance and automated regression tests on separate MongoDB
instances, not merely different URI database suffixes: runtime system collections
use their canonical database name. Supply `MONGO_URI` explicitly and disable
implicit dotenv loading for tests. Do not point a broad test suite at a development
database containing builds or user records.

## What persists

One-shot validation always stops its sandbox and clears `preview_url`; its
result is not an interactive preview. `sandbox_terminated` records confirmed
cleanup. Unconfirmed cleanup fails validation rather than reporting success.
Interactive artifact previews are owned separately by Studio. Failed starts
stop immediately and expired sessions are swept every 15 seconds. Graceful
worker shutdown closes its status sockets and preserves active previews for
another worker to recover. Provider outages retain durable session identity
for cleanup retries; the provider-side deadline is the final
backstop after a process crash. Polling and normal file/command operations do
not renew the E2B deadline. Supervisor launch allows only the exact
provider-published hostname via Vite's
`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS`, not arbitrary hosts or all provider
subdomains. Explicit `E2B_TIMEOUT` caps one-shot validation even when a tool
requests a longer timeout.

`MOZAIKS_PREVIEW_PROVIDER` selects the provider for new sessions. Existing
sessions, including sealed candidates, use their persisted provider for status,
operations, and cleanup after a worker restart or provider switch. Missing
credentials leave the old session recorded for cleanup retry; they do not route
it to the newly selected provider or release its capacity.

`MongoPreviewStore` owns immutable host/user/artifact/build/target bindings in
the framework system database. `PreviewCoordination` holds bounded admission
reservations; `PreviewSessions` holds provider IDs, status, operation leases,
and synced manifest/path metadata. File contents and environment credentials
are not copied into these records. Admission uses an atomic compare-and-swap
on one bounded coordinator document, so standalone MongoDB is supported.
MongoDB failure rejects new allocation; there is no process-local fallback.

`SANDBOX_MAX_SESSIONS` and `SANDBOX_MAX_OWNER_SESSIONS` apply across workers
sharing that database. A bounded FIFO queue waits up to
`SANDBOX_QUEUE_TIMEOUT_SECONDS`; it skips owners already at their limit so
they cannot block other owners. `SANDBOX_MAX_PARALLEL_CREATES` bounds provider
allocation calls. Runtime installation/start calls remain bounded by total
active sessions, not that allocation limit. Exhaustion returns HTTP `429`
with `Retry-After: 15`; an operation already in progress returns `409` with
`Retry-After: 2`. The create request waits for its queue turn; no detached
workflow or agent run is created. Queued requests abandoned by a crashed
worker expire, and retrying the same artifact reuses the shared reservation.

All workers must agree on limits and provider settings. Limits are positive;
replace former zero/unlimited values before upgrading. Capacity can be
reconfigured after reservations drain. An unconfirmed remote allocation
retains its reservation through the provider lifetime plus the bounded
allocation allowance. Failed cleanup never silently frees capacity. These
limits cover interactive artifact previews; one-shot validation and hosted
billing budgets retain their separate owners.

For the first upgrade from process-local preview tracking, stop existing
previews and upgrade all Studio workers before relying on shared admission.
Old in-memory session records cannot be imported, and older workers do not
participate in the shared limits. Subsequent worker restarts preserve sessions
created with the durable store.

If deleting session metadata fails after admission removal, a closed metadata
row can remain without an admission entry. It cannot revive a preview or
consume capacity, but automated reconciliation of these orphan rows is not
implemented. Monitor this collection before substantially increasing limits;
repeated deletion failures can accumulate metadata.

Sync, start, health checks, and stop acquire a renewed per-preview lease.
State writes require the current token and an unexpired lease. An interrupted
operation requires teardown before another mutation; a successor cannot
resume a partially written bundle. Status health checks are coalesced across
workers for ten seconds. WebSocket status observes durable state without
issuing a provider health call per socket. Rolling workers may reconnect to
an E2B session by its persisted provider ID. Local Docker workers must share
the same daemon; a localhost preview URL is only useful on that machine.

This enables shared preview coordination, not an end-to-end capacity claim
for the whole product. Exercise the actual deployment's authentication,
artifact storage, provider limits, and expected traffic before broad rollout.

- The validation result (status, strategy, errors, trimmed build output,
  `sandbox_session_id`, `sandbox_provider`, `preview_url`) lands in workflow
  context and in the build record's `commit_metadata.metadata`.
- `BuildRecord` carries first-class queryable fields:
  `app_validation_status`, `app_validation_strategy`, `sandbox_session_id`,
  `sandbox_provider`.
- Provider sandboxes are created with identity metadata
  (`purpose`, `app_id`/`chat_id` or `artifact_id`) and a provider-side kill
  deadline, so orphans are attributable and self-terminating.

## Environment variables

| Variable | Default | Used by |
|----------|---------|---------|
| `MOZAIKS_APP_VALIDATION_STRATEGY` | auto | strategy resolution (`e2b`/`docker`/`skip`); `e2b` must be explicit |
| `MOZAIKS_APP_RUNTIME_IMAGE_ID` | unset | immutable locally inspected Docker image ID for generated runtime acceptance and build validation |
| `E2B_API_KEY` | unset | makes the e2b strategy available; never selects it automatically |
| `E2B_TEMPLATE` | provider default | e2b adapter template |
| `E2B_TIMEOUT` | `300` (seconds) | e2b adapter session/default validation timeout |
| `SANDBOX_PREVIEW_PORT` | `3000` | additional provider port; canonical app previews use frontend `3000` and backend `8000` |
| `DOCKER_SANDBOX_IMAGE` | `mozaiks-sandbox:local` | locally built Docker adapter image |
| `DOCKER_SANDBOX_TIMEOUT` | `300` | docker container lifetime (seconds) |
| `SANDBOX_TTL_MINUTES` | `30` | artifact preview-session TTL (also the e2b kill deadline) |
| `SANDBOX_MAX_SESSIONS` | `20` | shared active artifact preview limit, including uncertain allocations |
| `SANDBOX_MAX_OWNER_SESSIONS` | `2` | shared active previews per host app/user |
| `SANDBOX_MAX_PENDING` | `20` | shared pending admission queue bound |
| `SANDBOX_MAX_PARALLEL_CREATES` | `4` | simultaneous provider allocation calls |
| `SANDBOX_QUEUE_TIMEOUT_SECONDS` | `15` | maximum wait for an admission turn |
| `SANDBOX_OPERATION_LEASE_SECONDS` | `60` | renewed mutation lease; expired operations require teardown |
| `SANDBOX_TEMPLATE` | provider default | artifact preview-session e2b template |
| `MOZAIKS_PREVIEW_PROVIDER` | auto | `docker` (default) or explicit `e2b`; a key alone never selects E2B |
| `SANDBOX_WORKDIR` | `/home/user/app` | e2b workspace root; Docker uses `/workspace` |
| `MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_ID` | unset | Studio-only client ID for managed Keycloak registration in Docker previews |
| `MOZAIKS_KEYCLOAK_PREVIEW_REGISTRAR_CLIENT_SECRET` | unset | Studio-only registrar secret, configured with the client ID |
| `MOZAIKS_PREVIEW_ENV_<NAME>` | unset | explicit interactive preview environment, with signed token-type defaults for the shared Studio Keycloak realm as described above |
| `APP_VALIDATION_BUILD_OUTPUT_MAX_CHARS` | `20000` | persisted build-output trim |

## Hosted provider boundary

Paid hosted sandboxes are not a pre-launch prerequisite and are not provisioned
by this setup. An operator choosing e2b must supply a compatible template with
the canonical runtime, frontend, private database, and dependency constraints;
setting an API key alone is insufficient. Hosted isolation, authenticated
ingress, per-user concurrency quotas, and billing admission need verification
before allowing external users. A local Docker preview is not a hardened
multi-tenant execution service.

## Opt-in live smoke

```bash
MOZAIKS_RUN_GENERATED_APP_E2B_SMOKE=1 python -m pytest tests/test_generated_app_e2b_smoke.py -q -s --no-cov
```

This runs a Factory-materialized fixture through the real E2B supervisor, frontend proxy, backend, and module
action, then confirms the provider no longer knows the sandbox. It requires
`E2B_API_KEY` and `E2B_TEMPLATE`, spends provider credits, and is never enabled
by ordinary CI. This is runtime coverage, not a live-LLM Factory journey.
Optional `MOZAIKS_E2B_SMOKE_PLAYWRIGHT_MODULE` (an installed Playwright module
path) and `MOZAIKS_E2B_SMOKE_SCREENSHOT_DIR` enable desktop/mobile UI checks.

## Non-goals

- Sandboxes are not a hosting runtime. Deployment goes through the
  provider-neutral deployment artifacts and the hosting pipeline (see
  [generated-app-deployment-contract.md](../deployment/generated-app-deployment-contract.md),
  E2B Role).
- Agent-level code/shell execution is AG2's job (`SandboxShellTool`,
  `sandbox_shell: true` in agents.yaml), not `SandboxPort`'s.
