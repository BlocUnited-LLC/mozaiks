# Usage and Token Display

This document covers how AI token usage and wallet balance are surfaced to the
two audiences that care about them — **end users** of a generated app and
**operators** (admins) of that app — and separately how **creators** using the
mozaiks-app platform track their own consumption.

These are three distinct concerns. Do not conflate them.

## Measuring an isolated Studio journey

The live journey driver checks each socket usage event against its admin ledger
receipt. It verifies the registered target, user, chat, model when supplied,
and token counts. Replayed IDs count once. The exit report includes the scoped
receipts and their estimated subtotal. A quiet socket can yield an empty list
even after a provider call.

For each new app, start a disposable Studio target with its own Mongo instance.
Preserve the accepted artifact and its lineage when starting a revision. Keep
the same gateway process and journal throughout the build and its edits so
they share one allowance. Reconcile the complete journal against all receipts
for that isolated run. Repeat `--chat-id` for each participating chat. The
reconciliation report includes receipt subtotals by workflow.

Use the context manager in `scripts/isolated_journey_supervisor.py` to own
the Studio host, gateway and driver. Mark hosts and gateways with `service=True`.
Windows uses a private Job. On Linux each role requires a dedicated subreaper,
pidfds and a matching procfs view. Each guardian monitors the controller and
the deadline independently. Use only for trusted, same-user processes.
A missing guardian receipt means cleanup is unverified. If the guardian
itself is killed, its descendants may survive. Keep live runs gated until
the host's independent cleanup is qualified. Docker containers have a separate
lifetime. Record exact task-owned IDs, stop them and verify removal independently.

### Docker-backed test runs

On a dedicated native Linux worker, enter the guarded supervisor **before**
starting the host, pulling images or allocating services. Keep the process-only
supervisor for tests with no Docker work.

```python
from scripts.isolated_journey_supervisor import IsolatedJourneySupervisor

with IsolatedJourneySupervisor.docker_journey(
    timeout_seconds=900, workspace=workspace,
) as (owner, resources):
    resources.build(disposable_context)
    resources.start([])
    # Launch the host and driver with owner.start and verify the app.
```

The guard owns one disposable image and container created through that handle.
Studio previews, MongoDB, persistent volumes, shared base images and BuildKit
layers keep their existing owners. Hosted Docker build jobs run the same
admission check before the first service or image pull on their ephemeral VM.
Both repository and generated-app smoke tests independently hold the lock
through teardown.

`owner.start` automatically sets `MOZAIKS_RUN_STUDIO_DOCKER_TEST=1` in
each acceptance child's environment, including when given an explicit
environment. The checkout's PowerShell launchers also recognize the Docker
smoke and proof opt-ins listed in `Assert-DockerTestPreflight`. Neither
`CI` nor `ENV=test` alone changes interactive startup.

External test runners must enter `docker_journey` before their first Docker
allocation and launch test processes through `owner.start`. A wrapper that
rebuilds a descendant's environment must carry the marker forward. Direct
calls outside the supervisor do not inherit its protection. Never set the
marker in a profile, in a shared `.env` file or on the machine.

These PowerShell launchers cannot establish the guarded Docker lease or
verify Docker Desktop's backing volume. Marked launches stop before a
validator build, Compose, port cleanup or service startup, including when
skip switches are supplied. Use the guarded native Linux test runner.
Before supporting Windows, arrange an attended, read-only check to bind
the active local daemon and selected builder to the exact attached VHDX,
its file and host volume identities, and physical headroom for peak growth
plus reserve. A configured path or Docker's logical usage cannot enable a
run. No Windows deletion or storage override is provided.

The default physical reserve is 8 GiB plus estimated growth of 24 GiB for a
journey, 10 GiB for hosted setup, 8 GiB for the repo host or 6 GiB for a
generated image. Size these estimates for the workload with positive whole
GiB values in `MOZAIKS_TEST_RESERVE_GIB` and `MOZAIKS_TEST_PEAK_GIB`. The
guard checks free bytes on the daemon and containerd data roots, workspace,
temporary and receipt filesystems. Docker logical usage is reported separately.
Desktop VMs, WSL, remote builders and unidentified storage are refused.

