# Live traversal

Drives the real product loop end to end — idea to generated bundle — through a
running Studio, with real LLM calls and real Mongo. Nothing is mocked.

It exists because a mocked test of an unproven seam proves the mock. Every rule
in `traversal.spec.js` is there because a real run got it wrong first.

## Running it

It drives an **already-running** stack; it starts nothing itself.

```bash
# from web_shell/
npx playwright test --config=live-traversal/traversal.config.js
```

The default remains the generation-only tool-lending journey. Its conversation
(the idea, the ordered answers and the cycling anchors) is read from
`scripts/journeys/tool-lending-library.json`. To run another reference prompt,
set `MOZAIKS_TRAVERSAL_SCENARIO` to the absolute path of a scenario file, for
example one of the other files in `scripts/journeys/` (see its
[README](../../scripts/journeys/README.md)). `live-traversal/scenario.js` loads
the file strictly: an unknown or missing key, a wrong `schema_version` or an
empty list fails before the run starts. The `SCENARIO` diagnostic records which
file a run used. `MOZAIKS_TRAVERSAL_SCENARIO` cannot be combined with the notes
journey.

Set `MOZAIKS_TRAVERSAL_NOTES=1` to run the notes build, preview, and search
refinement journey instead, and set `MOZAIKS_TRAVERSAL_OUTPUT` to an absolute,
not-yet-existing directory under the run's owned evidence directory. This keeps
prior receipts intact. For a bounded run, pass an explicit Playwright
`--timeout` and configure the model request limits and owned Mongo server
separately. The notes journey uses separate disposable preview databases and
does not prove that records survive between versions.

The notes idea asks for an app with no sign-in. Previewing an app that declares
sign-in needs an OIDC provider for the preview (see
[App Validation Sandboxes](../../docs/architecture/builder/app-validation-sandboxes.md)),
which a plain local stack does not have. A local notes run also needs the
validation image in `MOZAIKS_APP_RUNTIME_IMAGE_ID` (see
[Generated App Functional Acceptance](../../docs/architecture/app/generated-app-functional-acceptance.md))
and the local Docker preview provider (`MOZAIKS_PREVIEW_PROVIDER=docker`, the
default when it is unset).

Generated apps word their forms freely ("Note", "Capture Note"). The journey
finds the body field and the save button inside the form that holds the title
field, not by their wording.

The Python interpreter for the evidence probe is resolved in order:
`MOZAIKS_TRAVERSAL_PYTHON`, a repo-local `.venv`, then `python3`/`python` on
PATH. Nothing is hardcoded, so this runs on any checkout.

Prerequisites, all of which have silently produced false results before:

1. **Studio running** on `:3000` (vite) and `:8000` (backend).
2. **A funded AI token wallet** for the identity the backend sees. The browser
   is unauthenticated, so that is usually `anonymous` — not the `dev-user` the
   frontend displays. They are different wallets.
3. **The stack must serve the code you are testing.** The dev stack loads OSS
   from the installed package, so your checkout edits are not necessarily what
   is running. Check before believing any result.

## Reading the result

**Only one outcome passes.** Every other verdict throws, so the process exit code
and the verdict agree. Earlier versions logged a failure and exited `0`; four
consecutive failed traversals were recorded as four passing tests.

| Verdict | Passes? | Meaning |
|---|---|---|
| `VALIDATED ARTIFACT - <id> (<status>, n files)` | yes | an artifact from this run's chats reached `lifecycle_status: current` **and** has passed validation |
| `VALIDATED NOTES JOURNEY` | yes | the opt-in notes journey also verified creation and title search in the refined preview |
| `NOTES JOURNEY FAILED` | no | generation passed but preview, refinement, or its behavioral checks did not complete |
| `NOT VALIDATED - ...` | no | an accepted artifact exists but nothing validated it |
| `NO ACCEPTED ARTIFACT - ...` | no | files were written; none promoted to the accepted version |
| `NO BUNDLE - none of our N chat(s) produced files` | no | ran, did not fail, produced nothing |
| `WORKFLOW FAILED in <stage>` | no | a workflow died; the backend log has the reason |
| `BLOCKED - <reason>` | no | never ran — e.g. the token gate rejected it |
| `UNKNOWN - the evidence probe failed` | no | the probe could not answer; an unmeasured run is not a passing run |

`artifacts/verdict.json` holds the structured outcome, provenance, chat ids,
workflow sequence, and the artifact rows behind the verdict.

### Validation needs the runtime image

`app_validation_status` on `ArtifactVersions` is populated only when an app
validation actually runs, and the runtime validation workers run only when
`MOZAIKS_APP_RUNTIME_IMAGE_ID` names the built validation image. Without it, an
otherwise complete build ends at `NOT VALIDATED`, which distinguishes "the build
finished but nothing checked it" from "the build did not finish". With it, live
runs on 2026-12-04 reached `VALIDATED ARTIFACT` on the default model.

## Diagnostics it emits

- `PROVENANCE` — OSS SHA and branch, and the installed package path and version
  the probe's interpreter actually imports, so a result can be tied to the code
  that produced it
- `SCENARIO` — the repo-relative path of the scenario file the run used, or the
  inline notes journey
- `CHAT` — every chat id this run drove; bundles and artifacts are attributed to these only
- `GATE` — a gate it clicked, by `data-testid` handle or by label
- `GATE_INERT` / `GATE_FORGIVEN` — a gate that changed nothing twice is skipped,
  then retried rather than retired: a healthy gate once looked inert and the run
  replied into the composer for twenty minutes with the button on screen
- `REPLY_LOOP` + `UNMATCHED_BUTTON` — replying without advancing, plus every
  visible button, so an unrecognised gate names itself instead of being guessed
- `WORKFLOW_FAILED` — stops immediately instead of waiting out the stall timer

## Things that have fooled this harness

Each cost a run, and each is now guarded:

- **Counting bundles globally.** Other agents build against the same Mongo. A
  concurrent bundle raised the count and the harness called it success — for an
  app it had not built. Attribution is by `chat_id` now.
- **Watching `generated/apps`.** Generated code lives in Mongo. That directory
  stays empty through a successful build.
- **Measuring `body.innerText`.** Artifact panels are outside body text, so a
  live screen reads as a stall. It measures serialized DOM plus button count.
- **Anchored gate labels.** Option cards concatenate badge + title, so the
  accessible name can start with `FASTEST`, not the title. Patterns are
  unanchored.
- **Treating a reply as progress.** A dialog that wants a click looks identical
  to a healthy interview from the DOM.
