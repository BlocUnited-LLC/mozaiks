# OSS Infra And Generated App Deployment

## Purpose

This document explains three different things that are easy to conflate:

1. the repo-local `infra/` directory in this OSS repo
2. the first-party `factory_app/` builder/reference workspace shipped with Mozaiks
3. the deployment artifacts that AppGenerator can emit for future generated apps

The goal is to make the current implemented boundary explicit for OSS users and
contributors.

## Current Source Of Truth

Current implemented behavior is anchored in these files:

- `.dockerignore`
- `infra/compose/docker-compose.yml`
- `infra/compose/docker-compose.prod.yml`
- `infra/docker/Dockerfile`
- `infra/helm/mozaiks/`
- `.github/workflows/ci.yml` (`infra-build` job)
- `mozaiksai/hosts/bootstrap.py`
- `mozaiksai/hosts/runtime.py` (health/readiness/liveness routes)
- `mozaiks_cli/commands/serve.py`
- `factory_app/workflows/AppGenerator/tools/generate_and_download.py`
- `factory_app/workflows/AppGenerator/tools/deployment_contract.py`
- `factory_app/workflows/AppGenerator/tools/app_validation.py`
- `docs/architecture/deployment/generated-app-deployment-contract.md`

When docs and implementation differ, follow those files and the related tests.

## What `infra/` Is Today

`infra/` is **repo-local operational scaffolding for this OSS repository**.

It currently holds:

- local and repo-hosted Docker Compose files
- the repo Docker image definition
- the repo Helm chart
- Keycloak export/import helpers
- Grafana dashboard templates

This directory is for operating **Mozaiks itself**, especially the first-party
Studio/builder stack that lives in this repo.

It is **not** the canonical source for generated customer-app deployment.

## What `factory_app/` Is In This Story

`factory_app/` is the first-party builder/reference workspace that dogfoods the
same app workspace contract external users and hosted products consume.

It has two separate roles:

1. `factory_app/app/` — first-party Studio app bundle
2. `factory_app/workflows/` — shared builder workflows

Current repo-local infra uses those assets directly.

Examples from the current implementation:

- Local Docker Compose mounts Keycloak realm and theme assets from
  `factory_app/app/brand/`; production Compose requires a separate
  operator-owned realm import and retains only the theme mount
- Studio host bootstrap falls back to `factory_app/app/` when no external app
  workspace is supplied
- Studio host bootstrap prefers `factory_app/workflows/` as the workflow root

That means the repo infra is currently oriented around the **first-party Studio
stack**, not around a generated app bundle.

## What Generated Apps Get Today

Generated apps can receive **provider-neutral deployment artifacts at the app
bundle root**.

Current artifact family:

- `Dockerfile`
- `docker-compose.yml`
- `.env.example`
- `.env.staging.example`
- `.env.production.example`
- `deployment.manifest.json`
- `.github/workflows/readiness.yml`
- `.github/workflows/deploy.yml`

Those files are emitted by the AppGenerator deployment contract renderer during
download/export.

They are:

- deterministic
- names-only for env and secret contracts
- provider-neutral
- app-bundle-root outputs, not `app/services/` files

They are **not** currently the same thing as this repo's `infra/` directory.

### The runtime a generated app installs

The generated `requirements.txt` starts with the exact Mozaiks commit that built
the app and that its checks ran on:
`mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/<commit>.zip`.
`provenance.yaml` records the same commit under `runtime`, and the generated
`Dockerfile` installs it with the app's other requirements. The line is code
owned: any Mozaiks line an agent or a compilation plan wrote is replaced, and
extras that line asked for, such as `[azure]`, stay on the pin. Every other
line must install a package by name from the Python Package Index; a link, a
local path or archive, an editable install or an index option is refused at
export. A line naming a package that is part of Mozaiks itself, such as
`mozaiksai`, `mozaiks-cli` or `logs`, is dropped when the build writes the
file and refused at export, because pip lets one package overwrite another's
files. This rule limits where the app's packages come from; it does not
guarantee that nothing else touches Mozaiks files: a package from the index
can still write into them, and the app's own code can change Mozaiks once it
is imported.

Studio takes the commit from the running Mozaiks, in this order:

1. the installed package's verified revision record (written by `setup.py`, or
   by the repo image's `MOZAIKS_SOURCE_REVISION` build argument), or the
   archive URL pip recorded when Mozaiks itself was installed from such a pin.
   The two must agree when both exist, and every installed file (Python
   sources, Factory workflow and build-context YAML, pack templates, the web
   shell and chat UI sources) must match the hash the package recorded for
   it, with no unlisted file in an installed package. Only these exact
   locations are exempt: the web shell's `package-lock.json` and
   `node_modules/`, which the Studio launcher's `npm install` writes, run logs
   (`logs/logs/`), agent outputs (`logs/agent_outputs/`) and `.pyc` files in
   `__pycache__` folders (`INSTALLED_MUTABLE_FILES` and
   `INSTALLED_MUTABLE_DIRS` in `mozaiksai/source_revision.py`). A folder
   named like a checkout output, such as `build` or `dist`, is ordinary
   content inside an installed package;