The host lock and SQLite receipts live in
`/var/tmp/mozaiks-docker-acceptance/`. Preserve this private directory between
runs. Inspect `runs.db` by run ID for the source revision, runtime or wheel digest,
bundle hash, outcome and resource IDs. A successful smoke may retain one
owned image up to 2 GiB. On restart, cleanup requires exclusive ownership,
an absent previous controller, confirmed process shutdown and matching
allocation evidence. If a receipt is incomplete, a PID is live or reused,
or ownership is ambiguous, stop and review that exact run. Do not clear
the ledger to resume. The guard never prunes global caches or compacts disks.

### Isolated journey allowance

For Studio's Luna selection, authorize one allowance offline for the complete
build and its edits. Use the model `gpt-6-luna` and the shipped
`scripts/journey_luna_pricing.json`. Supply the same values to both commands.

```bash
GRANT_ID=$(python scripts/journey_provider_meter.py authorize-responses --model gpt-6-luna \
  --pricing-file scripts/journey_luna_pricing.json --journal "$JOURNAL" \
  --max-attempts "$ATTEMPTS" --max-output-tokens "$OUTPUT_TOKENS" --max-usd "$APPROVED_USD")
python scripts/journey_provider_meter.py serve --port "$PORT" --model gpt-6-luna \
  --pricing-file scripts/journey_luna_pricing.json --journal "$JOURNAL" \
  --max-attempts "$ATTEMPTS" --max-output-tokens "$OUTPUT_TOKENS" --max-usd "$APPROVED_USD"
```

Keep the journal, its `.allowance.json` and its `.claimed` file together in a
persistent operator-owned directory. The grant binds the absolute journal
path, exact pricing bytes, model, endpoint, output limit, attempt count and
dollar cap. The first gateway claims it exclusively. After a crash, stop the
workers and reconcile the original journal before considering a new, separately
authorized run. An interrupted send retains its whole reservation. A restarted
gateway refuses the consumed grant even if the journal has been archived.
This recovery guarantee assumes intact persistent storage. Restoring an older
volume snapshot invalidates the evidence for that allowance.

Give the gateway its own `JOURNEY_UPSTREAM_OPENAI_API_KEY` and a distinct
`JOURNEY_GATEWAY_TOKEN`. Start Studio and all workers with only the local
token as `JOURNEY_GATEWAY_TOKEN`, `OPENAI_API_KEY` and `LLM_PRIMARY_API_KEY`.
Pass the public `GRANT_ID` printed at authorization to each of these workers as
`MOZAIKS_JOURNEY_ALLOWANCE_ID`. Every Responses request must carry that original ID.
Set `MOZAIKS_JOURNEY_GATEWAY_BASE_URL=http://127.0.0.1:<port>/v1`,
`LLM_PRIMARY_API_TYPE=openai`, `LLM_PRIMARY_MODEL=gpt-6-luna`,
`LLM_USE_RESPONSES_API=true`, `LLM_REASONING_EFFORT=medium` and
`LLM_MAX_TOKENS` equal to the grant's output limit (16 through 128,000). Use an allowlisted
environment with dotenv disabled, no proxy or extra provider credentials, a
private database, and `MOZAIKS_LLM_CONFIG_SKIP_MONGO=1`. Select OpenAI for
the build and refinement. AG2 and Ask check the local token and loopback
route. A conflicting stored URL, provider list, model or protocol stops the call.

The capped Studio route omits provider-hosted web search and fetch. ValueEngine
uses supplied interview or App Intelligence evidence and labels assumptions and
unverified figures. The ConceptBlueprint still goes through owner review. Local
function tools remain available on this route.

For a generated workflow in the same journey, set `MOZAIKS_PREVIEW_PROVIDER=docker`
and `SANDBOX_TEMPLATE` to the exact local `sha256` ID of a trusted preview
image. It must contain the app's dependencies, use the shipped non-root
`sandbox` user, and have no embedded credentials or declared volumes.
The generated app runs with Docker networking disabled, no Docker port
bindings and no mounts. Its per-preview bearer can call only
`POST /v1/responses`. Studio supplies the original grant ID and gateway
credential. All build, workflow, edit and retry requests share the journal.

