# Local Setup

Use this page when [Getting Started](getting-started.md) is not enough and you
need to debug a local run or work from a repo checkout.

If you only want to create your first app, start with
[Getting Started](getting-started.md) instead.

## Choose The Right Setup Path

Use one setup path at a time:

| Path | Use When | Environment |
| --- | --- | --- |
| Public package install | You need to reproduce the older public release (0.2.0, October 2026) | Install with `python -m pip install 'mozaiks==0.2.0'`, then run `python -m mozaiks quickstart` and `python -m mozaiks studio`. Its builds call OpenAI only, with `OPENAI_API_KEY` |
| Repo contributor setup (source checkout) | You want current Studio and Factory with Gemini, or are changing Mozaiks itself | `.venv` lives inside the `mozaiks/` repo; run repo scripts like `scripts\run-studio.ps1` (Windows) |
| Standalone workspace setup | A generated app workspace is being developed as its own repo | `.venv` lives inside that app workspace. Install your `mozaiks` checkout there first (`python -m pip install -e <path-to-mozaiks>`): the workspace's `requirements.txt` pins `mozaiks[gemini]==0.2.0`, which otherwise installs the older public release. Then run `python -m mozaiks studio --dir . --open` there; on Windows, the workspace's `scripts\run-studio.ps1` does the same |

