# App Provenance

`app/provenance.yaml` records where an app bundle came from and which Mozaiks
contracts it declares. It is optional for existing apps, emitted by new
scaffolds and generated app bundles, and loaded by Studio/refinement tooling
when present.

```yaml
schema_version: mozaiks.provenance.v1
app_kind: generated
created_with:
  mode: factory
  mozaiks_ref: package:0.1.10
  workflow: AppGenerator
  workflow_sequence: full_build
  build_id: build_123
runtime:
  revision: 0123456789abcdef0123456789abcdef01234567
  source: pinned
contracts:
  app: mozaiks.app.v1
  dashboard: mozaiks.dashboard.v1
  refinement_harness: mozaiks.refinement_harness.v1
overlays:
  dashboard: dashboard/dashboard.yaml
artifact_refs:
  generated_artifact_ids: [artifact_123]
  accepted_artifact_version_ids: []
  app_context_version_ids: []
```

## What It Owns

Provenance owns app-bundle lineage:

- creation source: CLI, factory workflow, import, manual authoring, or App Zero
- Mozaiks package/ref used when the bundle was created or refined
- workflow, workflow sequence, build, artifact, and AppContextVersion refs
- contract schema refs for app-owned declarative files
- thin overlay pointers such as `dashboard: dashboard/dashboard.yaml`
- `runtime`: the exact Mozaiks commit the app installs (below)

It does not own runtime behavior. `requirements.txt` remains the installed
package source, app registry/artifact records remain live hosted state, and
`app/` contracts remain the source of actual behavior.

## Runtime

A Studio build records the Mozaiks commit it ran on. It records it only when
the app test image its validation checks ran in records the same commit, so
the recorded runtime is the one those checks ran against:

| Field | Meaning |
| --- | --- |
| `revision` | The full 40-character Git commit. |
| `source` | `pinned`: `requirements.txt` installs `mozaiks @ https://github.com/BlocUnited-LLC/mozaiks/archive/<revision>.zip`. `vendored`: `requirements.txt` installs one wheel built from that commit, shipped as `vendor/mozaiks-*.whl` (made by `mozaiks export --vendor-runtime`). |

`requirements.txt` must install exactly the recorded runtime, optionally with
extras such as `[azure]`, and every other line must install a package by name
from the Python Package Index. A link, a local path or archive, an editable
install or an option line such as `--index-url` is refused at export, and so
is a line naming a package that is part of Mozaiks itself, such as
`mozaiksai`. The rule limits where packages come from; it does not stop a
package from the index, or the app's own code, from changing Mozaiks files. When Studio cannot establish the commit
(no recorded version, uncommitted Mozaiks changes, a checkout that moved after
Studio started, or an app test image that records another commit), the build
still completes but writes no `runtime` and no Mozaiks line;
`requirements.txt` starts with a `# Mozaiks runtime not pinned: <code>`
comment, and Studio refuses to hand the bundle out, naming the reason.
`runtime` is omitted when it is not set, so provenance files without it keep
their bytes.

## Overlay Semantics

`overlays` is a names-to-relative-path map. Paths must stay inside the app
bundle, cannot be URLs, and cannot be absolute local paths.

Overlay files express app-specific differences from OSS defaults. For example,
an app can declare:

```yaml
overlays:
  dashboard: dashboard/dashboard.yaml
  refinement_policy: config/refinement_policy.yaml
```

That means the app consumes the OSS dashboard and refinement defaults, then
applies the listed app-local files where supported by the corresponding loader.

## Runtime And CI

The runtime exposes these stable entrypoints:

- `mozaiksai.core.runtime.app.AppProvenance`
- `mozaiksai.core.runtime.app.build_default_app_provenance`
- `mozaiksai.core.runtime.app.load_app_provenance`
- `mozaiksai.core.runtime.app.write_app_provenance`
- `mozaiksai.core.runtime.app.set_app_provenance_runtime`
- `mozaiksai.core.runtime.app.read_bundle_runtime`
- `mozaiksai.core.runtime.app.AppLoader.load`

`AppLoader.load()` accepts apps that do not declare provenance yet, but rejects
malformed `app/provenance.yaml` when it is present. CI should load the app
through the pinned `mozaiks` package, validate provenance, and verify that
declared overlay paths remain inside the app bundle.