Create and start the preview in Studio. On the operator machine, use the
sandbox ID from the create response or the signed-in `GET /api/sandbox`
response to open that preview URL in a fresh managed Chromium profile. The launcher uses the optional Python Playwright
package and its Chromium installation.

```sh
python scripts/journey_preview_browser.py "$SANDBOX_ID"
```

The browser routes HTTP and WebSockets through that preview's loopback
SOCKS endpoint. It admits the generated frontend and its configured local
identity-provider origin. Other destinations are denied before connecting.
The app's browser origin is held by a separate, credential-free sleeping
Docker container on host IPv4 loopback. The holder serves no HTTP content.
Closing the model channel or losing the Studio process closes browser traffic
while the Docker-held callback port remains reserved. A dynamically registered
callback keeps its inert holder through app expiry and Studio or issuer outages
until Studio confirms revocation. The app retains its own hard runtime deadline.
The containment test covers this managed Chromium profile and the networkless
generated app. Qualify any other worker or browser separately before paid use.

Configure the local OIDC issuer and its public verification-key endpoint
through the normal preview auth settings or local Keycloak registration.
The isolated backend reads current public RSA signing keys and validates
the original issuer, audience, signature and claims. A local Keycloak realm
uses `/realms/<realm>/protocol/openid-connect/certs`. A root issuer uses
`/.well-known/jwks.json`.

Stop the preview in Studio. It revokes a managed callback before releasing
the reserved port and verifies both containers are gone. If an original
gateway process is lost, reconcile its claimed journal. Keep its public
allowance ID fixed for the whole Studio process and all its workers.

