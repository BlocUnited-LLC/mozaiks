# Getting Started

This page takes you from a fresh machine to Studio and your first build, one
step at a time. Run the commands in one terminal, in order.

Steps 1–4 need no LLM key. The build in step 5 is where the key is used:

| Step | LLM key | Cost |
| --- | --- | --- |
| [1. Install](#1-install) | Not needed | None: Mozaiks is MIT-licensed |
| [2. Start MongoDB](#2-start-mongodb) | Not needed | None with a local MongoDB; MongoDB Atlas also has a free tier |
| [3. Set environment variables](#3-set-environment-variables) | You set it here | None |
| [4. Create your workspace and open Studio](#4-create-your-workspace-and-open-studio) | Not needed: Studio opens without one | None to open it |
| [5. Build your first app](#5-build-your-first-app) | Required | Model usage. An eligible Gemini Free Tier project covers supported calls within its quota; a full build may exceed it. |

## Prerequisites

- Git
- Python 3.11+
- Node.js 20.19+ or 22.12+, with npm (required by the Vite 8 frontend toolchain)
- Docker Desktop — [download here](https://www.docker.com/products/docker-desktop/).
  Studio tests each generated app in a local Docker image (step 3), and step 2
  can run MongoDB in a container. Without Docker, Studio still opens and builds
  still run, but every build ends unverified and cannot be exported or
  promoted, so set Docker up before you spend model calls on a build. With an
  existing MongoDB server, Docker is needed only for the app test image.

## 1. Install

Use a source checkout for the current Studio and Factory with Gemini. Clone it
into your user folder so the paths later on this page match:

=== "Windows"

    ```powershell
    Set-Location $env:USERPROFILE
    git clone https://github.com/BlocUnited-LLC/mozaiks.git
    cd mozaiks
    ```

=== "macOS / Linux"

    ```bash
    cd "$HOME"
    git clone https://github.com/BlocUnited-LLC/mozaiks.git
    cd mozaiks
    ```

Next, run the first code block of
[Local Setup’s editable install steps](local-setup.md#manual-editable-setup),
then come back here. It creates `.venv` inside the clone, activates it and
installs the checkout with `python -m pip install -e .`. Keep that environment
active for the remaining commands; this page covers the rest of the setup.

Install the frontend packages once, from the same `mozaiks` folder (the same
commands in every shell):

```bash
npm --prefix chat-ui install
npm --prefix web_shell install
```

!!! note "The PyPI wheel is older"
    The public [PyPI wheel](https://pypi.org/project/mozaiks/) is currently the
    older 0.2.0 release from October 2026 and predates the Gemini setup below.
    Use `python -m pip install 'mozaiks==0.2.0'`
    in a separate environment only if you need that release. The rest of this
    page assumes the source checkout.

## 2. Start MongoDB

Mozaiks requires a database to store your apps, build history, and workspace
state. Studio does not start without one. The easiest way to start one is via
Docker.

Start Docker Desktop, then run the command below. Skip this step if you already
have a reachable MongoDB server. Setting `MONGO_URI` in step 3 only selects the
database; it does not start one.

=== "Windows"

    ```powershell
    docker run -d --name mozaiks-mongo -p 27017:27017 mongo:7
    ```

=== "macOS / Linux"

    ```bash
    docker run -d --name mozaiks-mongo -p 27017:27017 mongo:7
    ```

!!! note "Don't want Docker for the database?"
    Use [MongoDB Atlas](https://www.mongodb.com/atlas) (free tier, cloud-hosted,
    nothing to install). Set `MONGO_URI` to your Atlas connection string in step 3.

## 3. Set environment variables

Set the database and your model key. The key is used only when a build runs in
step 5:

=== "Windows"

    ```powershell
    $env:MONGO_URI="mongodb://localhost:27017/mozaiks"
    $env:GEMINI_API_KEY="your-gemini-api-key"
    ```

=== "macOS / Linux"

    ```bash
    export MONGO_URI="mongodb://localhost:27017/mozaiks"
    export GEMINI_API_KEY="your-gemini-api-key"
    ```

Replace `your-gemini-api-key` with your own key and keep the quotes. PowerShell tries to run
an unquoted key as a command, producing "not recognized". Do not share your key
in terminal transcripts or screenshots. Using Atlas? Replace `MONGO_URI` with
your Atlas connection string.

!!! note "Which key, and what it costs"
    Studio defaults to **Gemini 3.8 Flash** when Gemini is available. Create a
    key in [Google AI Studio](https://aistudio.google.com/api-keys). An eligible
    Free Tier project can make supported Gemini calls within its quota. A full
    build may exceed your project's model quota. Use a paid project only if you
    accept its charges. Google may use Free Tier inputs and outputs to improve
    its products, so use non-sensitive examples. See
    [model configuration and measured build usage](model-configuration.md#local-oss-setup).

??? note "Using OpenAI or Anthropic instead"
    Studio offers two model choices for builds: Gemini and OpenAI. For OpenAI,
    set `OPENAI_API_KEY`, `LLM_PRIMARY_API_TYPE=openai` and `LLM_PRIMARY_MODEL`;
    Studio's OpenAI choice defaults to `gpt-6-luna`. Change the model behind
    each choice with `MOZAIKS_STUDIO_GEMINI_MODEL` or
    `MOZAIKS_STUDIO_OPENAI_MODEL`; see [Studio models](model-configuration.md#studio-models).
    Other workflows use the runtime's provider settings. For Anthropic, install
    the checkout's extra with `python -m pip install -e ".[anthropic]"`, set
    `LLM_PRIMARY_API_TYPE=anthropic` and `LLM_PRIMARY_MODEL` to your intended
    model, and supply `ANTHROPIC_API_KEY`. `LLM_FALLBACK_ENABLED=false` keeps
    the configuration to that one model.

### App test image

Studio tests each generated app inside a local Docker image named by
`MOZAIKS_APP_RUNTIME_IMAGE_ID`. Without it, a build ends unverified and cannot
be exported or promoted. With Docker Desktop running, build the image from the
`mozaiks` folder and set its ID. The first build takes several minutes; later
builds reuse Docker's cache.

=== "Windows"

    ```powershell
    docker build --file infra/docker/Dockerfile.preview --tag mozaiks-sandbox:local .
    $env:MOZAIKS_APP_RUNTIME_IMAGE_ID = (docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)
    ```

=== "macOS / Linux"

    ```bash
    docker build --file infra/docker/Dockerfile.preview --tag mozaiks-sandbox:local .
    export MOZAIKS_APP_RUNTIME_IMAGE_ID="$(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)"
    ```

The value must be the full image ID, starting with `sha256:`; Studio ignores a
tag such as `mozaiks-sandbox:local`. Build the image again and reset the ID
after you update the checkout.

Run the remaining steps in this same terminal: these environment variables last
only for the current session. In a new terminal, set them again or configure the
workspace's `.env` privately (see [Coming back](#coming-back-to-an-existing-workspace)).

## 4. Create your workspace and open Studio

Start in your user folder, or another folder you can write to. Replace
`my-workspace` with your preferred workspace folder name:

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

The relative `--dir` path is created inside the terminal's current directory.
On Windows, do not create workspaces under `C:\Windows\System32` or
`C:\Program Files`; administrator access is not needed.

This scaffolds the workspace, starts the backend and frontend, and opens
Studio in your browser at `http://127.0.0.1:3000/apps`. While it runs,
`http://localhost:3000` reaches the same Studio. `quickstart` prints a warning
if your model key is missing and still opens Studio. It stops if MongoDB is not
reachable.

The workspace gets its own `.env` with local settings for this computer. Values
set in your terminal take precedence over it.

## 5. Build your first app

1. Click **Create App**, check the **AI model**, and choose
   **Build Something New** → **Start Build**.
2. Studio asks **What would you like to build?** This question uses no model
   call. Your answer starts the build's model calls, so describe who will use
   the app and what they should be able to do.
3. Follow the workflow — the AI guides you through the build steps. Approve
   each step or ask for changes.
4. Review the generated app: it is saved as a draft. Accept the draft once it
   passes its checks, then promote it to make it active.

A build can stop before it finishes, for example when your model quota runs out
or a check fails. In-progress builds stay in **Apps** so you can pick up where
you left off. A build that ran without the app test image from step 3 ends
unverified and cannot be exported or promoted. Deployment is a separate step
that this page does not cover.

To see what each agent contributes, which files come from templates and where
you review the result, read [How the Factory builds your app](getting-started/how-the-factory-builds-your-app.md).

This first build is your app's **Genesis Build**; after that, every change you
ask for is a **Refinement Run** against the app you already have. See
[Genesis Builds and Refinement Runs](getting-started/genesis-builds-and-refinement-runs.md).

### Coming back to an existing workspace

Open a new terminal, activate the checkout's environment, and reopen the same
workspace:

=== "Windows"

    ```powershell
    Set-Location $env:USERPROFILE
    .\mozaiks\.venv\Scripts\Activate.ps1
    docker start mozaiks-mongo   # bring MongoDB back up if your PC restarted
    python -m mozaiks studio --dir .\my-workspace --open
    ```

=== "macOS / Linux"

    ```bash
    cd "$HOME"
    source mozaiks/.venv/bin/activate
    docker start mozaiks-mongo   # bring MongoDB back up if your machine restarted
    python -m mozaiks studio --dir ./my-workspace --open
    ```

Use the same workspace path you chose in step 4. Before reopening, restore the
environment variables from step 3, including `MOZAIKS_APP_RUNTIME_IMAGE_ID`.
To avoid setting them in every terminal, add them to the workspace's `.env`
(for example `my-workspace\.env`) and keep that file private. The `docker start`
line is only for the container created in step 2.

## Code Context Infrastructure

Mozaiks installs Tree-sitter parser packages with the core framework package, so
no separate parser setup is required. It indexes app source into a
`SourceContextBundle`, `AppContextGraph`, and `AppIntelligenceSnapshot` after
generated artifacts, App Intelligence indexing, or existing-app discovery. This
is automatic and uses Tree-sitter-backed parsing where supported.

For local quickstarts, graph snapshots are stored with Mozaiks artifacts. For
team or production deployments with large repositories, plan to run FalkorDB as
the graph-query mirror for faster multi-hop queries and Studio visualization.
FalkorDB mirrors canonical AppContext and App Intelligence artifacts; it does
not replace them.

## Troubleshooting

??? "Access is denied / WinError 5"
    The workspace path points into a protected directory. Return to your user
    folder with `Set-Location $env:USERPROFILE`, then rerun step 4. Do not use
    administrator access to create a workspace inside Windows system folders.

??? "Setup complete, then Backend failed to start"
    The workspace was created successfully; this message concerns the server
    process. Keep the workspace. Read the backend error using
    [Local Setup's diagnostic steps](local-setup.md#backend-failed-to-start),
    fix that error, then reopen the same workspace with `studio --open`.

??? "MongoDB connection error"
    Make sure Docker is running and the MongoDB container is up:

    === "Windows"

        ```powershell
        docker start mozaiks-mongo
        ```

    === "macOS / Linux"

        ```bash
        docker start mozaiks-mongo
        ```

    If you used Atlas, double-check the connection string is correct and the
    cluster is reachable.

??? "`mozaiks` is not recognized"
    Use `python -m mozaiks` instead. The `mozaiks` shortcut requires your Python
    scripts directory to be on PATH, which some systems don't configure automatically.

??? "`No module named mozaiks`"
    The checkout's environment is not active in this terminal. From your user
    folder the same problem reads `'mozaiks' is a package and cannot be directly
    executed`. Activate the environment as shown in
    [Coming back](#coming-back-to-an-existing-workspace), then rerun the command.

??? "Builds fail or hang"
    Make sure the selected model’s provider key is set in the current shell
    session. You can open Studio without a key but builds will not run. If the
    provider refused a request because your quota ran out, wait for that
    project's model quota to reset before continuing the build.

??? "Build ends unverified or cannot be exported"
    Studio could not test the app in the app test image. Start Docker Desktop,
    then build the image and set `MOZAIKS_APP_RUNTIME_IMAGE_ID` as in
    [step 3](#app-test-image). A running Studio backend keeps the settings it
    started with, so end the backend process that the launcher reported
    (`Backend running (pid …)`) and reopen Studio from the terminal where you
    set the ID.

---

## What's Next

<div class="grid cards" markdown>

-   :material-lightbulb-outline: **Key Concepts**

    ---

    Workspaces, apps, modules, workflows — the full mental model in one page.

    [:octicons-arrow-right-24: Key Concepts](concepts.md)

-   :material-console: **CLI Reference**

    ---

    Every `mozaiks` command in one place.

    [:octicons-arrow-right-24: CLI Reference](cli-reference.md)

-   :material-view-dashboard: **Use Studio**

    ---

    Learn the workspace and app dashboard surfaces.

    [:octicons-arrow-right-24: Studio](studio/index.md)

-   :material-puzzle-outline: **Guides**

    ---

    Add modules, pages, workflows, integrations, and more.

    [:octicons-arrow-right-24: Guides](guides/index.md)

</div>

---

Contributing to Mozaiks or setting up from a repo checkout? See [Local Setup](local-setup.md).
