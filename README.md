# Mozaiks

<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/BlocUnited-LLC/mozaiks/main/docs/assets/logo-dark.png">
  <img src="https://raw.githubusercontent.com/BlocUnited-LLC/mozaiks/main/docs/assets/logo-light.png" alt="Mozaiks" width="260"/>
</picture>

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://github.com/BlocUnited-LLC/mozaiks/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11+-blue?logo=python)](https://www.python.org/)
[![AG2](https://img.shields.io/badge/AG2-1.4.4-green)](https://github.com/ag2ai/ag2)
[![Discord](https://img.shields.io/badge/Discord-join%20us-5865F2?logo=discord&logoColor=white)](https://discord.gg/Qnsywad9kp)

[![Studio](https://img.shields.io/badge/Studio-management%20interface-7c3aed)](https://docs.mozaiks.ai/studio/)
[![Runtime](https://img.shields.io/badge/Runtime-AI%20substrate-0f766e)](https://github.com/BlocUnited-LLC/mozaiks/blob/main/ARCHITECTURE.md)
[![Workflows](https://img.shields.io/badge/Workflows-builder%20systems-2563eb)](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/architecture/workflows/workflow-authoring-contracts.md)
[![Community](https://img.shields.io/badge/Community-contributors%20welcome-f59e0b)](https://github.com/BlocUnited-LLC/mozaiks/graphs/contributors)

</div>

## What is Mozaiks?

Mozaiks is an open-source AI app factory for building, running, and iterating on
AI-native software products.

It brings together three things that usually live in separate tools:

- **Mozaiks Studio** for creating apps, continuing builds, and managing them.
- **AI workflow orchestration powered by [AG2](https://github.com/ag2ai/ag2)** for planning, tool use, human
  review, and generation.
- **Generated app files** with modules, pages, workflows, config, and brand
  assets that Mozaiks validates before making active.

The goal is not to generate a throwaway demo. Mozaiks stages production-shaped
artifacts, validates them against strict contracts, and keeps runtime concerns
separate from builder workflows.

## Genesis Builds and Refinement Runs

Every Mozaiks app begins with one **Genesis Build**: the first complete journey
from product intent to a staged, validated app. It establishes the app's first
canonical artifact lineage.

Every later change is a **Refinement Run**. Mozaiks starts from the app's current
artifacts and history, determines what the request affects, and re-enters only
the parts of the build needed to stage a safe new version for review. A small
copy fix and a major product rethink are both Refinement Runs; their scope and
route are different, but neither discards the app's lineage.

Internally, the Refinement Engine classifies and routes Refinement Runs. Genesis
Build and Refinement Run are the product-facing lifecycle terms.

## Quickstart

Five steps from installation to your first app in Studio.

### Prerequisites

- Python 3.11+
- Node.js 20.19+ or 22.12+ (the Studio frontend builds with Vite 8, which
  requires Node.js `^20.19.0 || >=22.12.0`)
- A reachable MongoDB database for workspace state
- Git, and Docker for app builds: Studio tests every app it builds in a local
  Docker image made from your checkout (see
  [Getting Started's prerequisites](https://docs.mozaiks.ai/getting-started/#prerequisites)
  for the Docker settings Studio needs on macOS and Linux)

Docker Desktop is not required to run MongoDB; use MongoDB Atlas, a local
MongoDB install, or Docker only if that is how you prefer to run MongoDB.

Commands below are shown for Windows PowerShell and for macOS / Linux shells
(bash or zsh) wherever the two differ.

### 1. Install

Use an editable source checkout for the current Studio and Factory with Gemini.
These commands are the same in every shell:

```bash
git clone https://github.com/BlocUnited-LLC/mozaiks.git
cd mozaiks
```

Follow [Local Setup’s editable install steps](https://docs.mozaiks.ai/local-setup/#manual-editable-setup)
to create and activate a virtual environment and install the checkout, up to
and including `python -m pip install -e .`, then come back here. In Windows
PowerShell, if activating it says running scripts is disabled on this system,
run `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once (answer Y), then
activate again.

Then install the Studio frontend's packages (the same in every shell). `npm ci`
leaves the tracked lock file unchanged, and Studio lets you download apps only
from an unchanged checkout:

```bash
npm --prefix web_shell ci
```

Studio tests apps in a local Docker image built from the same commit as Studio.
For the commands below, [build the image manually](https://docs.mozaiks.ai/getting-started/#build-the-app-test-image)
and repeat after each `git pull`. Step 3 sets its ID. Alternatively, skip the
manual build and the image ID assignment, start Docker and add `--build-validator`
to the step 4 command from a clean source checkout.

The public [PyPI wheel](https://pypi.org/project/mozaiks/) is currently the older
0.2.0 release from October 2026 and predates the Gemini setup below: its builds
call OpenAI only, with `OPENAI_API_KEY`.
Use `python -m pip install 'mozaiks==0.2.0'` in a separate environment only if you need that release.
Framework contributors can install development
dependencies with `python -m pip install -e ".[dev]"`.

Profile photo uploads, raster brand previews and new image backgrounds use
the optional `images` extra. Run `python -m pip install -e ".[images]"` from
the checkout and [restart Studio](https://docs.mozaiks.ai/getting-started/#troubleshooting)
to enable them. This installs pyvips and
the packaged libvips runtime. The development install includes them for tests.
Neither install requires Pillow.

With the base install, existing profile photos and saved backgrounds still
work. Studio uses the app identity fallback for previews. You can keep a
background, choose a solid color or reuse a verified SVG logo. Image uploads
are rejected and background generation stays off until processing is available.

On macOS and Linux, use `python3` wherever these steps say `python` if your
system has no `python` command. If pip refuses with an
`externally-managed-environment` error, create and activate a virtual
environment first, as shown in
[Local Setup](https://docs.mozaiks.ai/local-setup/#manual-editable-setup).

### 2. Point Mozaiks at MongoDB

Studio stores workspace state in MongoDB, so configure it before opening Studio:
MongoDB must already be running; setting its URI does not start the database.

**Windows (PowerShell)**

```powershell
# Local MongoDB
$env:MONGO_URI="mongodb://localhost:27017/mozaiks"
```

**macOS / Linux (bash or zsh)**

```bash
# Local MongoDB
export MONGO_URI="mongodb://localhost:27017/mozaiks"
```

For another MongoDB server, replace the local URI with its connection string.
If you need to start a local database, follow
[Getting Started](https://docs.mozaiks.ai/getting-started/#2-start-mongodb).

### 3. Set a provider key and the image ID

You can open Studio without a key, but set an LLM API key before running builds.
Studio defaults to Gemini 3.8 Flash when Gemini is available.
For supported Gemini calls, use a [Google AI Studio Free Tier key](https://aistudio.google.com/api-keys).
A full build may exceed your project's model quota. Check the
[active limits](https://aistudio.google.com/rate-limit) before starting.
Use a paid project only if you accept its usage charges.
[Measured build usage and setup](https://docs.mozaiks.ai/model-configuration/#local-oss-setup).

**Windows (PowerShell)**

```powershell
$env:GEMINI_API_KEY="your-gemini-api-key"
$env:MOZAIKS_APP_RUNTIME_IMAGE_ID=(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)
```

**macOS / Linux (bash or zsh)**

```bash
export GEMINI_API_KEY="your-gemini-api-key"
export MOZAIKS_APP_RUNTIME_IMAGE_ID="$(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)"
```

Replace `your-gemini-api-key` with your own key and keep the quotes. In PowerShell, an
unquoted key is treated as a command and produces "not recognized". Keep the
key private when sharing terminal output. The second line gives Studio the ID
(`sha256:...`) of the app test image from step 1.

To use OpenAI in Studio, configure `OPENAI_API_KEY`. That choice defaults to
GPT-6 Luna with the
Responses API and medium reasoning effort. See [Studio model configuration](https://docs.mozaiks.ai/model-configuration/#studio-models)
for overrides and how they affect unfinished builds.

Variables set this way last only for the current terminal session. Run
step 4 in the same terminal, or set them again in a new one.

### 4. Create your workspace and open Studio

**Windows (PowerShell)**

```powershell
Set-Location $env:USERPROFILE
python -m mozaiks quickstart --dir .\mozaiks-workspace
```

**macOS / Linux (bash or zsh)**

```bash
cd "$HOME"
python -m mozaiks quickstart --dir ./mozaiks-workspace
```

These commands create `mozaiks-workspace` inside your user folder, start the
local Studio, and open it in your browser. You can choose another writable
folder instead. A relative `--dir` path starts from the terminal's current
directory; on Windows, avoid `C:\Windows\System32` and `C:\Program Files`.

`mozaiks-workspace` is the local workspace folder Mozaiks uses for generated
output, config, and launch scripts. It is not the app itself. The app is
created later from inside Studio.

### 5. Start your Genesis Build

In Studio (`http://127.0.0.1:3000/apps`), click `Create App`. On **Choose Your
App Journey**, check the **AI model**, choose **Build Something New** →
**Start Build**, then describe what you want to build. The workflow walks you
through the build steps and, once the app passes its checks, saves it as a
draft for review. Find unfinished builds under **My Apps**. If you started a
first build before upgrading and Studio cannot verify its original inputs,
start again from **Create App**.

Generating and validating the draft does not accept it. Review it, then click
**Accept this draft** when it is right: that makes it your app's current build.
**Activate this version** then makes that build the active version in your
workspace.
After you accept it, describe any later change to start a Refinement Run against
the app you already have. See [Genesis Builds and Refinement Runs](https://docs.mozaiks.ai/getting-started/genesis-builds-and-refinement-runs/)
for examples ranging from a typo fix to a major product rethink.

### Troubleshooting

If setup fails, check three things first: use `python -m mozaiks` if the
`mozaiks` command is unavailable, make sure `MONGO_URI` points to a reachable
MongoDB instance, and set the API key for your selected Studio model before
running builds.

For `[WinError 5] Access is denied`, return to your user folder as shown in
step 4. Administrator access is not needed. If you see `Setup complete` followed
by `Backend failed to start`, the workspace was created but the server failed;
keep the workspace and follow
[backend startup troubleshooting](https://docs.mozaiks.ai/local-setup/#backend-failed-to-start).

For a missing or mismatched app test image, start Docker and stop the running
Studio backend so it picks up the new settings. Set `MOZAIKS_APP_RUNTIME_IMAGE_ID`
to the matching image ID or clear it before using `--build-validator`. An
explicit ID takes precedence. [Reopen the same workspace](https://docs.mozaiks.ai/getting-started/#troubleshooting).

- **“A new build requires a local app test image matching Studio.”** Generation
  never started. Open your original draft in **My Apps** and choose
  **Project** → **Start build**.
- **“The app build is unverified.”** If the chat shows **Workflow failed** and
  Studio can verify the original inputs, choose **Retry failed workflow**.
  For a first build saved before the upgrade without those records, use
  **Create App** to start again.

### Where To Go Next

| Guide | What it covers |
|---|---|
| [Use Studio](https://docs.mozaiks.ai/studio/) | The workspace and app-dashboard pages |
| [Genesis Builds and Refinement Runs](https://docs.mozaiks.ai/getting-started/genesis-builds-and-refinement-runs/) | Create the first version, then make safe changes without starting over |
| [Add a Workflow](https://docs.mozaiks.ai/guides/adding-workflows/01-overview/) | Extend an app with a custom AI workflow |
| [Add a Module](https://docs.mozaiks.ai/guides/adding-modules/01-overview/) | Add a self-contained backend capability |
| [Add a Page](https://docs.mozaiks.ai/guides/adding-pages/01-overview/) | Add new pages and routes to your app workspace |
| [Config Files](https://docs.mozaiks.ai/guides/configs/) | Find the right file to edit |
| [Integrations](https://docs.mozaiks.ai/guides/integrations/01-overview/) | Connect shared services once and let apps declare what they need |
| [App Shell & Branding](https://docs.mozaiks.ai/guides/custom-brand-integration/01-overview/) | Themes, navigation, logos, and shell behavior |
| [Self-Hosting](https://docs.mozaiks.ai/guides/self-hosting/) | Run Mozaiks on your own server |

Want to contribute? See the [Contributing guide](https://docs.mozaiks.ai/contributing/).

## What The Framework Gives You

Generation is the visible part. What makes the generated output worth keeping is
the runtime underneath it, which is the same runtime whether an app was
generated or hand-written.

### Subscription to entitlement to feature gate

The pattern almost every SaaS rebuilds by hand. In Mozaiks it is a runtime
primitive: a module action names a capability, and the executor checks it before
dispatch.

```yaml
# modules/reports/module.yaml
actions:
  - id: export_report
    description: Export the current report as CSV
    handler_method: export_report
    entitlement_gate: reports.export    # checked before the handler runs
```

`app/config/subscriptions.yaml` declares which plans grant `reports.export`.
Apps with no subscriptions get `NoOpEntitlementAdapter` and are entirely
unaffected. Enforcement fails closed: an adapter that errors denies rather than
grants.

### Ports and adapters, not a framework you are stuck inside

Infrastructure sits behind protocols the runtime declares and never implements
for you:

| Port | Contract | Ships with |
|---|---|---|
| `EntitlementPort` | is this capability granted for this scope? | no-op + config-driven adapters |
| `ArtifactContentStore` | read/write build bundle bytes | local filesystem + MongoDB GridFS |
| `AppBackendPort` | runtime to backend request/emit/health | generic HTTP adapter |
| `SandboxPort` | isolated execution sessions | Docker adapter |

Swap any of them for your own without forking the runtime.

### Contracts that are validated, not conventions that are hoped for

Every canonical YAML shape - modules, actions, events, reactions, pages,
workflows, data contracts - is backed by a strict typed model and validated
before it becomes active. A contract that cannot be generated repeatably and
validated deterministically is not treated as a contract.

### Execution boundaries you can reason about

Chat sessions and their messages are stored in MongoDB and survive a restart.
In-flight runs are held in process memory, so a restart interrupts any run
active on that instance (see
[Deploying a New Version](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/operations/zero-downtime-deploy.md)).
With database persistence enabled, a MongoDB lease lets only one instance
start, resume, or restart a given chat at a time.
Module dispatch requires an explicit authority object rather than trusting the
caller. Tenant isolation goes through one canonical scope filter instead of each
query hand-rolling its own.

### Apps you can leave with

Generated apps are provider-neutral and self-hostable: a Dockerfile, a compose
file, an env manifest, and staged data-contract migrations. Nothing requires
BlocUnited's hosted platform to run.

---

## 🎨 See It In Action

<div align="center">

### 💬 Embeddable Floating Widget

![Widget Demo](https://raw.githubusercontent.com/BlocUnited-LLC/mozaiks/main/docs/assets/widgetAction.gif)

*Drop a floating assistant anywhere in your app — click the button to expand/collapse the chat interface*

---

### 🔀 Dual-Mode Interface

| Workflow Mode | Ask Mode |
|:---:|:---:|
| ![Workflow Mode](https://raw.githubusercontent.com/BlocUnited-LLC/mozaiks/main/docs/assets/ArtifactLayout.png) | ![Ask Mode](https://raw.githubusercontent.com/BlocUnited-LLC/mozaiks/main/docs/assets/AskMozaiks.png) |
| *Chat + Artifact split view* | *Full chat with history sidebar* |

</div>
---

## 📚 Documentation

- [Architecture Overview](https://github.com/BlocUnited-LLC/mozaiks/blob/main/ARCHITECTURE.md) — System design and component model
- [Getting Started](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/getting-started.md) — Full setup guide
- [Releasing](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/releasing.md) — Release hold and future publish workflow
- [Workflow Routing Transitions](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/architecture/workflows/workflow-routing-transitions.md) — Flagship orchestration capability and runtime semantics
- [Workflow Authoring Contracts](https://github.com/BlocUnited-LLC/mozaiks/blob/main/docs/architecture/workflows/workflow-authoring-contracts.md) — Canonical strict YAML contract
- [Contributing](https://github.com/BlocUnited-LLC/mozaiks/blob/main/CONTRIBUTING.md) — Development workflow

Preview the docs locally with `python -m pip install -e ".[docs]"` followed by
`python -m mkdocs serve` (the same commands in every shell). See
[Contributing](https://github.com/BlocUnited-LLC/mozaiks/blob/main/CONTRIBUTING.md#what-you-can-contribute-without-extra-setup)
for details.

---

## Contributing

Fork, branch, install development dependencies with `pip install -e ".[dev]"`,
make a focused change, run the relevant tests, and open a pull request.
Documentation, most tests, and many CLI changes don't need MongoDB, Node.js,
or an LLM API key. See [CONTRIBUTING.md](CONTRIBUTING.md) for the full path.

Looking for a first issue? Start with
[good first issue](https://github.com/BlocUnited-LLC/mozaiks/labels/good%20first%20issue)
— comment on one to claim it before you start, so two people do not build the
same fix.

Using an AI coding agent? Welcome — read the
[AI Policy](.github/AI_POLICY.md) first. It is short, and it applies to
maintainers and their agents on the same terms.

Questions, or want to talk through an approach before writing code? Join us on
[Discord](https://discord.gg/Qnsywad9kp).

## Contributors Wall

Everyone who reports bugs, writes docs, reviews code, or ships fixes helps
Mozaiks grow. The wall below keeps the original community credits together with
new contributors whose authored commits are recognized on `main`.

<!-- contributors:auto:start -->
<p align="center">
  <a href="https://github.com/aaas72" title="aaas72"><img src="https://github.com/aaas72.png?size=80" width="64" height="64" alt="aaas72" /></a>
  <a href="https://github.com/aditya226-sharma" title="aditya226-sharma"><img src="https://github.com/aditya226-sharma.png?size=80" width="64" height="64" alt="aditya226-sharma" /></a>
  <a href="https://github.com/BittuBarnwal7479" title="BittuBarnwal7479"><img src="https://github.com/BittuBarnwal7479.png?size=80" width="64" height="64" alt="BittuBarnwal7479" /></a>
  <a href="https://github.com/elCaptnCode" title="elCaptnCode"><img src="https://github.com/elCaptnCode.png?size=80" width="64" height="64" alt="elCaptnCode" /></a>
  <a href="https://github.com/hammadfarooq-ai" title="hammadfarooq-ai"><img src="https://github.com/hammadfarooq-ai.png?size=80" width="64" height="64" alt="hammadfarooq-ai" /></a>
  <a href="https://github.com/itsnevu" title="itsnevu"><img src="https://github.com/itsnevu.png?size=80" width="64" height="64" alt="itsnevu" /></a>
  <a href="https://github.com/marklysze" title="marklysze"><img src="https://github.com/marklysze.png?size=80" width="64" height="64" alt="marklysze" /></a>
  <a href="https://github.com/monkey9-Cyber-cat-Spidy" title="monkey9-Cyber-cat-Spidy"><img src="https://github.com/monkey9-Cyber-cat-Spidy.png?size=80" width="64" height="64" alt="monkey9-Cyber-cat-Spidy" /></a>
  <a href="https://github.com/sarthak-here" title="sarthak-here"><img src="https://github.com/sarthak-here.png?size=80" width="64" height="64" alt="sarthak-here" /></a>
  <a href="https://github.com/TianHengZhuang" title="TianHengZhuang"><img src="https://github.com/TianHengZhuang.png?size=80" width="64" height="64" alt="TianHengZhuang" /></a>
  <a href="https://github.com/vidhuUC" title="vidhuUC"><img src="https://github.com/vidhuUC.png?size=80" width="64" height="64" alt="vidhuUC" /></a>
  <a href="https://github.com/Xayar145" title="Xayar145"><img src="https://github.com/Xayar145.png?size=80" width="64" height="64" alt="Xayar145" /></a>
  <a href="https://github.com/Youssef-AMARZOU" title="Youssef-AMARZOU"><img src="https://github.com/Youssef-AMARZOU.png?size=80" width="64" height="64" alt="Youssef-AMARZOU" /></a>
</p>
<!-- contributors:auto:end -->

The contributor wall is maintained from GitHub-attributed commits and historical
credits previously displayed in our public wall. A GitHub Actions workflow
refreshes the list after merges and reconciles it daily, with changes reviewed
through a pull request. Reviews, bug reports, and other contributions are valued
even when they do not produce a commit-linked avatar. See the
[contributors graph](https://github.com/BlocUnited-LLC/mozaiks/graphs/contributors)
and [GitHub contributor attribution rules](https://docs.github.com/en/repositories/viewing-activity-and-data-for-your-repository/viewing-a-projects-contributors).

This project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

MIT. See [LICENSE](LICENSE). The license covers the code, not the "Mozaiks"
and "MozaiksPay" names and logo — see [TRADEMARK.md](TRADEMARK.md).
