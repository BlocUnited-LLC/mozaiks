# CLI Reference

The `mozaiks` CLI handles local workspace management — creating workspaces,
starting services, and checking status. Once things are running, use Studio for
everything else.

Run every command as `python -m mozaiks <command>`. The shorter `mozaiks`
command works too when your Python scripts directory is on `PATH`. Every
command accepts `--help`, and `python -m mozaiks --version` prints the
installed version.

## Quickstart

Start in your user folder, or another writable directory:

=== "Windows"

    ```powershell
    Set-Location $env:USERPROFILE
    python -m mozaiks quickstart --dir .\my-workspace
    ```

=== "macOS / Linux"

    ```bash
    cd "$HOME"
    python -m mozaiks quickstart --dir ./my-workspace
    ```

Scaffolds the workspace, starts the backend and frontend, and opens Studio at
`http://127.0.0.1:3000/apps`.

A relative `--dir` is resolved from the current directory. On Windows, avoid
protected locations such as `C:\Windows\System32`; administrator access is not
required. Later examples assume you are in the same writable parent directory,
or that you replace `--dir` with your workspace's absolute path.

Run it with `--dir` from a Mozaiks source checkout. Without `--dir` there,
`quickstart` and `onboard` create no workspace: they rewrite the config of the
repository's own Studio bundle under `factory_app/app` instead.

## Quick Reference Table

| Command | What it does |
| --- | --- |
| `python -m mozaiks quickstart --dir <path>` | Create or reuse a workspace, start services, open Studio |
| `python -m mozaiks studio --dir <path>` | Print the workspace's app overview |
| `python -m mozaiks studio --dir <path> --open` | Start services for an existing workspace |
| `python -m mozaiks studio --dir <path> --json` | Print the app overview as JSON |
| `python -m mozaiks onboard --dir <path>` | Create a missing scaffold and set app name, provider, and model |
| `python -m mozaiks init <preset> --dir <path>` | Create a new app workspace scaffold |
| `python -m mozaiks serve <path>` | Start the platform host |
| `python -m mozaiks serve <path> --host studio` | Start the Studio host |
| `python -m mozaiks info` | Show the current preset and enabled features |
| `python -m mozaiks info --available` | List every preset and its features |
| `python -m mozaiks add <feature>` | Enable one feature in `app/app.json` |
| `python -m mozaiks add --preset <preset>` | Switch `app/app.json` to a preset |
| `python -m mozaiks gen {workflow,app} --prompt "..."` | Generate from a one-shot prompt |
| `python -m mozaiks export <bundle> --output <dir>` | Copy a generated app after checking its pinned Mozaiks commit is on the main branch on GitHub |
| `python -m mozaiks export <bundle> --output <dir> --vendor-runtime` | Ship the app with its Mozaiks runtime built into a wheel |
| `python -m mozaiks migrations status` | Report generated-app migration health |
| `python -m mozaiks context index --app-id <id>` | Index a local workspace for App Intelligence |
| `python -m mozaiks sync-agent-guidance --dir <path>` | Check or repair coding-agent guidance files |

## Studio and Workspace Commands

### `quickstart`

Create a workspace with minimal defaults (or reuse an existing one), then start
the Studio backend and frontend and open Studio. This is the recommended first
command.

```text
mozaiks quickstart [-h] [--dir DIRECTORY] [--preset {engine,chat,integrated,full}]
                   [--name NAME] [--provider {google,anthropic,openai,local,other}]
                   [--model MODEL] [--backend-port BACKEND_PORT]
                   [--frontend-port FRONTEND_PORT] [--no-browser]
```

| Flag | Effect |
| --- | --- |
| `--dir DIRECTORY` | Workspace root to create or configure (default: current directory) |
| `--preset` | Scaffold preset used when the workspace has no valid app bundle (default: `chat`) |
| `--name NAME` | App name stored in the scaffold (default: workspace folder name) |
| `--provider` | Default AI provider recorded in `app/config/ai.json` (display only; see below) |
| `--model MODEL` | Default model name recorded in `app/config/ai.json` (display only; see below) |
| `--backend-port BACKEND_PORT` | Backend port (default: `8000`) |
| `--frontend-port FRONTEND_PORT` | Frontend port (default: `3000`) |
| `--no-browser` | Start the services without opening a browser |