2. the `HEAD` of the Git checkout it runs from, when no packaged file
   (`mozaiksai`, `mozaiks`, `mozaiks_cli`, `factory_app`, `logs`, `web_shell`,
   `chat-ui`, `pyproject.toml`, `setup.py`, `MANIFEST.in` and the pricing
   catalog) has an uncommitted change, a change hidden from `git status`
   (assume-unchanged or skip-worktree) or an ignored file that is not a known
   output such as a cache, `node_modules`, a build tree, a log or a local
   `.env` file. Git runs without replacement objects and without the caller's
   `GIT_*` variables. Changes outside those paths, and in the paths
   `MANIFEST.in` prunes from every package (the web shell's Playwright tests
   and reports), do not count.

The app's checks run only in the app test image named by
`MOZAIKS_APP_RUNTIME_IMAGE_ID`. That image records the commit it was built from
in its `org.mozaiks.source-revision` label, and a build is pinned only when the
label equals Studio's commit; otherwise it is refused as
`RUNTIME_REVISION_MISMATCH` (with its own message when no app test image was
set up at all). `scripts/run-studio.ps1` writes the label when the checkout is
clean, after the same check Studio applies
(`python -m mozaiksai.source_revision --clean-head`), and then builds the
image from that commit's files (`git archive`), so the label describes exactly
what the image holds; it builds the working files unlabelled otherwise. A
manual build passes the commit as the `MOZAIKS_SOURCE_REVISION` build argument,
as [Local Docker setup](../builder/app-validation-sandboxes.md#local-docker-setup)
shows. The pin record names the image ID whose label matched.

Studio records the commit when it starts. A build still completes when no
commit can be established, but its bundle carries no Mozaiks line and its
`requirements.txt` starts with a comment naming the refusal; the App Workbench
says at once that it cannot be downloaded. Studio's Launch page and downloads,
the GitHub export and `mozaiks export` refuse it with a named reason:
`RUNTIME_REVISION_UNKNOWN`, `RUNTIME_REVISION_DIRTY` (including a checkout that
changed after Studio started), `RUNTIME_REVISION_MISMATCH`, and, at export
time, `RUNTIME_REVISION_UNPUBLISHED` when the commit is not on the `main`
branch of the Mozaiks repository on GitHub, or `RUNTIME_REVISION_UNVERIFIED`
when GitHub cannot be reached or answers with an error. GitHub serves any
commit of the repository's fork network through the archive URL, so that
check reads the head commit of the `main` branch from GitHub's branches API
(which names only a branch, never a tag called `main`) and asks the comparison
API whether the pinned commit is that head or behind it; a commit only on
another branch or in a fork is refused. The repository merges with squash
commits, so a refused commit does not reach `main` by merging: build the app
again from a Studio on `main`, or vendor the runtime. The check is two
read-only, unauthenticated requests per commit while Studio runs; a commit on
`main` is remembered, and a refusal is repeated for a minute without asking
again. A build itself makes no such
request.

`mozaiks export --vendor-runtime` is the one alternative: it builds the recorded
commit into a wheel from a local checkout and ships it as
`vendor/mozaiks-*.whl` (`runtime.source: vendored`).

Previews and validation sandboxes already run the Mozaiks runtime, so they do
not install the runtime line. A preview replaces it with the bare name and its
extras, such as `mozaiks[azure]`: under the preview image's own version
constraints pip keeps the installed runtime and installs only the packages
those extras declare.

## What Generated Apps Do Not Inherit From `infra/`

Generated apps do **not** automatically inherit the repo-local:

- Helm chart under `infra/helm/mozaiks/`
- Keycloak realm export flow under `infra/keycloak/`
- repo-local compose stack under `infra/compose/`

That separation is intentional.

The generated-app deployment contract answers:

> how does this app run, what files describe that, and what handoff metadata is
> needed?

It does **not** answer:

> which cloud/provider should host it, which platform owns deployment state,
> who injects secrets, or which product-specific adapters mutate infrastructure?

## How An OSS User Should Use This Today

### Path 1: Work On Mozaiks Itself

If you are changing Mozaiks OSS, Studio, the builder workflows, shell behavior,
or repo-local auth/dev infrastructure:

- use the repo-local Studio/dev path
- treat `factory_app/app/` as the active first-party app bundle
- treat `factory_app/workflows/` as the shared builder workflow root
- use the repo-local scripts and local setup guidance for backend/frontend/dev
  startup

This is the path described in `docs/local-setup.md`.

In this mode, `infra/` is part of the OSS contributor experience.

### Path 2: Create Or Run An App Workspace

If you want to create or run an app built with Mozaiks:

- scaffold or generate an app workspace
- serve that workspace through `mozaiks serve <workspace> --host platform`
- treat app-root deployment artifacts as the deployment handoff for that app

In this mode, the app workspace owns:

- `app/`
- `workflows/`
- optional app-root deployment artifacts

In this mode, the repo's `infra/` directory is **reference infrastructure for
the OSS repo**, not the app's deployment system.

## Current State Vs Target State

### Current

Current implemented behavior:

- repo infra operates the first-party Studio/builder stack
- generated apps may emit provider-neutral deployment artifacts when requested
- production-oriented generated app flows use `deployment_profile=production_container`
  to force the root Dockerfile/env examples/manifest/readiness handoff
- non-production preview/export flows may still opt in to deployment artifacts
  explicitly
- provider-specific execution remains outside the generated app bundle

### Target

Canonical target behavior:

- `infra/` remains repo-local OSS operational scaffolding
- generated apps always have a clear app-root deployment handoff when the build
  profile is production-oriented
- hosted or operator layers consume `deployment.manifest.json` and perform real
  deployment execution outside the generated bundle
- provider-specific policy, secret delivery, rollout state, and deployment
  records live outside the generated app workspace

## Current Gaps Before This Is Production-Ready

The current docs should not present repo infra as production-ready for public
consumption yet.

Resolved in this pass:

1. `infra/docker/Dockerfile` no longer references removed root files
   (the removed root launcher and stale workspace paths). It installs the
   real `mozaiks` package from `pyproject.toml` and serves `factory_app/`
   through `mozaiks serve . --host studio --listen 0.0.0.0` (`mozaiks serve`
   binds `127.0.0.1` unless a container passes `--listen`). With no auth
   configuration at all the host refuses to start. With authentication off,
   `AUTH_ANON_ACCESS` decides whom it serves: `local` (the default) gives
   development access to requests from this machine only and is refused on a
   non-loopback `--listen`; `open` gives every client that can connect
   development access and prints a warning; `public` serves every client as
   an anonymous visitor without development access. Generated public apps
   declare only `AUTH_ANON_ACCESS=public` in their image (Dockerfile `ENV`,
   `.env*.example`, manifest `auth.runtime_env`), so an operator who adds
   identity-provider settings turns authentication on.
2. `infra/helm/mozaiks/values.yaml` liveness probe now targets the route that
   actually exists (`/api/health/live`), not `/api/health/liveness`.
3. `infra/compose/docker-compose.yml`'s dev `app` service no longer runs a
   removed-launcher command with no matching dependency; it runs
   `mozaiks serve . --host studio --listen 0.0.0.0 --reload` against the
   bind-mounted repo.
4. CI now has an `infra-build` job (`.github/workflows/ci.yml`) that builds
   `infra/docker/Dockerfile`, smoke-runs the image against a real MongoDB
   until `/api/health` reports healthy, and lints/renders the Helm chart with
   a regression check on the probe paths.
5. CI now runs the `scripts/production_readiness_gate.py` source hygiene scan
   on every PR/push instead of only on demand.

Still open:

1. production-oriented AppGenerator paths must consistently carry
   `deployment_profile=production_container` so the root deployment handoff is
   deterministic
2. the generated-app deployment contract exists, but provider-specific
   execution is intentionally outside this OSS bundle — a hosted or self-host
   operator layer that turns `deployment.manifest.json` into a real deployment
   still needs to be built outside this repo
3. `infra/` covers Docker Compose, Docker, and Helm for the repo host; it does
   not yet cover TLS/ingress hardening, session affinity, or a documented
   backup/restore drill run against the current Helm chart

Those are current implementation and build-process gaps, not reasons to blur the
ownership boundary.

## Decision Rule For Contributors

When deciding where a deployment-related change belongs:

- change `infra/` when the change is about operating this OSS repo's first-party
  Studio/builder stack
- change AppGenerator deployment contract files when the change is about what a
  generated app exports at its bundle root
- change hosted/operator adapters outside this layer when the change is about
  provider-specific deployment execution or platform-owned deployment records

Do not copy repo-local infrastructure mechanics into generated app bundles just
because both are deployment-related.

## Practical Summary

For an OSS user, the simplest mental model is:

- `infra/` helps run **this repo**
- `factory_app/` is the **first-party builder/reference workspace** inside this
  repo
- AppGenerator deployment artifacts help describe how a **future generated app**
  runs
- a hosted product or self-host operator still needs a separate layer that turns
  that contract into real deployment execution
