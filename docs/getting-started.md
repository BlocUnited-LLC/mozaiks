# Getting Started

## Prerequisites

- Python 3.11+
- Node.js 20.19+ or 22.12+, with npm (the Studio frontend builds with Vite 8,
  which requires Node.js `^20.19.0 || >=22.12.0`)
- Git. Clone the repository rather than downloading a ZIP: Studio reads the
  checkout's commit to test and export apps.
- Docker Desktop on Windows and macOS ([download here](https://www.docker.com/products/docker-desktop/)),
  or [Docker Engine](https://docs.docker.com/engine/install/) on Linux. Studio
  tests every app it builds in a local Docker image, so app builds need Docker
  running. Docker can also run the local MongoDB container below.
    - Studio reaches Docker only through its default endpoint
      (`/var/run/docker.sock` on macOS and Linux). On macOS, keep Docker
      Desktop's **Allow the default Docker socket to be used** setting on
      (Settings → Advanced). On Linux, add yourself to the `docker` group
      (`sudo usermod -aG docker "$USER"`, then sign out and back in) and run
      the Docker commands on this page without `sudo`. Colima, rootless Docker
      and other Docker contexts are not visible to Studio.
    - The image is built and tested on x86-64 (Intel or AMD) computers.
      Building it on an ARM64 computer, such as a Mac with Apple silicon, has
      not been verified.

Mozaiks installs Tree-sitter parser packages with the core framework package so
Studio can build source-backed App Intelligence for generated and existing
apps. No separate parser setup is required.

## 1. Install

Use a source checkout for the current Studio and Factory with Gemini.

```bash
git clone https://github.com/BlocUnited-LLC/mozaiks.git
cd mozaiks
```

The public [PyPI wheel](https://pypi.org/project/mozaiks/) is currently the older
0.2.0 release from October 2026 and predates the Gemini setup below: its builds
call OpenAI only, with `OPENAI_API_KEY`. Use
`python -m pip install 'mozaiks==0.2.0'` in a separate environment only if you
need that release. Until the next release, a source checkout also reports
version 0.2.0.

Follow [Local Setup’s editable install steps](local-setup.md#manual-editable-setup)
to create and activate a virtual environment and install the checkout, up to
and including `python -m pip install -e .`, then come back here; the rest of
that section is a different, script-based setup. Keep that environment active
for the remaining commands. In Windows PowerShell, if activating it says
running scripts is disabled on this system, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once (answer Y), then
activate again.

Then install the Studio frontend's packages. `npm ci` installs the locked
versions without changing the checkout's lock file; Studio lets you download
the apps you build only from an unchanged checkout:

```bash
npm --prefix web_shell ci
```

### Build the app test image

Studio tests every app it builds inside a local Docker image made from this
checkout. You can let the CLI build it when you start a new backend. Start
Docker Desktop, skip the manual build and the image ID assignment below,
and add `--build-validator` to the step 4 quickstart command. The CLI uses
the clean Git commit and checks the resulting image ID and revision. An
explicit `MOZAIKS_APP_RUNTIME_IMAGE_ID` takes precedence. An installed wheel
cannot build a source image.

If Studio is already running, it keeps its current settings. You can still
open saved work without the image. To prepare it for a new app, stop that
backend and run `python -m mozaiks studio --dir ./my-workspace --open --build-validator`.

To prepare the image manually instead, start Docker Desktop,
then build it from the `mozaiks` folder, with the environment from above still
active:

=== "Windows"

    ```powershell
    $rev = python -m mozaiksai.source_revision --clean-head --root .
    if ($rev) { cmd /d /c "git -c core.autocrlf=false -c core.eol=lf archive --format=tar $rev | docker build -t mozaiks-sandbox:local -f infra/docker/Dockerfile.preview --build-arg MOZAIKS_SOURCE_REVISION=$rev -" }
    ```

=== "macOS / Linux"

    ```bash
    rev="$(python -m mozaiksai.source_revision --clean-head --root .)" &&
    git -c core.autocrlf=false -c core.eol=lf archive --format=tar "$rev" | docker build -t mozaiks-sandbox:local -f infra/docker/Dockerfile.preview --build-arg MOZAIKS_SOURCE_REVISION="$rev" -
    ```

The first command stores the checkout's commit and prints nothing when it
succeeds; the image records that commit so that Studio can let you download the
apps it tests. If it prints an error instead, check that you are in the
`mozaiks` folder. An error that names files means a file in one of the Mozaiks
folders was changed or added (a stray `.DS_Store` counts): undo or remove it,
then run both commands again. On Windows, keep the second command on one line:
`cmd` carries the archive to Docker because a PowerShell pipe would corrupt it.
The first build takes several minutes.

If the image is missing or its revision differs from Studio's, a new local
app build from a fresh draft stops before generation. You can still reopen
saved work. Validation and export checks continue to apply.

After each `git pull`, stop Studio and run `python -m pip install -e .` and
`npm --prefix web_shell ci` again. Rebuild the image and update its ID in
step 3, or clear the old ID and restart with `--build-validator`.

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

!!! note "Prefer a hosted database?"
    Use [MongoDB Atlas](https://www.mongodb.com/atlas) (free tier, cloud-hosted,
    nothing to install) instead of this container. Set `MONGO_URI` to your Atlas
    connection string in step 3. Docker is still needed to test the apps you build.

## 3. Set environment variables

If you plan to use `--build-validator`, skip the last line in your block.

=== "Windows"

    ```powershell
    $env:MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
    $env:GEMINI_API_KEY="your-gemini-api-key"
    $env:MOZAIKS_APP_RUNTIME_IMAGE_ID=(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)
    ```

=== "macOS / Linux"

    ```bash
    export MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
    export GEMINI_API_KEY="your-gemini-api-key"
    export MOZAIKS_APP_RUNTIME_IMAGE_ID="$(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)"
    ```

Replace `your-gemini-api-key` with your own key and keep the quotes. PowerShell tries to run
an unquoted key as a command, producing "not recognized". Do not share your key
in terminal transcripts or screenshots. The last line gives Studio the full ID
(`sha256:...`) of the image you built in step 1; a tag such as
`mozaiks-sandbox:local` is not accepted. Check it: `$env:MOZAIKS_APP_RUNTIME_IMAGE_ID`
in PowerShell, or `echo "$MOZAIKS_APP_RUNTIME_IMAGE_ID"` in bash or zsh, prints
`sha256:` followed by 64 characters. Studio reads these values when it starts.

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
    [Studio models](model-configuration.md#studio-models). App builds in Studio
    use Gemini or OpenAI, so set `GEMINI_API_KEY` or `OPENAI_API_KEY`. The Ask
    assistant and other workflow chats use the runtime's provider settings,
    which default to Google; to run them on OpenAI or Anthropic, see
    [Workflow and general assistant requests](model-configuration.md#workflow-and-general-assistant-requests).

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
`http://localhost:3000` reaches the same Studio. Both servers keep running in
the background after the command finishes, even if you close the terminal.
Keep Docker running while Studio builds apps.

## 5. Build your first app

1. Click **Create App**
2. On **Choose Your App Journey**, check the **AI model**, then choose
   **Build Something New** → **Start Build**
3. Describe what you want to build in the chat
4. Follow the workflow — the AI guides you through the build steps
5. Review the generated app. Once its checks pass, Studio saves it as a draft.
   Accept the draft when it's right, then activate it to make it the active
   version in your workspace

Look under **My Apps** for unfinished builds. If a first build started before
an upgrade and Studio cannot verify its original inputs, start again from
**Create App**.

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

Graph snapshots are stored with your Mozaiks build artifacts, so no separate
graph database is needed.

!!! tip "Coming back to an existing workspace"

    === "Windows"

        ```powershell
        & "$env:USERPROFILE\mozaiks\.venv\Scripts\Activate.ps1"   # the environment from step 1
        docker start mozaiks-mongo   # bring MongoDB back up if your PC restarted
        $env:MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
        $env:GEMINI_API_KEY="your-gemini-api-key"
        $env:MOZAIKS_APP_RUNTIME_IMAGE_ID=(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)
        Set-Location $env:USERPROFILE
        python -m mozaiks studio --dir .\my-workspace --open
        ```

    === "macOS / Linux"

        ```bash
        source "$HOME/mozaiks/.venv/bin/activate"   # the environment from step 1
        docker start mozaiks-mongo   # bring MongoDB back up if your machine restarted
        export MONGO_URI="mongodb://127.0.0.1:27017/mozaiks"
        export GEMINI_API_KEY="your-gemini-api-key"
        export MOZAIKS_APP_RUNTIME_IMAGE_ID="$(docker image inspect --format '{{.Id}}' mozaiks-sandbox:local)"
        cd "$HOME"
        python -m mozaiks studio --dir ./my-workspace --open
        ```

    Make sure Docker is running first (start Docker Desktop on Windows and
    macOS). Adjust the first line if you cloned `mozaiks`
    somewhere other than your user folder, set the same values as in step 3,
    and use the same workspace path you chose in step 4. The `docker start`
    line is only for the container created in step 2. If Studio is still
    running from before, new values apply only after you restart it (see
    Troubleshooting).

## Troubleshooting

??? "Access is denied / WinError 5"
    The workspace path points into a protected directory. Return to your user
    folder with `Set-Location $env:USERPROFILE`, then rerun step 4. Do not use
    administrator access to create a workspace inside Windows system folders.

??? "Setup complete, then the backend or frontend did not start"
    The workspace was created successfully; the message concerns a server
    process. Keep the workspace. For "Backend failed to start" or "Backend did
    not become healthy", read the backend error using
    [Local Setup's diagnostic steps](local-setup.md#backend-failed-to-start).
    For a frontend error, read `logs/studio-frontend.log` in the workspace;
    "npm is required" means Node.js is not installed or not on PATH. Fix the
    error, then reopen the same workspace with `studio --open`.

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
    Studio reads the provider key when its backend starts, from the shell or the
    workspace's `.env`. You can open Studio without a key but builds will not run.
    If you set the key after Studio started, restart Studio as shown below.

??? "A new build requires a local app test image matching Studio"
    Studio stopped before generation. There is no failed workflow to retry.
    Start Docker and stop the running Studio backend as shown below. An explicit
    `MOZAIKS_APP_RUNTIME_IMAGE_ID` takes precedence over `--build-validator`.
    Set it to the ID of the [matching image](#build-the-app-test-image) or clear
    the stale setting and run
    `python -m mozaiks studio --dir ./my-workspace --open --build-validator`
    from a clean source checkout. Use your existing workspace path. In **My Apps**,
    open your original draft and choose **Project** → **Start build**.

??? "The app build is unverified"
    If the workflow reached validation but Docker or the matching image was
    unavailable, fix the image setting and restart Studio as described above.
    When the chat shows **Workflow failed**, choose **Retry failed workflow**
    if Studio can verify the original build inputs. If a first build saved
    before the upgrade lacks the record linking those inputs to that build,
    start again from **Create App**.

??? "Restart Studio after changing a setting"
    Studio's servers keep running in the background, and `studio --open` reuses
    whatever already answers on its ports, so a new key, image ID or `.env` value
    applies only after you stop them. Mozaiks has no stop command. Stop the
    processes listening on ports 8000 and 3000 (or the ports you chose), then
    reopen the workspace as in the tip above:

    === "Windows"

        ```powershell
        Get-NetTCPConnection -State Listen -LocalPort 8000,3000 -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique | ForEach-Object { Stop-Process -Id $_ -Force }
        ```

    === "macOS / Linux"

        ```bash
        kill $(lsof -ti tcp:8000 -sTCP:LISTEN) $(lsof -ti tcp:3000 -sTCP:LISTEN)
        ```

    If nothing is running, `kill` reports missing arguments; that is fine. On
    Linux without `lsof`, use `fuser -k 8000/tcp 3000/tcp`.

??? "Studio says an app is not found, or denies access"
    See [Studio shows 404 or access errors](local-setup.md#studio-shows-404-or-access-errors).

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
