# Live Traversal Acceptance, 2026-12-05

Reviewed against `e2c5d75ca514fa0980cd66c69d5408a354612b0b` (main after #1194).
Tracking issue: [#1005](https://github.com/BlocUnited-LLC/mozaiks/issues/1005).

## Result

The OSS product loop ran end to end on a tree identical to merged main. It used
the normal Studio browser UI and real AG2 and model calls, and nobody edited
the generated source:

- the idea was turned into an accepted bundle;
- the workbench opened;
- the live preview rendered;
- one refinement visibly changed the preview;
- both versions exported as ZIPs whose hashes match their manifests.

Separate runs proved two more things:

- an app that requires sign-in is previewed and used by two people whose data
  stays isolated (run S1b);
- export is authenticated (run 28, authenticated export).

This is evidence from local OSS Studio, not from a hosted deployment. It is
diagnostic evidence, not release evidence: it is not a receipt, and it does not
stamp any hosted product's readiness gate.

## Code Under Test

- Run 28 ran on `b57ce8331`, the cleared head of #1194, which merged as
  `e2c5d75ca`.
- `git diff --quiet b57ce8331 e2c5d75ca` exits 0. Run 28 therefore tested the
  tree that is now main, with no open PR applied.
- The Studio backend ran from a worktree at that commit. Its log references
  only that worktree's `mozaiksai/`, `factory_app/` and app configuration.
- The validation and preview image `mozaiks-sandbox:run28`
  (`sha256:c5ad679ea8dedb07f4e739b85eed5531af68307a91b94d3ad1db4d78306274f5`)
  was built from the same tree using `infra/docker/Dockerfile.preview`.
- Model: the platform default, Gemini 3.8 Flash.
- Tokens: the backend log's 24 model-usage records sum to 606,137 tokens.
  Studio's run counter for AppGenerator alone showed 503,664.
- Storage was a local MongoDB 7.
- Previews used the local Docker provider.

## Run 28: Idea to Export

The harness was `web_shell/live-traversal/traversal.spec.js` in notes-journey
mode. The idea was a personal notes app with no sign-in.

| Stage | Outcome |
|---|---|
| Create app (`app_type_selector` → greenfield) | passed |
| ValueEngine → concept gate | passed in 1 min |
| ThemeCapture | passed in 1.5 min |
| DesignDocs | passed in 1.3 min |
| SubscriptionContractDesigner | passed (free app) |
| AgentGenerator | passed; no AI workflows, correctly |
| AppGenerator | Bundle accepted at 12.5 min: `av_46a18b9c37c24f52968082c8`, 27 files. |
| App validation | Passed on the first pass: `failed_gates []`, `failed_task_count 0`, no repair rounds. |
| Workbench and preview | The workbench opened on the accepted draft, the preview started, and a baseline note was created in it. |
| Refinement | The request "filter notes by title" produced draft `av_c4aca42d9a68430792dc69c6`, which validated. In the refined preview, create, list and title filtering work. |
| Export | 200 `application/zip` for both versions (below). |

Playwright reported 1 passed (16.3 min). The result was `VALIDATED_NOTES_JOURNEY`.

Each version was exported with
`GET /api/studio/build/artifacts/{artifact_version_id}/download?build_registry_id=…`.

| Version | ZIP SHA-256 | Files |
|---|---|---|
| genesis `av_46a18b9c…` | `2178b92193ec635c974bdb2486003ba09d6037c148b5e3efc70f9a12b96a5b6c` | 26 |
| refined `av_c4aca42d…` | `c36e90e4d6d8377f28c5553aec1d606a2d001ad71b6fad3d9c40a59ca63dd504` | 26 |

- Each hash equals both values stored for that artifact version:
  `files_manifest[0].sha256` and `commit_metadata.metadata.compilation_inputs.archive_sha256`.
- `zip -T` is clean for both.
- Run 28 itself ran with `AUTH_ENABLED=false`, so these exports were requested
  as the local user. Authenticated export is covered below.

## Run S1b: An App That Requires Sign-In

- Code and identity:
  - The run used main `b1f8a3ebc` with #1186 (`2a8aa3343`), #1185
    (`52e3764d9`) and #1187 (`27e5626c1`) merged locally. All three have
    since merged to main.
  - Studio ran with `AUTH_ENABLED=true` on the native Keycloak provider against
    a local Keycloak 26.0 realm.
- Build: the operator signed in through Keycloak. The build chat went through
  every stage in 11 min, and `av_4db47ae0e66a4c1dacd8f4ad` (31 files) was
  accepted and validated.
- Preview client: starting the draft preview made the Studio preview registrar
  create exactly one public client, with the exact callback
  `http://localhost:32806/auth/callback`.
- Two people:
  - alice and bob each signed in to the preview through Keycloak, in separate
    browser contexts, and each created a note.
  - After a reload, each saw only their own note.
  - `POST /api/modules/notes_manager/list_notes` with each person's token
    returned 200 with only that person's note. Without a token it returned 401.
- Cleanup: the preview's Keycloak client and container were gone after the
  30-minute TTL plus 2-minute grace.

## Authenticated Export

- Studio setup: Studio ran at `b57ce8331` with `AUTH_ENABLED=true` on the S1b
  Keycloak realm.
- Artifact: S1b's `av_4db47ae0e66a4c1dacd8f4ad`, whose registry
  `appreg_b8aff1d1…` belongs to the operator's Keycloak subject.
- Tokens: each person signed in through the Keycloak PKCE flow in a real
  browser. The probe used the bearer token Studio itself sends to the backend.

| Caller | Result |
|---|---|
| no token | 401 `Missing authorization token` |
| operator (owner) | 200 `application/zip`, 30 files; SHA-256 `049b707086983ba5f960b9143da4a2956291dd7ce73c2269affe1000e53f1970` equals the stored manifest and archive hashes |
| alice (signed in, not the owner) | 404 `Build target not found` |

## Defects Found and Fixed on the Way

Run 27 (2026-12-04) also reached `VALIDATED_NOTES_JOURNEY`, but only with
#1185, #1186 and #1187 applied uncommitted. Run 28a (2026-12-05) failed in
AppGenerator.

- #1185, #1186, #1187 and #1192 merged to main before run 28.
- Run 28 ran on #1194's cleared head. #1194 merged afterwards, at 16:05 UTC,
  as `e2c5d75ca`, whose tree is identical to the head run 28 tested.

| PR | Merge | Fix |
|---|---|---|
| #1185 | `32966ca09` | The canonical get finds a record by its generated id, and the runtime smoke names that key. |
| #1186 | `918fc9840` | An app without sign-in never ships a page nobody can open. |
| #1187 | `ea65154b8` | A collection names the fields its list search matches (`search_fields`). |
| #1194 | `e2c5d75ca` | See below. |

#1194 fixes the root causes of run 28a, which failed in AppGenerator because
two correct repairs were discarded:

- A repaired page no longer collides with its original by display name.
- A rejected repair gets one retry that carries the rejection.
- A write hook holding only a placeholder becomes an explicit `return None`.
- The module author is told up front when the app has no sign-in.
- An anonymous `api_surface` on a canonical write is refused in every app.

Findings F1 to F19 from the runs of 2026-12-03 to 2026-12-05 are recorded on
#1005, together with which of them were fixed and where.

## Not Proven

- A hosted deployment: these runs are local OSS Studio. No hosted product has
  pinned this commit yet, and no hosted Studio has run the loop.
- Data continuity across versions: each preview starts its own database, so a
  record created in the genesis preview is not shown in the refined one.
- The E2B preview provider: only the local Docker provider ran.
- Native Keycloak without a workaround: S1b and the authenticated export set
  `KEYCLOAK_APP_ID_CLAIM` and `KEYCLOAK_TENANT_ID_CLAIM` to claims the token
  lacks, and lengthened the realm's access-token lifespan. #1193 fixes both
  problems, the `azp` app-identity default and sessions ending at
  access-token expiry.
- A generated app's sign-in can follow the worker's manifest rather than the
  approved plan (#1195).
- Open findings that run 28 did not hit:
  - F11: a selected pack's protected actions with no role are found only
    during the build.
  - F7: a design can pair a pack with an empty module of its own, and the
    plan review then drops that module's page data sources.
  - F6: a plan that declares roles with a public `auth_strategy` depends on
    the model to repair it.
- Search contract drift:
  - Nothing checks an authored list read's search against the approved
    `search_fields`. In run 27 the contract said `body` was searchable, but
    the authored read searched only `title`.
  - Data-contract admission still accepts a `search_by` that names the owner
    field or a non-unique field, so a canonical get by it can return another
    record. On 2026-12-04 the owner decided `search_by` must be unique and must
    not be the owner field. That rule is not implemented yet.
- Local Studio diagnostics and model policy:
  - F1: a provider billing failure reaches the user only as "workflow failed".
  - F2: Studio builds ignore the documented provider selector, and local
    no-auth Studio cannot change its default model.
  - F3: in local no-auth Studio, the model policy and the chat belong to
    different identities.
  - F13: when preview creation failed, the log showed a `RuntimeError`
    without its message. This was observed on 2026-12-03 and has not been
    re-checked since.
- Anonymous persistence principal: a public app's anonymous writes are logged
  under a development principal. This was not examined further.
- Repeatability: two notes journeys have passed. Run 27 had open PRs applied;
  run 28 ran on what is now main. Runs 1 to 26 and 28a failed and produced the
  fixes above. Different ideas have not been measured.

## Evidence

The evidence is kept on the operator's machine and is not committed:

- Run 28: screenshots of every stage gate, the accepted bundle, the refined
  preview, `verdict.json`, the traversal log and both export ZIPs.
- Run S1b: build screenshots, and `check.json` with screenshots for each
  person.
- Authenticated export: `auth-export.json` and the owner's ZIP.

Summaries with chat ids, artifact ids and timestamps are on #1005.