The provider and model are shown by [`studio`](#studio), but builds do not
read those workspace display values. App builds started in Studio use the
chosen [Studio model](model-configuration.md#studio-models) (Gemini 3.8 Flash by
default, or OpenAI) and that provider's key. `LLM_PRIMARY_API_TYPE` and
`LLM_PRIMARY_MODEL` (Google and `gemini-3.8-flash` by default) select the model
for the Ask assistant and other workflow chats. Generated workspaces include a
matching `.env.example`.
Set `GEMINI_API_KEY` to a Free Tier project key for supported calls. Check the
project's model quota before a full build. Use a paid project only if you accept
its charges. See [model configuration](model-configuration.md) for measured build
usage, provider overrides, refinement profiles, and Google's data terms.

=== "Windows"

    ```powershell
    python -m mozaiks quickstart --dir .\my-workspace
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks quickstart --dir ./my-workspace
    ```

`quickstart` runs [`onboard`](#onboard) without prompts and then launches
Studio. It starts by printing the workspace path, followed by a warning if
`MONGO_URI` or a provider API key is not set:

```text
Quickstart workspace: /path/to/my-workspace
Bootstrapping workspace and opening Studio. Use Studio to create your first app.
```

The key warning checks the runtime provider selected by `LLM_PRIMARY_API_TYPE`
(Google by default). The scaffold and config lines from `onboard` follow, then:

```text
Setup complete.
Opening Studio...
Backend running (pid 12345); log: /path/to/my-workspace/logs/studio-backend.log
Frontend running (pid 12346); log: /path/to/my-workspace/logs/studio-frontend.log

Studio launched.
  Backend: http://127.0.0.1:8000
  Studio: http://127.0.0.1:3000/apps
```

Both servers listen on `127.0.0.1` only and write their output to the two log
files under the workspace's `logs/` folder. The first launch installs the
frontend's npm dependencies when they are missing, so it can take a few
minutes. To bind another interface, use [`studio --open --listen`](#studio).

### `studio`

Read an existing workspace and print its app overview, or start Studio for it
with `--open`.

```text
mozaiks studio [-h] [--dir DIRECTORY] [--json] [--open] [--backend-port BACKEND_PORT]
               [--frontend-port FRONTEND_PORT] [--no-browser] [--listen LISTEN]
```

| Flag | Effect |
| --- | --- |
| `--dir DIRECTORY` | Workspace root containing the app at `app/` (default: current directory) |
| `--open` | Start the backend and frontend and open Studio in the browser |
| `--json` | Print the app overview as JSON and exit |
| `--backend-port BACKEND_PORT` | Backend port used with `--open` (default: `8000`) |
| `--frontend-port FRONTEND_PORT` | Frontend port used with `--open` (default: `3000`) |
| `--no-browser` | With `--open`, start the services without opening a browser |
| `--listen LISTEN` | Interface the backend and frontend bind with `--open` (default: `127.0.0.1`, this machine only; use `0.0.0.0` for all interfaces). With authentication off, other machines are refused unless `AUTH_ANON_ACCESS=open` (development access for every client); the launcher refuses `AUTH_ANON_ACCESS=local` on such an address and warns before it starts with `open`. |

=== "Windows"

    ```powershell
    python -m mozaiks studio --dir .\my-workspace --open
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks studio --dir ./my-workspace --open
    ```

Without `--open` or `--json`, it prints a summary like this:

```text
App Overview

Workspace:         /path/to/my-workspace/app
Route:             /apps/my-app/overview
Local Only:        True
App:               My App
Provider / Model:  not configured / not configured
Refinement Engine: enabled
...
Runtime Readiness: entry_point_configured

Next Step:
  Confirm your default provider and model in app/config/ai.json before starting build work.

Use 'python -m mozaiks studio --json' for machine-readable output.
Launch Studio with: python -m mozaiks studio --dir <workspace> --open
```

The route uses the `appId` that `init` derives from the app name (`My App`
becomes `my-app`). If the folder has no valid scaffold, `studio` lists the
missing files, tells you to run `onboard` first, and exits with `1`.

### `onboard`

Set up a workspace step by step. If the folder has no valid scaffold, `onboard`
creates one; it then asks for the app name, AI provider, and default model,
writes them to the app config, and offers to open Studio.

```text
mozaiks onboard [-h] [--dir DIRECTORY] [--preset {engine,chat,integrated,full}]
                [--name NAME] [--provider {google,anthropic,openai,local,other}] [--model MODEL]
                [--non-interactive] [--open-studio] [--backend-port BACKEND_PORT]
                [--frontend-port FRONTEND_PORT] [--no-browser]
```

| Flag | Effect |
| --- | --- |
| `--dir DIRECTORY` | Workspace root containing the app at `app/` (default: current directory) |
| `--preset` | Preset used if a scaffold must be created (default: `chat`) |
| `--name NAME` | App name, instead of prompting |
| `--provider` | Default AI provider, instead of prompting |
| `--model MODEL` | Default model name, instead of prompting |
| `--non-interactive` | Use the current config and the flags given, without prompting |
| `--open-studio` | Launch Studio when onboarding finishes |
| `--backend-port BACKEND_PORT` | Backend port used when launching Studio (default: `8000`) |
| `--frontend-port FRONTEND_PORT` | Frontend port used when launching Studio (default: `3000`) |
| `--no-browser` | Launch Studio services without opening a browser |

New workspaces default to `google` / `gemini-3.8-flash`. Existing provider/model
selections are retained unless overridden; selecting another provider without
`--model` uses that provider's default model. These values describe the workspace;
the [Studio models](model-configuration.md#studio-models), the runtime
environment and the refinement profiles select the models used for actual
requests.

=== "Windows"

    ```powershell
    python -m mozaiks onboard --dir .\my-workspace
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks onboard --dir ./my-workspace
    ```

On an empty folder, run with `--non-interactive --provider openai`, the output
ends:

```text
No valid Mozaiks scaffold found in /path/to/my-workspace
Bootstrapping a fresh 'chat' scaffold for my-workspace.

Created scaffold directories: app/config, app/security, app/services, app/modules, workflows, app/ui, app/brand
...
Updated app/app.json
Updated app/config/ai.json
Updated app/config/refinement_policy.yaml

Setup complete.
```

Always pass `--dir` when you run `onboard` from a Mozaiks source checkout.
Without it, `onboard` does not create a workspace: it finds the repository's
own Studio bundle under `factory_app/app` and rewrites its `config/ai.json`
and `config/refinement_policy.yaml`.

### `init`

Create a new app workspace scaffold: the `app/` bundle (config, brand, UI
manifest, data contract, and secrets policy), plus `requirements.txt`,
`.env.example`, a README, coding-agent guidance, and launch scripts. It does not
start anything. Apps themselves are created in Studio.

```text
mozaiks init [-h] [--name NAME] [--dir DIRECTORY] [--starter]
             [{engine,chat,integrated,full}]
```

| Argument | Effect |
| --- | --- |
| `preset` | Tier preset (default: `chat`). See [`info --available`](#info) for what each preset enables. |
| `--name NAME` | App name; when omitted, `init` prompts for it |
| `--dir DIRECTORY` | Target directory (default: derived from the app name) |
| `--starter` | Also add a starter workflow, `workflows/HelloWorkflow/` |

=== "Windows"

    ```powershell
    python -m mozaiks init chat --name "My App" --dir .\my-app
    ```

=== "macOS / Linux"

    ```bash
    python -m mozaiks init chat --name "My App" --dir ./my-app
    ```

```text
Initializing Mozaiks project: My App
Preset: chat
Scaffold: blank
Target: my-app

Created scaffold directories: app/config, app/security, app/services, app/modules, workflows, app/ui, app/brand
Created app/app.json (preset=chat)
...
Created root consumer files: requirements.txt, .env.example, README.md, AGENTS.md, CLAUDE.md, scripts/, .claude/

Project initialized successfully.
```

The next steps that `init` prints use PowerShell syntax, and the generated
`scripts/` launchers are PowerShell scripts. On macOS and Linux, activate the
virtual environment with `source .venv/bin/activate`, copy the env file with
`cp .env.example .env`, and open Studio with
`python -m mozaiks studio --dir . --open`.

The generated `requirements.txt` pins `mozaiks[gemini]` to the version that
created it, currently `0.2.0`, which on PyPI is the older public release. To run
the current Studio, install your Mozaiks checkout into the workspace
environment first with `python -m pip install -e <path-to-mozaiks>`; pip then
treats the pin as already satisfied when you run
`python -m pip install -r requirements.txt`.

The `full` preset includes the admin portal, so `init` also asks for an admin
email (press Enter to skip). `init` refuses, with exit code `1`, to write into
a folder that already contains a scaffold, or into the framework repository
root.

## Runtime Command

### `serve`

Start a host directly, without the Studio frontend. Useful when you only need
the runtime.

```text
mozaiks serve [-h] [--host {runtime,platform,studio}] [--port PORT] [--listen LISTEN]
              [--reload]
              [workspace]
```

| Argument | Effect |
| --- | --- |
| `workspace` | Workspace root (default: current directory) |
| `--host` | Host layer to start (default: `platform`). `studio` needs `factory_app`, which a Mozaiks repo checkout provides. |
| `--port PORT` | Port to listen on (default: `8000`) |
| `--listen LISTEN` | Interface to bind (default: `127.0.0.1`, this machine only). Use `--listen 0.0.0.0` to listen on all interfaces, for example in a container. With authentication off, other machines are refused unless `AUTH_ANON_ACCESS` is `public` (anonymous visitors) or `open` (development access for every client); `serve` refuses `AUTH_ANON_ACCESS=local` on such an address and warns before it starts with `open`. With no authentication configuration at all, `serve` refuses to start. |
| `--reload` | Enable uvicorn auto-reload (development only) |

```bash
python -m mozaiks serve ./my-app                            # platform host on :8000
python -m mozaiks serve ./my-app --host studio              # Studio host on :8000
python -m mozaiks serve ./my-app --host platform --reload   # with live reload
python -m mozaiks serve ./my-app --host platform --port 8001
```

On Windows, write the path as `.\my-app`.

`serve` looks for the app bundle at `<workspace>/app/app.json` or
`<workspace>/app.json` (or `factory_app/app` in the Mozaiks repo). It loads
`<workspace>/.env`, creating it from `.env.example` first when only the example
exists, then prints:

```text
App root : /path/to/my-app/app
Host     : platform  (127.0.0.1:8000)
```

The uvicorn startup log follows. Before printing these lines, `serve` checks
that MongoDB is reachable at `MONGO_URI`. If it is not, `serve` prints
`Error: MongoDB is not reachable at MONGO_URI (...)` with the command to rerun,
and exits with `1`.

## App Configuration Commands

Run `info` and `add` from the workspace root, the folder that contains
`app/app.json`. Anywhere else, both print `No app/app.json found.` and exit
with `1`.

### `info`

Show the app name, preset, and the features that preset enables, including any
per-feature overrides from `app/app.json`.

```text
mozaiks info [-h] [--available]
```

| Flag | Effect |
| --- | --- |
| `--available` | List every preset and the features it enables, instead of the current config |

```bash
python -m mozaiks info
```

```text
Current Configuration:

  App Name:      My App
  Preset:        chat
  Auth Required: False

Enabled Features:
    ✗ admin
    ✓ ai_runtime
    ✗ auth
    ✓ chat_ui
    ✗ event_bus
    ✗ modules

To enable more features, run:
  mozaiks add <feature>
  mozaiks add --preset <higher-tier>
```

A console that cannot print `✓` and `✗` shows `[x]` and `[ ]` instead.

`python -m mozaiks info --available` prints the presets:

```text
Available Tier Presets:

  engine       - AI workflow runtime only (headless API)
               Features: ai_runtime

  chat         - AI workflows + chat UI (chatbot builders)
               Features: ai_runtime, chat_ui

  integrated   - AI + chat + modules + event bus + auth (SaaS builders)
               Features: ai_runtime, modules, event_bus, auth, chat_ui

  full         - Everything including admin and subscriptions (full product builders)
               Features: ai_runtime, modules, event_bus, auth, admin, chat_ui
```

### `add`

Enable one feature, or switch the app to a different preset, by editing
`app/app.json`.

```text
python -m mozaiks add <feature>
python -m mozaiks add --preset <preset>
```

| Argument | Effect |
| --- | --- |
| `feature` | One of `modules`, `event_bus`, `auth`, `admin`, `chat_ui`. Sets `features.<feature>` to `true`. |
| `--preset PRESET` | One of `engine`, `chat`, `integrated`, `full`. Sets `preset` and removes per-feature overrides. |

Give exactly one of `feature` or `--preset`. Neither, both, or an unknown
value is a usage error and exits with `2`.

```bash
python -m mozaiks add auth
```

```text
Enabled feature: auth

Updated /path/to/my-app/app/app.json

Next Steps:
  - Add or review app/config/auth.yaml (schema_version: mozaiks.auth.v2)
  - Configure provider-neutral OIDC/JWT env handles in .env
  - Update authRequired in app/app.json

Restart the active host to apply changes, such as `python -m mozaiks serve . --host platform` or `python -m mozaiks studio --open`.
```

The next steps depend on what you enabled. Restart the running host to pick up
the change.

## Generation Command

### `gen`

Generate from a single prompt in the terminal. `gen` is a developer convenience;
reviewing, comparing, accepting and activating generated output happens in Studio.

```text
mozaiks gen [-h] [--prompt PROMPT] [--output OUTPUT]
            [--validation-strategy {e2b,docker,skip}] [--allow-interactive]
            [{workflow,app}]
```

| Argument | Effect |
| --- | --- |
| `mode` | `workflow` for agent workflows only, `app` for a full application |
| `--prompt`, `-p` | Description of what to build, at least 20 characters |
| `--output`, `-o` | Output directory (default: `./generated`) |
| `--validation-strategy` | App validation strategy (default: resolved from the current environment) |
| `--allow-interactive` | Start the run even when the workflow is conversational |

Without a mode or a prompt, `gen` asks for the mode, a multi-line description,
the output directory (default `./generated-<mode>`), and the validation
strategy.

`gen` refuses to start unless `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, or
`AZURE_OPENAI_API_KEY` is set (`Error: No LLM API key found.`, exit code `1`).
The runtime builds OpenAI clients only, though, so a run that reaches a model
needs `OPENAI_API_KEY`. `MONGO_URI` is optional; without it, generation still
runs, but build records, artifacts, and usage events are not saved.

`gen` only runs one-shot workflows. Before any model call it reads the
workflow's own config, and a workflow that waits for a user reply is refused,
because the terminal cannot answer it. Both modes run the factory
AgentGenerator workflow, which opens by interviewing the user, so the run
stops there, points you to Studio, and exits with `1`:

```bash
python -m mozaiks gen workflow --prompt "A support assistant that drafts refund replies"
```

After the run banner, the output ends:

```text
Error: AgentGenerator is a conversational workflow: it asks clarifying questions and waits for your reply.
  `mozaiks gen` takes a single --prompt and cannot carry a reply, so this run would stall waiting for input after spending tokens and writing no files. Refusing before any model call.

Detected from the workflow's own config:
    - orchestrator.yaml declares human_in_the_loop: true
    - transition_graph.yaml hands control to the user (InterviewAgent -> user)

Run this generation in Studio instead:
    mozaiks studio --dir . --open
    Studio drives the conversation and supports replies.

To start the run anyway and drive it elsewhere, pass --allow-interactive (the run will still pause at the first question).
```

`--allow-interactive` starts the run anyway. It pauses at the first question,
spends tokens, and writes no files, so use it only for a run you will continue
somewhere else. A run that does complete prints `Generation complete!` and
lists the files it wrote; one that fails, pauses for input, or writes nothing
reports an error.

## Export Command

### `export`

Export a generated app with the exact Mozaiks runtime that built it and that
its checks ran on. A Studio build pins that commit in the app's `requirements.txt`
(`mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/<commit>.zip`)
and records it under `runtime` in `provenance.yaml`. The command never pushes
or publishes anything.

```text
mozaiks export [-h] --output OUTPUT [--vendor-runtime] bundle_dir
```

| Argument | Effect |
| --- | --- |
| `bundle_dir` | The app root: the folder holding `app.json`, `provenance.yaml` and `requirements.txt` |
| `--output OUTPUT` | A new or empty directory for the exported app |
| `--vendor-runtime` | Build the recorded commit into a wheel and ship it in the app instead of downloading it from GitHub |

Studio saves each build under
`generated/apps/<app_id>/<build_id>/app/` (or under
`MOZAIKS_GENERATED_ARTIFACTS_PATH` when set). A ZIP downloaded from Studio's
Launch page holds the same files in one top-level folder.

Without `--vendor-runtime`, the command checks that the pinned commit is on
the `main` branch of the Mozaiks repository on GitHub, then copies the app's
files unchanged. It leaves out what running or developing the app adds beside
it, never part of a build: `.env` files (a `.env.example` is kept), virtual
environments, `node_modules`, `.git` and caches, and what a served app stores
in the folder it runs from, which can hold other people's files: `logs/`,
chat uploads (`uploads/`), generated media (`generated_media/`) and stored
artifact bundles (`generated_artifacts/`) at the top of the app folder, and
any folder inside the app that `UPLOAD_STORAGE_DIR` or
`MOZAIKS_MEDIA_STORAGE_DIR` names. It reads those two settings as
`mozaiks serve` does, from the shell first and then from the app's `.env`,
and takes a relative value as relative to the app folder; it refuses when one
names the app folder itself. Only those names are left out: anything else in
the folder is copied, so review the output before you publish it. It lists
what it left out on standard error and under `skipped` in its JSON result. It
refuses, naming the reason, when the app records no runtime (for example a
build made from uncommitted Mozaiks changes; the build's `requirements.txt`
then starts with a `# Mozaiks runtime not pinned` comment naming the code),
when `requirements.txt` installs anything from a link, a local path, a local
archive or another package index, or names a package that is part of Mozaiks
itself such as `mozaiksai`, when the commit is not on `main` (a commit only on
another branch or in a fork is refused even though GitHub serves its archive),
or when GitHub cannot be reached or answers with an error. It reads the head
commit of the `main` branch from GitHub and compares the pinned commit with
it, two anonymous requests to the GitHub API.

With `--vendor-runtime`, run the command from a Mozaiks Git checkout that
contains the pinned commit. It builds a wheel from that commit (not from your
working files), adds it as `vendor/mozaiks-*.whl`, points `requirements.txt` at
it, adds `COPY vendor/ ./vendor/` to the generated `Dockerfile`, and records
`runtime.source: vendored`. Extras on the runtime line, such as `[azure]`,
stay on the wheel line. Building the wheel uses the build requirements that
commit's `pyproject.toml` declares (for example `setuptools>=83.0.0` and
`wheel`), which must already be installed in the same Python environment; when
they are missing or too old, the command names them and the `pip install`
command that installs them. Use it when the commit is not on `main`.

```bash
python -m mozaiks export generated/apps/my-app/build-1/app --output ../my-app-release
python -m mozaiks export generated/apps/my-app/build-1/app --output ../my-app-release --vendor-runtime
```

The command prints the export result as JSON and exits with `1` when it refuses.

## Diagnostic Commands

### `migrations status`

Read generated-app data migration history and report failed, in-progress, and
unknown migrations. It only reads; it changes nothing. It reads MongoDB
through `MONGO_URI`.

```text
mozaiks migrations status [-h] [--app-id APP_ID] [--status STATUS] [--limit LIMIT]
                          [--database-name DATABASE_NAME] [--json]
```

| Flag | Effect |
| --- | --- |
| `--app-id APP_ID` | Report one app only |
| `--status STATUS` | Filter by status, such as `applied`, `in_progress`, or `failed` |
| `--limit LIMIT` | Maximum rows to return (default: `100`) |
| `--database-name DATABASE_NAME` | Override the migration history database name |
| `--json` | Print the full report as JSON |

```bash
python -m mozaiks migrations status --app-id my-app
```

```text
Migration health:
  total:       0
  applied:     0
  in_progress: 0
  failed:      0
  unknown:     0
  blockers:    no
  unknown_statuses: no

Rows: none
```

When there are rows, each one lists `app_id`, `migration_id`, `status`,
`applied_at`, `failed_at`, and `error_message`. The command exits with `1` when
the report has blockers or unknown statuses, and `2` when the report cannot be
loaded, so it can gate a script or CI step.

### `context index`

Scan a local workspace and register it for App Intelligence: it saves the
source context, builds an app context graph and an `AppIntelligenceSnapshot`,
and registers a new `AppContextVersion`. Results are saved as build records,
so it needs a reachable `MONGO_URI`. Studio stays the place to view the
results.

```text
mozaiks context index [-h] --app-id APP_ID [--workspace WORKSPACE]
                      [--artifact-key ARTIFACT_KEY] [--draft]
                      [--generated-artifacts-root GENERATED_ARTIFACTS_ROOT] [--json]
```

| Flag | Effect |
| --- | --- |
| `--app-id APP_ID` | Required. The app id to index the workspace under |
| `--workspace WORKSPACE` | Workspace root to scan (default: current directory) |
| `--artifact-key ARTIFACT_KEY` | Artifact key for the indexed app bundle (default: `app_intelligence_workspace`) |
| `--draft` | Register the `AppContextVersion` as a draft instead of making it current |
| `--generated-artifacts-root GENERATED_ARTIFACTS_ROOT` | Override where the indexed source bundle is written (default: `MOZAIKS_GENERATED_ARTIFACTS_PATH`, else `generated/`; a relative path resolves against the Mozaiks installation, not the workspace) |
| `--json` | Print the full result as JSON |

Run from a freshly initialized workspace:

```bash
python -m mozaiks context index --app-id my-app --workspace . --draft
```

```text
App Intelligence index registered.
  app_id: my-app
  app_bundle_artifact_version_id: av_...
  source_context_artifact_version_id: av_...
  app_intelligence_artifact_version_id: av_...
  app_context_version_id: ctx_my_app_av_...
  graph_artifact_version_id: av_...
  indexed_file_count: 30
  health_status: warning
  core_surface_file_count: 10
  warning: context_graph_sensitive_paths_skipped
  scan_warnings:
    - context_graph_sensitive_files_skipped:3
  artifact_path: /path/to/mozaiks/generated/app_intelligence/my-app/<timestamp>/artifact.zip
```

Health warnings, blockers, and scan warnings are listed above `artifact_path`
when there are any.

## Agent Guidance Command

### `sync-agent-guidance`

Check or repair the coding-agent guidance files in an app workspace:
`AGENTS.md`, `CLAUDE.md`, and the rules and skills under `.claude/`. `serve`,
`studio`, and `onboard` already refresh the Mozaiks-managed blocks in these
files, so you only need this command to inspect or repair them by hand.

```text
mozaiks sync-agent-guidance [-h] [--dir DIRECTORY] [--check] [--write-missing] [--update]
                            [--force]
```

| Flag | Effect |
| --- | --- |
| `--dir DIRECTORY` | Workspace root (default: current directory) |
| `--check` | Report status only. This is the default. |
| `--write-missing` | Create missing files; leave existing files unchanged |
| `--update` | Create missing files and update only the Mozaiks-managed blocks in existing files |
| `--force` | Overwrite every guidance file with the current template |

When more than one mode flag is given, the strongest wins: `--force`, then
`--update`, then `--write-missing`. Files without a Mozaiks-managed block are
reported as `unmanaged` and left alone unless you use `--force`.

```bash
python -m mozaiks sync-agent-guidance --dir .
```

```text
Agent guidance sync: /path/to/my-app
Mode: check
  [current] AGENTS.md - already matches template
  [current] CLAUDE.md - already matches template
  [current] .claude/rules/app-bundle.md - already matches template
  ...

Summary: current=14
```

In check mode, the command exits with `1` when any file is missing, outdated,
or unmanaged, and suggests the flag that applies changes.

## Troubleshooting

For `WinError 5`, an unquoted PowerShell API key, or `Backend failed to start`,
see [Local Setup](local-setup.md#troubleshooting). A successful scaffold followed
by a startup error does not require deleting or recreating the workspace.

??? "Port already in use"

    === "Windows"

        ```powershell
        python -m mozaiks studio --dir .\my-workspace --open --backend-port 8001 --frontend-port 3001
        ```

    === "macOS / Linux"

        ```bash
        python -m mozaiks studio --dir ./my-workspace --open --backend-port 8001 --frontend-port 3001
        ```

??? "`mozaiks` command not found"
    Use `python -m mozaiks` instead. The `mozaiks` shortcut requires the Python
    scripts directory to be on PATH, which some systems do not configure automatically.

---

## Development Commands

For contributors working from a repo checkout:

| Command | What it does |
| --- | --- |
| `ruff check .` | Lint the codebase |
| `ruff check --fix .` | Lint and auto-fix |
| `mypy mozaiksai/ factory_app/ --ignore-missing-imports --disable-error-code=import-untyped` | Type-check the packages CI type-checks |
| `pytest` | Run all tests |
| `pytest tests/test_foo.py` | Run a single test file |
| `pytest tests/test_foo.py::test_bar` | Run a single test |

For full contributor setup see [Local Setup](local-setup.md).
