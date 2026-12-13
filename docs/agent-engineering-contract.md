# Mozaiks Agent Engineering Contract

Canonical engineering rules shared by every coding agent working in this repository,
regardless of which agent or model is running.

`AGENTS.md` (Codex entry point) and `CLAUDE.md` (Claude Code entry point) both point
here. Agent-specific execution guidance stays in those files; the architectural rules
below live here once, so the two entry points cannot drift apart and hand different
rules to different agents.

Changing a rule here changes it for every agent. Do not copy a rule from this file back
into an entry point.

## Working Path Constraint

**Always work on `C:\Repos\BlocUnitedRepo\mozaiks` (this repo) and `C:\Repos\BlocUnitedRepo\mozaiks-app`.**
Never read from or write to OneDrive paths (`C:\Users\...\OneDrive\...`). Those are stale copies, not the working repos.

## Worktree Lifecycle And Cleanup

Worktrees are disposable task workspaces, not additional sources of truth. The
merged `origin/main` branch is the coordination baseline for agents and for
cross-repository dependency updates.

- Create one worktree per task from fresh `origin/main`.
- Do not reuse an old worktree for a new task or branch from another open PR.
- After a PR merges, preserve the worktree until any unpushed work is checked;
  then remove it and prune its local branch when it is no longer needed.
- Treat dirty worktrees, branches with unpushed commits, and detached snapshots
  as `keep` until explicitly reviewed.
- A deleted remote branch (`origin/<branch>: gone`) is only a cleanup
  candidate. It is not proof that local files are disposable.
- Run `scripts/prune_agent_worktrees.py` without `--apply` first. The script
  must remain report-only by default; use `--apply` only after reviewing its
  complete plan.
- Never use `git reset --hard`, `git clean -fd`, or broad recursive deletion
  as an agent cleanup shortcut.

The cleanup script is deliberately conservative: it removes only clean
worktrees whose branch is provably merged into `origin/main` or identified as
the head of a merged PR. It keeps anything whose state cannot be established.
A worktree whose branch has no commits of its own is kept unless it was a
merged PR's head, because it cannot be told apart from a task just started in
another session. The main working tree is never a candidate.

## Pull Request Description Hygiene

Pull request bodies are Markdown and must be sent to GitHub with actual line
breaks. Do not pass escaped `\\n` sequences as a shell string; GitHub will
render them literally. Prefer `gh pr create --body-file <file>` with a
temporary, reviewed Markdown file, or use a shell-native literal here-string
when creating or editing a PR. Preserve Markdown backticks and headings
through the shell boundary, then inspect the rendered body with `gh pr view`.

**Read [ARCHITECTURE.md](../ARCHITECTURE.md) first.** That file is the source of truth for how the system works.

## Pull Request Volume, Review, And CI Cost

Open pull requests are shared coordination state. A long list hides what is
ready, and every push re-runs CI. Keep the list short and every entry live.

- **One pull request per finished piece of work.** Claim a task with one draft
  pull request, then keep intermediate steps as commits on that branch. Do not
  open a stack of drafts for the steps of one task. Run `gh pr ready <n>` once
  the work is complete and locally verified; a draft cannot merge.
- **Close a pull request the day the carrier that contains its change merges.**
  Comment with the carrier's pull request number and merge SHA. The closed pull
  request keeps its commits (`refs/pull/<n>/head`) even after its branch is
  cleaned up. An open duplicate only misleads the next agent.
- **Do not rebase just to stay current.** Rebase or update a branch only when it
  is next to merge or a conflict blocks review. Main requires branches to be up
  to date, so the order is: update the branch, wait for green CI, then have
  that exact head reviewed and merged. If a clean update from main is needed
  after a review, the reviewer re-confirms with `git range-diff` that the pull
  request's own commits are unchanged and clears the new SHA.
- **Keep expensive optional checks scoped.** Emulator, native-acceptance,
  visual-regression, and paid-provider jobs run only when their relevant paths
  change or on explicit request. A required check must still report a status
  on every pull request: skip work inside the job rather than with a
  workflow-level path filter, which leaves a required check pending forever.