Do not create a shared `.venv` in the parent folder that contains multiple
repos. Put the environment in the repo or workspace that owns it. For the
public package path, install Mozaiks into its own virtual environment, as
shown under [Already satisfied with an editable install](#already-satisfied-with-an-editable-install).

Studio requires MongoDB at startup. Docker Desktop is not required when you use
MongoDB Atlas or a native local MongoDB server, but `scripts\run-studio.ps1` and
`scripts\run-backend.ps1` start MongoDB and Keycloak with Docker Compose by
default. If you already have MongoDB available, set `MONGO_URI` and start them
with `-SkipInfra`. App builds do need Docker: Studio tests each generated app in
a local image built from `infra/docker/Dockerfile.preview` and named by
`MOZAIKS_APP_RUNTIME_IMAGE_ID`. The repo's `scripts\run-studio.ps1` builds that
image and sets the ID; `quickstart`, `studio --open`, the bootstrap script and
a workspace's own `scripts\run-studio.ps1` do not (see
[Build the app test image](getting-started.md#build-the-app-test-image)).
Without it, app builds end unverified and cannot be accepted, activated or
downloaded.

!!! tip "Want MongoDB, Keycloak and the Studio backend in containers?"
    Use the Docker Compose stack in `infra/compose/`; the browser shell still
    runs from `web_shell/`. Apps built in that stack cannot be verified or
    downloaded: its Studio container has no access to Docker and runs the
    mounted source without a recorded commit. See the
    [Self-Hosting guide](guides/self-hosting.md) for a walkthrough.

## Prerequisites

- Python 3.11+
- Node.js 20.19+ or 22.12+, with npm (Vite 8 requires Node.js
  `^20.19.0 || >=22.12.0`)
- Git: a clone, not a ZIP download, because Studio reads the checkout's commit
  to test and export apps
- MongoDB Atlas or a local MongoDB server
- Docker, to test generated apps (the repo scripts also use it for MongoDB and
  Keycloak by default)
- a credential for the selected LLM provider. In the current source checkout,
  Studio defaults to Gemini when Gemini is available. The Google and OpenAI
  SDKs are installed with Mozaiks; Anthropic needs the `anthropic` extra.

Tree-sitter parser packages are installed with Mozaiks itself. They are the
baseline parser path for source-backed App Intelligence; deterministic
fallbacks only cover parser-package failures.

App Intelligence graph snapshots are stored as Mozaiks artifacts, so no
separate graph service is needed.

Check local tools:

=== "Windows"

    ```powershell
    python --version
    node --version
    ```

=== "macOS / Linux"

    ```bash
    python3 --version
    node --version
    ```

## Source Checkout Bootstrap

Use this path when you are changing Mozaiks itself. The bootstrap script creates
`.venv` inside the cloned `mozaiks/` repo:

=== "Windows"

    ```powershell
    git clone https://github.com/BlocUnited-LLC/mozaiks.git
    cd mozaiks
    npm --prefix web_shell ci
    .\scripts\bootstrap-builder.ps1 -Workspace .\mozaiks-workspace
    ```

It installs the local package in editable mode in `.venv`, then runs
`quickstart`, which creates the workspace, starts the Studio backend and
frontend, and opens Studio. Like `quickstart`, it does not start MongoDB or
build the image that generated apps are tested in, so start MongoDB first. The
block runs `npm --prefix web_shell ci` before the script: otherwise `quickstart`
runs `npm install` in the checkout, which can change the tracked lock file and
block app downloads. For a contributor setup that does both, use Manual
Editable Setup and `scripts\run-studio.ps1` below. The bootstrap script runs
only on Windows; on macOS and Linux, follow Manual Editable Setup. If
PowerShell refuses to run `npm` or the script, see the execution-policy note
under [Manual Editable Setup](#manual-editable-setup).

## Manual Editable Setup

From the cloned `mozaiks/` repo, create an isolated environment and install the checkout.
In Windows PowerShell, if activating it says running scripts is disabled on this
system, allow local scripts for your account once with
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` (answer Y), then activate
again:

=== "Windows"

    ```powershell
    python -m venv .venv
    .\.venv\Scripts\Activate.ps1
    python -m pip install --upgrade pip
    python -m pip install -e .
    ```

=== "macOS / Linux"

    ```bash
    python -m venv .venv
    source .venv/bin/activate
    python -m pip install --upgrade pip
    python -m pip install -e .
    ```

On macOS and Linux, use `python3 -m venv .venv` if your system has no `python`
command (on Ubuntu, install the `python3-venv` package first); inside the
activated environment, `python` works. To run the tests and lint, install the
development extras instead: `python -m pip install -e ".[dev]"`.

Set the minimum required environment:

=== "Windows"

    ```powershell
    $env:GEMINI_API_KEY="your-gemini-api-key"
    $env:MONGO_URI="mongodb://localhost:27017/mozaiks"
    $env:AUTH_ENABLED="false"
    $env:AUTH_ANON_ROLES="admin,user"
    ```

=== "macOS / Linux"

    ```bash
    export GEMINI_API_KEY="your-gemini-api-key"
    export MONGO_URI="mongodb://localhost:27017/mozaiks"
    export AUTH_ENABLED="false"
    export AUTH_ANON_ROLES="admin,user"
    ```

Studio defaults to Gemini 3.8 Flash when Gemini is available.
For a free-only setup, configure a [Google AI Studio Free Tier key](https://aistudio.google.com/api-keys)
and leave `OPENAI_API_KEY` and `LLM_PRIMARY_API_KEY` unset: Studio offers only
models whose provider key is configured. Supported calls use the
project's model quota. A full build can exceed it. Use a paid project only if you
accept its charges. See [model configuration and measured build usage](model-configuration.md#local-oss-setup).
If only OpenAI is configured, Studio offers OpenAI, which defaults to `gpt-6-luna`. Set
`MOZAIKS_STUDIO_OPENAI_MODEL` or `MOZAIKS_STUDIO_GEMINI_MODEL` to change the model
behind a Studio choice (see [Studio models](model-configuration.md#studio-models)).
Other workflows use the runtime's provider settings, which default to Google.
For OpenAI, set `LLM_PRIMARY_API_TYPE=openai`, `LLM_PRIMARY_MODEL` and
`OPENAI_API_KEY`. For Anthropic, first run `python -m pip install -e ".[anthropic]"`,
then set `LLM_PRIMARY_API_TYPE=anthropic`, `LLM_PRIMARY_MODEL` and
`ANTHROPIC_API_KEY`. The two `AUTH_` settings run
Studio without sign-in for requests from this machine and give the anonymous
user the admin role. With no auth setting at all, the backend refuses to start
and names the settings to choose from.

If the repo also has a `.env`, the backend script loads it too; values set in
the shell win. Keep the selected provider, model, and credential consistent.
A `.env` copied from `.env.example` selects Google with `gemini-3.8-flash`,
matching the setup above, and also sets `AUTH_ENABLED=false`,
`AUTH_ANON_ROLES=admin,user` and a local `MONGO_URI`. An explicit primary model
takes precedence over `DEFAULT_LLM_MODEL`.

Install the frontend dependencies once, from the repo root (the same commands
in every shell). `npm ci` installs the locked versions and leaves the tracked
lock files unchanged:

```bash
npm --prefix chat-ui ci
npm --prefix web_shell ci
```

Start the repo development Studio from Windows PowerShell:

```powershell
.\scripts\run-studio.ps1
```

The script opens the backend in a separate terminal, waits for
`http://localhost:8000/api/shell-config`, then starts the Vite frontend in the
current terminal. The first start also downloads the MongoDB and Keycloak
images in the backend terminal. If the script stops with a readiness timeout
while that terminal is still working, rerun it with
`-BackendReadyTimeoutSeconds 300`.

Before the backend starts, the script builds the image that generated apps are
tested in (`infra/docker/Dockerfile.preview`, tagged `mozaiks-sandbox:local`)
from this checkout and starts the backend with its ID in
`MOZAIKS_APP_RUNTIME_IMAGE_ID`. This needs Docker Desktop. The first build, or
the first after an update, takes several minutes; later starts take seconds. An
ID already set in your shell or `.env` is used instead, and `-SkipValidatorImage`
skips the build. Without an image, app builds end unverified and cannot be
accepted, activated or exported.

Downloads also need a clean checkout on a commit that is on the public `main`
branch, which Studio confirms on GitHub when you download. With uncommitted
changes to Mozaiks files, or commits not yet merged, apps can be built and
tested but not downloaded.

If MongoDB is already running another way (natively, on Atlas, or in the
`mozaiks-mongo` container from Getting Started), skip the Compose services:

```powershell
.\scripts\run-studio.ps1 -SkipInfra
```

The repo scripts run only on Windows. On macOS and Linux, start MongoDB, then
run the backend and frontend commands from the
[web shell README](https://github.com/BlocUnited-LLC/mozaiks/blob/main/web_shell/README.md#quick-start)
in two terminals. Build the app test image and set
`MOZAIKS_APP_RUNTIME_IMAGE_ID` first, as shown in
[Getting Started](getting-started.md#build-the-app-test-image). With
uncommitted changes to Mozaiks files, that build refuses; build from your
working files instead
(`docker build -t mozaiks-sandbox:local -f infra/docker/Dockerfile.preview .`),
and apps can then be tested but not downloaded.

Open:

```text
http://localhost:3000/apps
```

After Studio starts, run the local smoke from the repo root in a new terminal:

```powershell
.\scripts\smoke-studio-local.ps1
```

The browser part builds the web shell and tests it on port 4173 with mocked
data, so it does not check the Studio you started. It uses Playwright's
Chromium; install it once with `npm --prefix web_shell run playwright:install`.

For a fast HTTP-only check without opening the browser smoke:

```powershell
.\scripts\smoke-studio-local.ps1 -SkipBrowser
```

## Which Tool To Use Here

Use the CLI for local-machine tasks:

- create the local workspace when it does not exist yet
- start or reopen the backend/frontend processes
- inspect status or run diagnostics

Use Studio for product tasks:

- create apps
- continue builds
- review staged artifacts
- open app-specific pages and tools

The CLI gets the local install running. Studio is where you actually use
Mozaiks after that. See the [CLI Reference](cli-reference.md) for all commands.

## Useful Commands

These examples assume a workspace in your user folder. If you chose another
location, use that workspace's absolute path for `--dir` instead.

=== "Windows"

    ```powershell
    Set-Location $env:USERPROFILE
    python -m mozaiks quickstart --dir .\mozaiks-workspace
    python -m mozaiks studio --dir .\mozaiks-workspace --open
    python -m mozaiks studio --dir .\mozaiks-workspace --json
    python -m mozaiks onboard --dir .\mozaiks-workspace
    ```

=== "macOS / Linux"

    ```bash
    cd "$HOME"
    python -m mozaiks quickstart --dir ./mozaiks-workspace
    python -m mozaiks studio --dir ./mozaiks-workspace --open
    python -m mozaiks studio --dir ./mozaiks-workspace --json
    python -m mozaiks onboard --dir ./mozaiks-workspace
    ```

Use `quickstart` to create a workspace and open Studio, and `studio --open` to
reopen it. Running `quickstart` again re-runs onboarding: it rewrites
`app/app.json` and `app/config/refinement_policy.yaml` (dropping comments) and
resets the `ask`, `chat` and `workflows` settings in `app/config/ai.json`.
`studio --json` prints the app's configuration, not server status. Both
commands accept `--backend-port` and `--frontend-port`.

## Repo Dev Scripts

The repo scripts are for framework development from a source checkout. They are
not the public package install path.

Single-command start from Windows PowerShell. This opens the backend in a new
terminal, waits for the backend shell config endpoint, then runs the frontend in
the current terminal:

```powershell
.\scripts\run-studio.ps1
```

For a clean testing restart, use:

```powershell
.\scripts\run-studio.ps1 -ForceStop
```

That stops existing backend/frontend listeners before the new Studio run
starts. Without it, a busy frontend port stops the script, while a busy backend
port stops only the new backend window and the script carries on with whatever
backend already answers on that port. The backend clears
prior files under `logs/logs/` and `logs/agent_outputs/` on every start, with or
without `-ForceStop`. To keep them, start the backend with
`.\scripts\run-backend.ps1 -KeepLogsBetweenRuns -KeepRuntimeArtifactsBetweenRuns`.

If MongoDB is already running another way (natively, on Atlas, or in the
`mozaiks-mongo` container), use:

```powershell
.\scripts\run-studio.ps1 -SkipInfra
```

Or start each service manually in separate terminals. Each new terminal needs
the environment from Manual Editable Setup, or a repo `.env`
(`Copy-Item .env.example .env`, then add your key):

Terminal 1 — backend:

```powershell
.\.venv\Scripts\Activate.ps1
.\scripts\run-backend.ps1 -ForceStop
```

Terminal 2 — frontend:

```powershell
.\scripts\run-frontend.ps1 -ForceStop
```

These scripts use the repo-local `factory_app/app`, `factory_app/workflows`, and
`web_shell/` sources. The backend script can start local Docker Compose infra for
Mongo and Keycloak. Use them when you are changing Mozaiks itself or debugging
the Studio stack.

For the boundary between repo-local `infra/`, the first-party `factory_app/`
workspace, and generated app deployment artifacts, see
[OSS infra and generated app deployment](architecture/deployment/oss-infra-and-generated-app-deployment.md).

## Runtime-Only Path

If you only want the app runtime and not the Studio setup flow:

=== "Windows"

    ```powershell
    mozaiks init chat --name my-app --dir .\my-app
    mozaiks serve .\my-app --host platform
    ```

=== "macOS / Linux"

    ```bash
    mozaiks init chat --name my-app --dir ./my-app
    mozaiks serve ./my-app --host platform
    ```

Most new users should use the Studio path instead.

## Generated Output

Mozaiks saves a build that passes its checks here, as a draft, inside the
workspace you opened with `quickstart` or `studio --open` (inside the repo root
when you use the repo scripts):

```text
generated/apps/{app_id}/{build_id}/app
```

Accepting the draft in Studio makes it the app's current build. Activating it
(**Activate this version**) then copies the accepted files into a separate
folder for that version, `.local/workspaces/{app_id}/{version_id}`, inside the
folder Studio's backend was started from, and marks the app active. It never
changes the workspace's own `app/` folder, and the running Studio does not
switch to the copy.

## Troubleshooting

### Access is denied / WinError 5

Relative paths such as `.\mozaiks-workspace` start from the terminal's current
directory. If the prompt is `PS C:\Windows\System32>`, that command tries to
create a workspace inside Windows. Use your user folder instead:

```powershell
Set-Location $env:USERPROFILE
python -m mozaiks quickstart --dir .\mozaiks-workspace
```

Administrator access is not needed. Keep workspaces in a writable folder outside
`C:\Windows` and `C:\Program Files`.

### PowerShell treats the API key as a command

Keep the quotes around the value when setting an environment variable:

```powershell
$env:GEMINI_API_KEY="replace-with-your-gemini-api-key"
```

Replace only the placeholder text. An unquoted value can produce
`CommandNotFoundException` and leave the variable unset. A successful assignment
prints nothing. Set the variable in the same terminal used to launch Studio,
and remove credentials before sharing terminal output.

### Already satisfied with an editable install

`Requirement already satisfied: mozaiks ... (0.2.0)` confirms a matching package
version is installed; it does not prove Python is using the published PyPI
files. An editable checkout can have the same version. From your workspace
folder, outside the Mozaiks source checkout, check:

```bash
python -m pip show mozaiks
python -c "import mozaiks_cli; print(mozaiks_cli.__file__)"
```

`Editable project location` or an import path inside a repository/worktree means
you are using that source checkout. To try the public package while keeping the
contributor environment intact, create a separate environment inside your
workspace. The examples below use `.venv-pypi`; choose a new name if it already
contains an editable install.

=== "Windows"

    ```powershell
    Set-Location "$env:USERPROFILE\mozaiks-workspace"
    python -m venv .venv-pypi
    .\.venv-pypi\Scripts\python.exe -m pip install 'mozaiks==0.2.0'
    .\.venv-pypi\Scripts\python.exe -m mozaiks studio --dir . --open
    ```

=== "macOS / Linux"

    ```bash
    cd "$HOME/mozaiks-workspace"
    python -m venv .venv-pypi
    ./.venv-pypi/bin/python -m pip install 'mozaiks==0.2.0'
    ./.venv-pypi/bin/python -m mozaiks studio --dir . --open
    ```

Use your existing workspace's path and set `MONGO_URI` and `OPENAI_API_KEY` in
this terminal, or in the workspace's `.env`, before launching: 0.2.0 builds call
OpenAI only and ignore the Gemini settings that current scaffolds write. Its
default model is `gpt-5-nano`; set `DEFAULT_LLM_MODEL` to use another OpenAI
model. If the
workspace has not been scaffolded yet, use `quickstart --dir .` instead of
`studio --dir . --open`. Calling the environment's Python directly avoids needing
to activate it or change PowerShell's execution policy.

Installing the package does not rewrite an existing scaffold's app configuration.
If the workspace was created by a checkout older than 0.2.0, also check
[Older scaffold configuration](#older-scaffold-configuration).

### Backend failed to start

`Setup complete` confirms that the scaffold was written. A later backend error
means Studio has not started successfully; keep the workspace and inspect the
server error before retrying.

The public launcher records backend output under the workspace's
`logs/studio-backend.log` and includes its last lines in a startup failure:

=== "Windows"

    ```powershell
    Get-Content "$env:USERPROFILE\mozaiks-workspace\logs\studio-backend.log" -Tail 80
    ```

=== "macOS / Linux"

    ```bash
    tail -n 80 "$HOME/mozaiks-workspace/logs/studio-backend.log"
    ```

Use the path printed by the launcher if your workspace is elsewhere. Frontend
startup output is in `logs/studio-frontend.log` after the backend is healthy.
If the error only says "Check the backend terminal for details" and there is no
`studio-backend.log`, check for an older
[editable install](#already-satisfied-with-an-editable-install). That launcher
may have opened a separate terminal instead of saving its output.

To keep a backend error visible in the current terminal, run the Studio backend
in the foreground with the same Python environment and workspace:

=== "Windows"

    ```powershell
    python -m mozaiks serve "$env:USERPROFILE\mozaiks-workspace" --host studio --listen 127.0.0.1
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks serve "$HOME/mozaiks-workspace" --host studio --listen 127.0.0.1
    ```

This command starts only the backend. If you use `.venv-pypi`, replace `python`
with its Python path from the previous section. Use `Ctrl+C` to stop this
diagnostic process before reopening Studio with `studio --dir <workspace> --open`.
If port 8000 is already occupied, add `--port 8001` for the diagnostic run.

Use the actual exception to decide the fix: a MongoDB connection error needs a
running database and correct URI; an import error needs the correct Python
installation and dependencies; an address-in-use error needs an available port.
Review logs for credentials before sharing them. `studio --json` shows app
configuration, not a server health check or the backend exception.

### Older scaffold configuration

A workspace scaffolded by an older checkout can contain configuration that a
newer Mozaiks rejects, even after you install it into a clean environment. Keep
your workspace and back up each file before editing it; do not rerun `init`
over an existing app.

If the traceback contains `SecretContractError: Invalid names-only secret
contract: missing, model_type`, inspect `app/security/secrets.yaml`. The old
empty starter used `provider: env` and `secrets: []` without a version. For that
empty, environment-backed starter only, replace it with:

```yaml
version: 1
kind: app_secret_contract
provider:
  type: env
secrets: []
```

This file declares secret policy, not credential values. Keep API keys and
`MONGO_URI` in environment variables or the workspace's `.env`. If the contract
already declares secrets or a vault provider, preserve those declarations and
repair their schema instead of replacing them with the empty example.

The same older scaffold may also lack an `appId` in `app/app.json`. If it is
absent, Studio has been using the app ID `default`. If this workspace already
has apps, add `"appId": "default"` so their builds stay reachable; otherwise add
a stable lowercase slug for your workspace, such as `"appId": "my-app"`.
Preserve the other fields, and do not change an existing ID: it scopes the
app's data and artifacts.

An older `app/config/refinement_policy.yaml` can also enable `contract_surface`
without its separate `regeneration_llm_profile`. That prevents Studio from
building the app-list response even when the server's health checks pass.
If the policy already defines a valid `llm_profiles.codegen` with a model, add
`regeneration_llm_profile: codegen` inside the existing `contract_surface`
mapping. Preserve its other fields and model settings; do not replace the whole
policy. For a custom profile, reference the intended declared regeneration
profile instead. See [Refinement Engine](architecture/workflows/refinement-engine.md#llm-profile-indirection).

For a trusted, single-user local workspace with `AUTH_ENABLED=false`, Studio
management pages also need the local user's role. Current scaffolds write
`AUTH_ANON_ROLES=admin,user` to `.env.example`, which Studio copies to `.env`
only when `.env` is missing. Without it, Token Usage, Integrations and Support
show "You do not have access to this page", and app pages report "Admin access
required". In an older workspace, add `AUTH_ANON_ROLES=admin,user` to the
workspace's `.env`, leave `AUTH_ANON_ACCESS` unset or `local` (the default), and
keep the published CLI's default loopback binding (`127.0.0.1`). This grants
administrative access to requests from your computer, not a sign-in-protected
account; do not use it to expose Studio to a network. Keep authenticated
deployments' access settings unchanged.

Stop the Studio processes you launched, then relaunch using the same isolated
Python environment so configuration changes take effect. Prefer the published
`studio --dir <workspace> --open` command over old generated launch scripts,
which may have different bind and environment-file defaults.

### Studio does not open

For a public package install, check:

- backend health: `http://localhost:8000/api/health`
- backend shell config: `http://localhost:8000/api/shell-config`
- frontend shell: `http://localhost:3000/apps`
- Studio app-list API: `http://localhost:3000/api/studio/apps`

Adjust the ports if you selected different ones. If startup stops before the
frontend launches, follow [Backend failed to start](#backend-failed-to-start).
Health checks and a successful frontend HTML response do not prove that Studio's
API requests succeed. If the app-list API fails after upgrading an existing
workspace, check [Older scaffold configuration](#older-scaffold-configuration).
For a source checkout, also inspect dependencies under `web_shell/` and run
the repo smoke script: `.\scripts\smoke-studio-local.ps1 -SkipBrowser`.
The repo smoke script checks `http://localhost:8000/health`, which reports
platform startup status; `/api/health` checks runtime database connectivity.

### Studio shows 404 or access errors

With `AUTH_ENABLED=false`, Studio serves a browser on this computer as one
owner, `MOZAIKS_DEFAULT_USER_ID` (default `demo-user`), within the workspace's
`appId`. Workspaces that use the same MongoDB server list each other's apps for
that owner.

- `App record not found`, `Dashboard app not found` or `Build target not found`:
  the app belongs to another workspace or another user, for example one created
  under a different `MOZAIKS_DEFAULT_USER_ID` or while signed in. Open it from
  the workspace that created it, with the same settings. Stop a running Studio
  before you open another workspace: the launcher reuses servers already
  listening on its ports.
- A 403 saying the request came from another machine: open Studio on this
  computer at `http://localhost:3000` or `http://127.0.0.1:3000`.
- "You do not have access to this page" on Token Usage, Integrations or Support:
  the workspace's `.env` lacks `AUTH_ANON_ROLES=admin,user`; see
  [Older scaffold configuration](#older-scaffold-configuration).
- **AI model settings** says it needs a signed-in workspace administrator: those
  settings are unavailable while sign-in is off. Studio offers each model whose
  provider key is configured, so set only the keys you want to use and restart
  Studio.

### Mongo connection errors

Confirm local MongoDB is running or `MONGO_URI` points to a valid Atlas
connection string.

Setting `MONGO_URI` does not start MongoDB. If you used the container from
[Getting Started](getting-started.md#2-start-mongodb), start Docker Desktop,
then run `docker start mozaiks-mongo`. Skip Docker commands if you use a native
MongoDB server or an existing remote database.

### LLM key errors

Factory builds and refinements started in Studio use the chosen
[Studio model](model-configuration.md#studio-models) and only its provider key:
`GEMINI_API_KEY` or `GOOGLE_API_KEY` for Gemini, `OPENAI_API_KEY` for OpenAI, or
`LLM_PRIMARY_API_KEY` when `LLM_PRIMARY_API_TYPE` names that provider (for
OpenAI it is checked first). `LLM_PRIMARY_MODEL` does not change them.

The Ask assistant, other workflow chats and the startup key check use the
runtime provider. Check `LLM_PRIMARY_API_TYPE`, `LLM_PRIMARY_MODEL`, and the
selected provider's credential together. `openai` uses `OPENAI_API_KEY`,
`anthropic` uses `ANTHROPIC_API_KEY`, and `google` uses `GEMINI_API_KEY` or
`GOOGLE_API_KEY`. The Google and OpenAI SDKs are installed with Mozaiks; install
the `anthropic` extra before selecting `anthropic`. A provider list stored in
MongoDB (the first document in the `LLMConfig` collection of the `mozaiksai`
database) takes precedence for these workflows unless
`MOZAIKS_LLM_CONFIG_SKIP_MONGO=1` selects environment-only configuration.

`LLM_MAX_TOKENS` optionally limits generated output; leave it unset to keep the
provider default. It must be a whole number of at least 1. Mozaiks sends it as
`max_output_tokens` to Gemini and the OpenAI Responses API and as `max_tokens`
to other APIs; a limit already set on the provider entry in use takes
precedence. Anthropic's AG2 default is 4096, which may be too small for a full
generated design. Choose a limit supported by the selected model.

### Native schema compilation errors

`LLM_STRUCTURED_OUTPUT_MODE` defaults to `native`. If the selected provider
cannot compile a workflow's schema, explicitly set
`LLM_STRUCTURED_OUTPUT_MODE=prompted` and restart the host. This selects AG2's
prompted schema transport while retaining the same declared model and local
validation before automatic save/tools. Invalid output still fails; Mozaiks
does not switch modes automatically after a provider error.

Setting the mode globally affects every agent. When only some agents' schemas
fail, declare the provider on those agents instead, with
`prompted_schema_providers` in `agents.yaml`. The Factory already does this for
the four AppGenerator agents whose schemas Gemini cannot compile, so the default
Gemini model needs no global setting. In a live run, global prompted mode
stalled a DesignDocs turn that completes in under a minute natively.

For example, Anthropic documents a limit of 16 union-typed parameters across
strict schemas, counting both `anyOf` and type arrays. A schema with more
nullable fields can exceed that limit even when the intended answer uses
mostly empty lists. See [Anthropic's schema complexity limits](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
and the [AG2 transport mapping](architecture/workflows/declarative-ag2-mapping.md#structured_outputsyaml).
Prompted mode adds the schema to model input; a successful schema probe alone
does not prove a complete workflow or generated app.

### Port already in use

=== "Windows"

    ```powershell
    python -m mozaiks studio --dir .\mozaiks-workspace --open --backend-port 8001 --frontend-port 3001
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks studio --dir ./mozaiks-workspace --open --backend-port 8001 --frontend-port 3001
    ```

Or stop the existing process first: `studio --open` reuses a Studio that
already answers on those ports, even one serving another workspace. Getting
Started's [troubleshooting](getting-started.md#troubleshooting) shows how to
stop it.