The Luna gateway admits standard-tier, stateless text on `/v1/responses`,
including strict JSON schemas, local function calls and their results. Each
physical send first reserves the full 1,050,000-token context at 550
nanodollars per input token, plus the configured output allowance at 825
nanodollars per token. One nanodollar is one billionth of a US dollar. Hidden
reasoning counts toward the same output limit. These upper bounds cover long
context, eligible regional processing and the highest cache-write multiplier
for every input. A 16-token output allowance therefore needs at least
$0.577513200 available **before each send**. An eight-input, four-output
receipt retains $0.000007700 of that hold. Reconciliation reports a
conservative usage estimate. Actual provider charges can be lower.
Review the dated profile when pricing changes. [Model prices](https://developers.openai.com/api/docs/models/gpt-6-luna)
and [cache-write billing](https://developers.openai.com/api/docs/guides/prompt-caching).

For a streamed response, the gateway buffers the stream and checks its
`response.completed` against the original response ID. A nonstreamed result
must also be complete and confirm the model and default tier. Missing usage,
inconsistent counts, failed or incomplete responses, and uncertain transport
outcomes keep the full reservation and stop further sends. Paid hosted tools,
media, background jobs and remote response history are outside this profile.
Provider monthly limits can take time to take effect, so the local gateway
enforces admission before upstream transmission.
[Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)
and [spend limits](https://developers.openai.com/api/docs/guides/spend-limits).

An independently reviewed Chat Completions profile registers only
`/v1/chat/completions`. Supply its own pricing entry with verified
`max_input_tokens` and integer `standard_text_ceiling` rates, provide its
loopback URL as both `LLM_PRIMARY_BASE_URL` and `OPENAI_BASE_URL`, and use
one gateway process and journal for its complete run. Chat streams require
a final usage-only chunk before the end marker. Gemini needs its own
endpoint and pricing proof.

The journey meter gives each admitted provider call 240 seconds, including
journal writes and the complete response. It overrides the HTTP client's
read timeout for that send and limits connection setup to ten seconds.
Launchers with a verified lease pass `lease_expiry_utc` to `ProviderGateway`
after subtracting cleanup time. The meter checks that a full call still fits
after queueing and before reserving funds. Client and task deadlines must also
allow time for the request.

Before dispatch, the meter records a random `client_request_id` and sends it
as `X-Client-Request-Id`. This identifies the attempt for investigation.
It provides no guarantee of idempotency. A timeout or ambiguous response
stops the gateway and retains the full reservation. If the worker has
disconnected when a verified receipt arrives, the gateway records that
usage and blocks further sends, including queued retries. Use the journal's
`failure_kind` and `elapsed_ms` to diagnose it. An aggregate usage total
alone cannot confirm the outcome of a specific missing request. Do not
replay the request or release its hold based on that total.

After stopping the workers, read the scoped records from the private usage
ledger, including auxiliary calls and any last receipts that arrived after the
socket closed. Run `python scripts/journey_provider_meter.py reconcile --help`
for the evidence inputs. The ledger and provider use different event identities.
Reconciliation checks scope, unique receipt IDs and the multiset of exact model
and token counts. Missing usage, unmatched receipts and ambiguous matches must
remain visible in the result. Report cached input as part of input tokens, and
label the catalog-derived dollar amount as an estimate. Scope any chatless
auxiliary work to its dedicated app, user and measurement interval. For a build
with an inline edit, pass the build's chat IDs together with
`--allow-isolated-chatless-auxiliary`. Omit `--chat-id` only when every receipt
in the complete gateway journal belongs to chatless auxiliary work.

---

## Background: What the OSS Runtime Tracks

### Auxiliary Response Coverage

`AG2StructuredAgentRunner` uses the same `MozaiksUsageMiddleware`,
`TokenManager`, `chat.usage_delta`, `RuntimeUsageLedger`, and configured
token-wallet ingest as workflow agents. Covered callers are ChangeClassifier,
ContractSurfacePlanner, ScopeProposer, CodingWorker, and
SurfaceRegenerationWorker. This is returned-response accounting, not all-call
or all-attempt accounting.

The host supplies an `AuxiliaryUsageContext` with nonempty app/user ownership
and optional principal tenant/workspace scope. It is excluded from request
serialization and is never derived from caller payloads, prompt content,
requested workflow names, or historical build IDs. An actual chat/workflow or
server `RunBuildBinding` may be supplied when one exists. Classification and
planning before allocation deliberately have null chat/build fields; surface
and coding execution receive the new refinement binding, not the baseline.

Receipts explicitly distinguish `execution_kind: workflow` from
`execution_kind: auxiliary`. Workflow receipts still require chat/workflow
identity. Auxiliary receipts require app/user/agent identity and a collector
event ID, but do not invent runs. They contribute to app/user totals and raw
events; absent workflow/chat fields do not create synthetic grouped rows.
Wallet debits reuse that same event ID and trusted owner.

The live coding-worker smoke requires an explicit operator `--user-id`
for auxiliary calls. It does not synthesize an owner from the app or build ID.

Usage and retry middleware are registered on the AG2 agent so native
`AgentReply.content(retries=...)` correction turns retain both. Usage sits
inside RetryMiddleware, so admission is checked before every AG2 attempt,
a retry included. An SDK's own retries (OpenAI, Anthropic and Gemini `max_retries`)
happen inside one checked attempt and are not checked again; set
`max_retries: 0` to have AG2 retry, and check, every provider request. SDK and
provider retry controls are preserved through the existing config adapter.

Limits: only returned responses with nonzero measured token usage emit deltas.
Invalid-schema responses with usage are recorded even when validation later
exhausts. Provider errors without returned usage, SDK-hidden retries, missing
usage, and zero usage do not produce these receipts. Zero displayed estimates
with unknown cost are not evidence of no cost. Emission and downstream ingest
remain best-effort, not an atomic receipt/debit transaction. Existing query
limits still apply. A failed/unknown-attempt completeness contract is separate
follow-up work; this patch makes no completeness claim.

Compatibility provenance and upgrade checks:
[AG2-WP-014](../workflows/ag2-update-watchpoints.md#auxiliary-usage-provenance).

### Isolated Repository ACP Receipts

The repository ACP Docker transport can return a bounded token measurement
without returning model text or provider events. A trusted host worker may use
`parse_isolated_acp_usage` and `record_isolated_acp_usage` after the turn, with
the original `CodingWorkerRequest` carrying a host-owned
`AuxiliaryUsageContext`, a stable durable attempt ID, and an optional model
identifier from trusted configuration. The helper checks the usage context
against the request owner and build target. The container supplies token
counts only; it never supplies app, user, tenant, workspace, build, model, or
event identity. Replaying the same attempt writes the same `event_id` through the
existing `RuntimeUsageLedger` and does not add a duplicate row.

These are **advisory container-reported measurements**. They bypass
`chat.usage_delta` and configured token-wallet ingest, so the container cannot
debit a wallet or become billing authority. Missing, zero, malformed, and
over-limit measurements produce no receipt. A provider error without a
returned ACP response remains unmeasured. Ledger write failures return false
so the trusted worker can retry the same attempt without blocking the patch.
The helper does not run a pre-call
token guard or reserve funds; the trusted live worker must own admission and
settlement before enabling paid model calls. The offline executor has no live
provider or hosted caller yet.

The OSS runtime maintains two independent stores:

| Store | What it records | Key |
|-------|----------------|-----|
| **Usage ledger** | LLM calls, prompt tokens, completion tokens consumed | `app_id` + `user_id` |
| **Token wallet ledger** | Credits granted/purchased minus debits (the balance) | `app_id` + `wallet_id` + `user_id` (or `tenant_id`) |

Both are keyed by `app_id` so they are fully multi-tenant. Both are
provider-neutral — the ledgers do not know whether tokens were purchased via
MozaiksPay, minted by a free plan allowance, or granted by any other means.

**Existing platform endpoints:**

| Endpoint | Returns | Auth |
|----------|---------|------|
| `GET /api/me/usage` | Personal usage + wallet summaries + subscription limits | user |
| `GET /api/me/tokens` | Personal wallet balances + plan allowances | user |
| `GET /api/me/tokens/ledger` | Personal wallet entry history | user |

### Chat status and live usage

The shared chat UI places a compact status strip between the message feed and
composer. It shows connection and run activity, including when a workflow is
waiting for the user. After a measured model call, it shows the tokens reported
for the current run. A new user message clears that number until another usage
receipt arrives. Replayed receipt IDs are counted once; switching chats or
modes does not carry the previous chat's number into the new view. The strip
does not infer tokens from streamed text or display zero when usage is unknown.

`MozaiksUsageMiddleware` emits `chat.usage_delta` for workflow model calls,
and Ask mode emits the same event for its general chat. The transport sends a
minimal usage payload to the owning WebSocket. Ask sessions use a separate
carrier chat ID, so routing matches the active general chat and owner before
forwarding. Agent and model names stay out of the UI usage payload. The
profile Tokens tab remains the place for a configured wallet's balance and
plan allowance; the chat strip reports consumption, not credits remaining.

AG2 status observations are inputs to the model before a call. They are
separate from this user-visible strip and do not replace the usage event or
wallet contracts.

---

## The Three Audiences

### 1. End User of a Generated App (`/me` profile)

An end user wants to know: **how many tokens do I have left?**

This should appear automatically on the user profile page (`/me`) for any
generated app whose `app/config/subscriptions.yaml` declares `token_wallets`.
No module declaration is required — the platform injects it.

**Implementation target:**

`platform.py` `GET /api/me/profile-tabs` injects a built-in **Tokens** tab
when `app.state.subscriptions_config.token_wallets` is non-empty. The tab
returns data sourced from the same ledger as `/api/me/tokens` — balance +
plan allowance per wallet. `ProfilePage.jsx` already renders whatever tabs
come back; no `chat-ui` change is needed.

```
/me
└── [Tokens tab — injected by platform when app has token_wallets]
    ├── AI Tokens  ████████░░░░  8,450 remaining
    └── 1,550 of 10,000 used this period
```

The tab does not appear in apps without `token_wallets` in
`subscriptions.yaml`. Non-monetised apps are unaffected.

**This is OSS-only work. No MozaiksPay dependency.**

---

### 2. Operator / Admin of a Generated App (Admin Portal)

An operator wants to know two things — keep them in separate admin panels:

#### 2a. Their own personal usage
Same data as the end-user view above but surfaced inside the admin portal.
Sourced from `/api/me/tokens` + `/api/me/usage`. No new endpoint needed.

#### 2b. App-wide aggregate usage across all end users
The operator wants to see: total tokens consumed, active users, wallet
depletion rates — across the whole app, not scoped to their own account.

**Implementation target:** a new `GET /api/admin/usage` endpoint in
`platform.py` that queries the usage ledger by `app_id` only (no `user_id`
filter). Returns:

```json
{
  "period": "all_time",
  "total_tokens": 1240000,
  "total_llm_calls": 4300,
  "active_users": 87,
  "wallet_totals": [
    {
      "wallet_id": "ai_tokens",
      "label": "AI Tokens",
      "total_balance_remaining": 823500,
      "total_credited": 10000000,
      "total_debited": 9176500
    }
  ]
}
```

This endpoint requires admin role. It is an OSS runtime endpoint — it has no
knowledge of payment providers.

**Canonical admin panel declaration** (in `billing_portal/contracts/admin.yaml`
when the mozaikspay pack is included):

```yaml
schema_version: mozaiks.admin.v1
panels:
  - id: my-usage
    title: My Usage
    section: usage
    order: 10
    kind: metrics
    action: get_token_status
    fields:
      - id: token_wallets
        label: Token Wallets
        type: object
  - id: app-usage
    title: App Usage
    section: usage
    order: 20
    kind: metrics
    api_endpoint: /api/admin/usage
```

**This is OSS work. `/api/admin/usage` is a new endpoint to build.**

---

### 3. Creator Using mozaiks-app (Studio / BlocUnited Platform)

A creator building apps on the mozaiks-app platform is consuming **BlocUnited's
own token wallet** — not the wallet of any generated app they are building.
This is a separate billing relationship entirely.

**This is mozaiks-app work, not OSS work.** The existing `WalletPage`
(`/wallet`) on mozaiks-app already shows the creator's financial balance and
token top-up history. The token balance panel (`TokenBalancePanel`) added in
PR #47 will show their AI token balance on that same page.

For finer-grained Studio usage visibility (e.g. "how many tokens did I spend
on this build run?"), that is a mozaiks-app Studio feature, not an OSS
platform feature.

---

## Boundary Rules

These rules prevent the three concerns from bleeding into each other:

- **Do not** add creator-facing billing UI to OSS `chat-ui` or `platform.py`.
  Creator billing is mozaiks-app only.
- **Do not** add MozaiksPay-specific logic to the OSS `/api/me/profile-tabs`
  injection or `/api/admin/usage` endpoint. Those endpoints are
  provider-neutral.
- **Do not** expose raw wallet entry IDs, payment provider customer IDs, or
  checkout session IDs in any of these surfaces. Display only balance, label,
  unit, and computed usage percentages.
- **Do not** merge the app-wide operator view with the personal user view.
  They are different queries and different audiences.
- The `billing_portal` module facade (from the mozaikspay build context) may
  contribute admin panels via `contracts/admin.yaml` — but it must call the
  OSS `/api/admin/usage` endpoint for aggregate data, not duplicate the
  ledger query in module code.

---

## Build Order

| Step | What | Repo | Effort |
|------|------|------|--------|
| 1 | `GET /api/admin/usage` endpoint in `platform.py` | mozaiks OSS | small |
| 2 | Platform injects Tokens tab into `/api/me/profile-tabs` when app has token_wallets | mozaiks OSS | small |
| 3 | `billing_portal/contracts/admin.yaml` with my-usage + app-usage panels | mozaiks OSS (mozaikspay pack) | small |
| 4 | Creator Studio usage visibility (build run token cost) | mozaiks-app | separate initiative |

Steps 1–3 are independent and can be done in any order. Step 4 is a
mozaiks-app initiative that does not block or depend on steps 1–3.

---

## What This Does Not Cover

- Payment processing, checkout, or subscription management — see
  `docs/architecture/app/` billing docs and the mozaikspay build context
  `contract.yaml`
- App product analytics (page views, conversion, retention) — see
  `docs/architecture/app/app-metrics.md`
- Multi-tenant org-level aggregation — out of scope until org/workspace
  scoping is first-class in the token wallet ledger
- Per-user breakdown in the admin view — the `/api/admin/usage` endpoint
  returns app-wide aggregates only; per-user drill-down is a future extension