- **Nothing merges without an independent review of the exact head.** The
  reviewer records the cleared head SHA in a pull request comment; the merge
  is bound to exactly that SHA with `--match-head-commit`. Do not arm
  auto-merge, on any pull request. In this repository the required review
  cannot be satisfied by the single collaborator every agent pushes as, so an
  armed auto-merge fires only when the review gate is lowered, which is how an
  unrelated pull request merged unreviewed (see Repository Settings And Merge
  Authority). For a pull request pushed by the agents' account, report the
  reviewed head SHA and let the maintainer merge it. Pull requests from other
  authors, such as Dependabot, follow the fast path in
  `.claude/rules/pr-merge-policy.md`.
- **Match review depth to risk.** A change to money movement, sign-in or
  authorization, separation between apps, tenants or users, persistence
  formats or migrations, or release and supply chain is reviewed until the
  reviewer clears the exact head, however many rounds that takes. Any other
  change gets one review round, and the review request states the bar: which
  findings block (normally P1 and P2) and which edge cases the change
  deliberately accepts. A blocking finding is fixed and the fix re-confirmed.
  Findings below the bar are recorded on the pull request and do not start
  another round.

## Current Priority: Reliable App Generation

Set by the maintainer on 2026-12-09 for `mozaiks` and `mozaiks-app`, until it
lifts.

