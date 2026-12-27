# Getting Started

## Prerequisites

- Python 3.11+
- Node.js 20.19+ or 22.12+ (required by the Vite 8 frontend toolchain)
- Docker Desktop — [download here](https://www.docker.com/products/docker-desktop/) if you use the local MongoDB container below; optional with an existing MongoDB server

Mozaiks installs Tree-sitter parser packages with the core framework package so
Studio can build source-backed App Intelligence for generated and existing
apps. No separate parser setup is required.

## 1. Install

Use a source checkout for the current Studio and Factory with Gemini.

```bash
git clone https://github.com/BlocUnited-LLC/mozaiks.git
cd mozaiks
```

Follow [Local Setup’s editable install steps](local-setup.md#manual-editable-setup)
to create and activate a virtual environment and install the checkout. Keep that
environment active for the remaining commands.

The public [PyPI wheel](https://pypi.org/project/mozaiks/) is currently the older
0.2.0 release from October 2026 and predates the Gemini setup below. Use
`python -m pip install 'mozaiks==0.2.0'` in a separate environment only if you
need that release.

## 2. Start MongoDB

Mozaiks requires a database to store your apps, build history, and workspace
state. The easiest way to start one is via Docker:

Start Docker Desktop before running the command below. Skip this step if you
already have a reachable MongoDB server. Setting `MONGO_URI` in step 3 only
selects the database; it does not start one.

!!! note "Local development only"
    This MongoDB container runs without authentication. Use it on a trusted
    computer and keep the port bound to `127.0.0.1`. On Linux, use
    [Docker Engine 28.0 or later](https://docs.docker.com/engine/network/port-publishing/).
    On older versions, other machines on the same network may still reach the port.

=== "Windows"

    ```powershell
    docker run -d --name mozaiks-mongo -p 127.0.0.1:27017:27017 mongo:7
    ```

=== "macOS / Linux"

    ```bash
    docker run -d --name mozaiks-mongo -p 127.0.0.1:27017:27017 mongo:7
    ```

!!! note "Don't want Docker?"
    Use [MongoDB Atlas](https://www.mongodb.com/atlas) (free tier, cloud-hosted,
    nothing to install). Set `MONGO_URI` to your Atlas connection string in step 3.

## 3. Set environment variables

=== "Windows"

    ```powershell
    $env:MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
    $env:GEMINI_API_KEY="your-gemini-api-key"
    ```

=== "macOS / Linux"

    ```bash
    export MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
    export GEMINI_API_KEY="your-gemini-api-key"
    ```

Replace `your-gemini-api-key` with your own key and keep the quotes. PowerShell tries to run
an unquoted key as a command, producing "not recognized". Do not share your key
in terminal transcripts or screenshots.

Run the remaining steps in this same terminal: these environment variables last
only for the current session. In a new terminal, set them again or configure the
workspace's `.env` privately.

!!! note "LLM provider"
    Studio defaults to **Gemini 3.8 Flash** when Gemini is available. Try supported
    calls with a [Google AI Studio Free Tier key](https://aistudio.google.com/api-keys).
    A full build may exceed your project's model quota. Use a paid project only if
    you accept its charges. See [model configuration and measured build usage](model-configuration.md#local-oss-setup).
    If only OpenAI is configured, Studio offers OpenAI, which defaults to `gpt-6-luna`.
    Change the model behind each choice with
    `MOZAIKS_STUDIO_GEMINI_MODEL` or `MOZAIKS_STUDIO_OPENAI_MODEL`; see
    [Studio models](model-configuration.md#studio-models). Other workflows use
    the runtime's provider settings. To choose another provider, install its
    optional package (`mozaiks[anthropic]` or `mozaiks[gemini]`), set
    `LLM_PRIMARY_API_TYPE=anthropic` or `google`, set `LLM_PRIMARY_MODEL` to
    your intended model, and supply `ANTHROPIC_API_KEY` or `GEMINI_API_KEY`.
    `LLM_FALLBACK_ENABLED=false` keeps the configuration to that one model.

    Using Atlas? Replace `MONGO_URI` with your Atlas connection string.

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
`http://localhost:3000` reaches the same Studio.

## 5. Build your first app

1. Click **Create App**
2. Describe what you want to build in the chat
3. Follow the workflow — the AI guides you through the build steps
4. Review the generated app: it is saved as a draft. Accept the draft when
   it's right, then promote it to make it active

In-progress builds stay in **Apps** so you can always pick up where you left off.

To see what each agent contributes, which files come from templates and where
you review the result, read [How the Factory builds your app](getting-started/how-the-factory-builds-your-app.md).

This first build is your app's **Genesis Build**; after that, every change you
ask for is a **Refinement Run** against the app you already have. See
[Genesis Builds and Refinement Runs](getting-started/genesis-builds-and-refinement-runs.md).

## Code Context Infrastructure

Mozaiks indexes app source into a `SourceContextBundle`, `AppContextGraph`, and
`AppIntelligenceSnapshot` after generated artifacts, App Intelligence indexing,
or existing-app discovery. This is automatic and uses Tree-sitter-backed parsing
where supported.

For local quickstarts, graph snapshots are stored with Mozaiks artifacts. For
team or production deployments with large repositories, plan to run FalkorDB as
the graph-query mirror for faster multi-hop queries and Studio visualization.
FalkorDB mirrors canonical AppContext and App Intelligence artifacts; it does
not replace them.

!!! tip "Coming back to an existing workspace"

    === "Windows"

        ```powershell
        Set-Location $env:USERPROFILE
        docker start mozaiks-mongo   # bring MongoDB back up if your PC restarted
        python -m mozaiks studio --dir .\my-workspace --open
        ```

    === "macOS / Linux"

        ```bash
        cd "$HOME"
        docker start mozaiks-mongo   # bring MongoDB back up if your machine restarted
        python -m mozaiks studio --dir ./my-workspace --open
        ```

    Use the same workspace path you chose in step 4 and restore the environment
    variables from step 3 if this is a new terminal. The `docker start` line is
    only for the container created in step 2.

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

??? "Builds fail or hang"
    Make sure the selected model’s provider key is set in the current shell
    session. You can open Studio without a key but builds will not run.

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