Turning an idea into a working app is the product. Live builds are measured on
[issue #1198](https://github.com/BlocUnited-LLC/mozaiks/issues/1198) with three
reference ideas: a tool-lending library, a volunteer shift board and a
maintenance request tracker. Until those builds succeed reliably, agent work
must do one of these:

- raise the build success rate: fix a defect a live build surfaced, or add
  what a build needs to succeed;
- measure it: run live builds and record the results on #1198;
- fix a security defect or a broken required check on `main`;
- do something the maintainer asked for by name.

Other new product surface waits. Do not start it and do not open a pull
request for it; describe it on an issue instead. An open pull request for such
work is not updated or merged until this lifts. If it will wait long, close it
with a comment saying to reopen it after this priority lifts.

This lifts when 9 of the last 10 live builds of the reference ideas from
`main` recorded on #1198 are validated, or when the maintainer lifts it.

## Host and Interface Boundaries

This repo uses layered FastAPI hosts as the canonical OSS server composition:
- `mozaiksai.hosts.runtime`
- `mozaiksai.hosts.platform`
- `mozaiksai.hosts.studio`

`mozaiksai.hosts.runtime` is the execution substrate. `mozaiksai.hosts.platform`
is the headless app host and the default `mozaiks serve` target.
`mozaiksai.hosts.studio` is the Studio management interface host, selected with
`--host studio`. Studio is the shared management layer, available in both local
and hosted deployments. Hosted product repos compose their own app-local hosts
on top of Studio; this OSS repo does not own a hosted-product FastAPI host.

**CLI and Studio are parallel interfaces**, not a superset chain. CLI owns developer tooling (filesystem, scaffolding, process management). Studio owns the management interface (workspace status, build lifecycle, artifacts, run history, config). Do not conflate them.

Profile stays person-scoped. Studio / Workspace Shell is the org/workspace home base. App shells remain separate and brandable per app; do not collapse org management into `/me`.

**`mozaiks gen` is a developer convenience**, not the canonical build lifecycle. Do not expand CLI commands to duplicate Studio surfaces (artifact review, diff, run history, promotion, build state). Those belong in Studio. The CLI hands off to Studio — it does not grow a parallel project-management surface.

The current repo layout is transitional. The canonical target architecture is
documented in
[Distribution and Workspace Model](architecture/foundations/distribution-and-workspace-model.md).
Do not reintroduce a hybrid root that mixes the starter app bundle with shared
factory workflows.

## ADR Authoring Context

For an ADR that changes or extends app generation, semantic authority,
compilation/materialization, or refinement, review
[issue #411](https://github.com/BlocUnited-LLC/mozaiks/issues/411) and state
explicitly whether the ADR adopts, modifies, rejects, or defers that direction.

Issue #411 is a design prompt, not architecture authority. Current source and
Accepted ADRs remain authoritative. Any ADR using the issue must verify its
claims against the repository and must not make a typed decision ledger a
second authority for application meaning.

## AG2 Ownership Boundary

Mozaiks uses AG2 as the long-term backbone for agentic execution. Do not build
a parallel agent framework in this repo when AG2 already owns the concept or is
the right upstream home for it. See
[AG2 Ownership Boundary](architecture/workflows/ag2-ownership-boundary.md)
for the durable architecture contract and upgrade watchpoints.

AG2 should own:

- agent primitives, model calls, tools, middleware, and task execution
- multi-agent network mechanics, Hub/AgentClient behavior, channels, adapters,
  and workflow state progression
- task delegation, task lifecycle observation, event mirroring, and generic
  agent runtime observability

Mozaiks should own:

- declarative workflow contracts and strict structured-output validation
- canonical generated app, workflow, module, page, persistence, and secret
  artifact shapes
- app/runtime persistence, transport integration, tenant/session boundaries,
  Studio/platform lifecycle, and artifact promotion
- deterministic factory refinement policy and decomposition contracts that
  define what work must be executed by AG2 agents

When a needed capability is missing from AG2, inspect AG2's current docs, APIs,
and source direction before adding runtime code here. Keep Mozaiks custom logic
as a small adapter or contract layer around AG2 — preferably behind
`mozaiksai.core.adapters` or a similarly narrow boundary, document the divergence, and
track it as an AG2 compatibility watchpoint. If the missing capability is
generic agent orchestration rather than Mozaiks-specific contract enforcement,
prefer communicating the need upstream to the AG2 team instead of growing a
permanent Mozaiks substitute.

Do not introduce Mozaiks-owned replacements for AG2 Hub, AgentClient, network
adapters, task streams, task observation, delegation engines, or generic
agent scheduling unless there is no viable AG2-aligned implementation path and
the boundary is documented before or with the code change.

## Release Hold

Do **not** publish this repo yet.

- Do not create or push `v*` Git tags (`v0.1.0`, `v1.0.0`, any of them).
- Do not trigger `.github/workflows/release.yml`.
- Do not publish to PyPI or create a GitHub release.
- Do not treat trusted-publisher or GitHub environment setup as approval to
  release. A configured PyPI trusted publisher or a GitHub `pypi` environment
  is not permission.
- Do not bump `mozaiksai/version.py` for a public release unless the user
  explicitly says the repo is production-ready and wants to publish.

Normal code pushes are fine. Public release actions are not.

## Paid Resources

Mozaiks is pre-launch. Paid hosted infrastructure is stopped or not yet
provisioned, so nothing bills before the product is live.

Do not create, start or scale up anything that bills money unless the
maintainer approved that specific resource and its expected cost. This covers
cloud resources of any kind (compute, databases, caches, registries, storage,
CDN or Front Door profiles, domains), paid plans and add-ons, and provider
top-ups. It applies to short-lived probes and test resources too: on
2026-12-06 agent probes created eight Azure Front Door Standard profiles that
were billed before anyone deleted them.

- Read-only inspection (list, show, cost and usage queries) is fine, and so
  is this public repository's CI.
- Prefer local emulation (Docker, a local database) or an approved resource
  that already exists.
- Do not make a paid service a requirement. Redis stays optional, so
  `REDIS_URL` is never a required value; wire it in only once the product is
  live and needs more than one instance. Staging and production Azure URLs,
  including the Front Door placeholder `fd-mozaiks-endpoint-*.azurefd.net`,
  are not live endpoints.
- When a task needs a new paid resource, describe it with its expected cost
  and stop. The maintainer decides. An approval covers only the named
  resource and the stated cost.
- Delete temporary probes and test resources you created when the task ends,
  and say so in the handoff. A resource approved for continued use follows
  the lifecycle the maintainer approved.
- Paid model calls follow the same rule. Run paid live builds or evaluations
  only on a budget the maintainer approved, and stop at its cap.

## Repository Settings And Merge Authority

Branch protection, rulesets, and repository settings are not yours to change.
They are not files, so no `CODEOWNERS` entry can guard them — this rule is the
only thing that does.

- Do not modify branch protection, rulesets, required checks, or repository
  settings. If a setting blocks you, report it and stop.
- Do not merge with `--admin`, and do not otherwise bypass a required check or
  a `CODEOWNERS` stop. Report the block and stop.
- A blocked merge is information. Treat it as a question for the maintainer,
  never as an obstacle to route around.

Why this is stated rather than assumed. Every agent pushes as the same single
collaborator, and GitHub does not let an author approve their own pull
request. So a nonzero required-approval count cannot be satisfied by anyone,
and an agent that reads "blocked" as "lower the gate" will lower it. That
happened: an approval requirement was temporarily set to zero to land a
pull request and restored afterwards, and a second agent's unrelated pull
request merged unreviewed inside that window. The work was sound; the
mechanism was not the agent's to choose.

`.github/CODEOWNERS` marks the paths where a wrong merge is expensive —
supply chain, security-sensitive runtime, licence and policy. With one owner
those paths stop and cannot be approved. That is deliberate: the stop is a
signal to hand the change to the maintainer, not a defect to work around.

## Pre-Production Replacement Policy

This repo is pre-1.0 and not in production. Prefer the cleanest canonical
implementation and replace obsolete internal contracts directly.

- Remove stale shapes, aliases, shims, wrappers, fallback branches,
  dual-read/dual-write behavior, retired-name normalization, obsolete prompt
  guidance, docs, tests, config fields, and dead code in the same migration.
- Do not layer new behavior over an obsolete implementation or leave temporary
  outdated branches behind.
- Preserve an older shape only when an explicit current external contract or
  user-approved migration requirement proves it is necessary.
- When a contract changes, update runtime behavior, generator prompts/hooks,
  declarative schemas, validation, docs, and tests together.

## Contributor Guidance Operating System

For nontrivial OSS changes:

- choose the closest active task skill before editing. Codex-facing skills live
  under `.agents/skills/`; Claude Code-facing skills live under
  `.claude/skills/`.
- use `oss-contribution-review` when scope spans layers or the right skill is
  unclear
- include the appropriate impact section from `.claude/rules/testing.md` in the
  final report and always list tests run

## Generated Deployment Artifact Contract

Generated deployment artifacts are provider-neutral app-bundle root files:

- `Dockerfile`
- `docker-compose.yml`
- `env.example`
- `deployment.manifest.json`
- `.github/workflows/deploy.yml`

These files describe how the app runs and which env/CI secret names are
expected. They must never contain raw secrets, cloud tenant ids, hosted product
policy defaults, or provider execution code.

AppBuildPlan build tasks must not own these paths. They are emitted by the
DownloadAgent through the `generate_and_download` deployment contract renderer
using `deployment_profile`, `include_dockerfiles`, `include_workflow`, and
`include_compose`. Hosted products consume the manifest and apply provider
policy, secret delivery, DNS, and deployment adapters outside the generated app
bundle.

## Generated Persistence Contract

AppGenerator persistence output is data-contract-first, not runtime-DB-first:

- `data_contract` is the canonical generated data planning object.
- Generated app bundles write it to `data/contract.json`.
- Additive refinement plans belong under
  `data/migrations/{migration_id}.json`.
- Persistent modules use `backend/repo.py`, `backend/policy.py`, and
  `backend/schemas.py`; do not generate `backend/models.py` or
  `backend/models/*.py`.
- Do not generate `backend/database/schema.json` or
  `backend/database/seed.json`.
- Do not put database access in `handler.py`, and do not put raw persistence
  operations in `service.py`.
- Runtime injects `ctx.persistence` into `ModuleContext` when `app_id` exists.
  Generated `backend/repo.py` must use
  `ctx.persistence.collection(module_id, collection_name)`, using the declared
  collection `name`. A declared `entity` reference resolves to that same
  collection; unknown references fail closed.
- `data/contract.json` also covers cross-module aggregate ownership and explicit
  existing database integration when needed.
- External database provider mechanics, when explicitly required, belong under
  `app/services/adapters/database/`. Do not generate `app/services/data/` for
  customer apps.
- Do not generate Python helper files under `data/` or `security/`. Those app
  planes are declarative: data contracts/migrations and names-only secret
  policy.
- `ctx.db` remains absent and non-canonical; generated code must not require or
  emit it.

## Structured-Output-First Contract Rule

Canonical YAML contracts in Mozaiks are **structured-output-first contracts**.
They are not prose-first configuration files that agents happen to write.

- Every canonical YAML shape must be representable as a strict structured
  output model before it is treated as a runtime or generator contract.
- If a YAML shape cannot be generated repeatably and validated
  deterministically from typed structured output, it is not ready to become a
  canonical Mozaiks contract.
- Shared taxonomies such as event namespaces, target kinds, capability kinds,
  setting types, and admin panel kinds must use explicit reusable fields/enums,
  not ad hoc freeform strings scattered across prompts.
- When a contract changes, update the structured output model, generator
  prompts, runtime validation/loaders, docs, and tests together.

Use this standard for `module.yaml`, `contracts/events.yaml`, `contracts/reactions.yaml`,
`contracts/profile.yaml`, `contracts/notifications.yaml`, `contracts/settings.yaml`,
`contracts/admin.yaml`,
workflow YAMLs, page schemas, and any future declarative contracts.

## Workflow Prompt Input Rule

First-party Factory workflows and generated workflows follow the same prompt
contract: describe the current role semantically and reason from inputs
actually supplied to that invocation.

- Identify input artifacts by purpose and exact available context keys or
  structured fields. Do not use agent names as a substitute for a data contract
  (for example, "read ProjectOverviewAgent's output").
- "Read upstream outputs" is valid when the prompt identifies the supplied
  artifacts, explains their meaning and authority, and shows how they constrain
  reasoning and output fields. Distinguish approved requirements from proposed
  plans, evidence, and validation feedback; a structured output is not inherently
  authoritative. Renaming a producer reference without explaining this semantic
  dependency is insufficient.
- Do not assume access to another agent's identity, instructions, output, or
  conversation history. State and history must be explicitly supplied; a roster
  or structured-output registry does not make them visible to the model.
- Define the required transformation, output schema, and how conflicting or
  missing inputs use the workflow's declared clarification, repair, or failure
  path. Do not invent authority, a transcript, artifact, or handoff to fill a gap.
- Agent identifiers remain canonical in identity, routing, tool bindings,
  registries, and generated artifact fields. Prompts that author those fields
  may specify required identifiers as schema values; they must not depend on
  recognizing those agents as conversational participants.

For authoring details and an example, see
[Semantic Prompt Inputs](architecture/workflows/workflow-authoring-contracts.md#semantic-prompt-inputs).
Contributor instructions here guide repository edits; workflow prompts,
declared context projections, and generator guidance must implement this rule
in the actual Factory and generated bundles.

## Contract-Declared Customization Rule

Mozaiks must allow customization, but customization is an extension of the
contract, not an escape hatch from it.

- YAML may reference bounded helper/customization stubs only through explicit
  contract fields with a defined schema and loader behavior.
- Python stubs extend backend/runtime-adjacent behavior; JS/TS stubs extend UI,
  admin, or workflow-facing frontend behavior.
- Referenced stubs must stay local to the declared app/module/workflow
  boundary and must not invent undeclared fields, side channels, or alternate
  schemas.
- Agents generating these contracts must understand both halves of the shape:
  the YAML contract and the stub entrypoint it references.
- If a customization point is generator-facing, its prompt and structured
  output model must define the exact allowable reference shape and when the
  stub is required vs optional.

## Decision Rules

When adding code, decide placement in this order:

1. Is this required for every runtime instance and independent of app semantics? → **Runtime**.
2. Is this generic Refinement Engine behavior over execution contexts, state, events, and routing? → **`mozaiksai/control_plane`**.
3. Is this app hosting, routing, sessions, pages, modules, shell config, or app workspace composition? → **Platform**.
4. Is this workspace management, build lifecycle, artifact review, run history, or configuration UI? → **Studio**.
5. Is this first-party builder behavior, app generation logic, or builder-specific harness configuration? → **`factory_app`**.
6. Is this hosted-only capability such as collaboration, billing, marketplace, deployment, or org management? → **Mozaiks App**.
7. Is this filesystem scaffolding, process management, or terminal diagnostics? → **CLI**.

Key: a feature is not CLI just because it runs locally. If it is management UI, it belongs in Studio. If it is generic intent routing across execution contexts, it belongs in the harness implementation. If it is builder-specific policy, it belongs in the factory harness pack.
