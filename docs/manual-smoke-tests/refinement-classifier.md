# Refinement Classifier Smoke

This manual smoke validates the live `LLMChangeClassifier` against neutral
refinement requests, then sends the resulting classifications through the
deterministic route and impact pipeline. It does not execute refinement
workflows and does not write generated app files.

## Run

```powershell
python scripts/smoke_refinement_classifier.py
```

For machine-readable output:

```powershell
python scripts/smoke_refinement_classifier.py --json
```

For a repeatable routing and impact check with fixed synthetic classifications:

```powershell
python scripts/smoke_refinement_classifier.py --synthetic --json
```

The synthetic report identifies its mode and leaves the model and LLM profile unset.
The live command reports the configured classifier and its observed output.

## Required Configuration

Synthetic mode runs without credentials. Live mode resolves the `classifier` profile in
`factory_app/app/config/refinement_policy.yaml`. Its existing preflight checks for
`OPENAI_API_KEY` in the environment. The selected provider also needs its own
configured credentials. A missing preflight key exits before classification.

## Requests

The smoke uses five neutral cases:

- UI / ExperienceSpec: `Change the dashboard experience to highlight reports first.`
- Module/backend: `Add an archive_project action to the projects module API.`
- External integration: `Change the analytics_provider connector sync behavior.`
- Data model migration: `Add a required project phase field and migrate existing project records.`
- Managed capability facade: `Change managed analytics dashboard display.`

## Output Shape

Each case reports:

- request text
- classifier output: `change_class`, rationale, confidence, signals
- selected `workflow_id` and `workflow_sequence`
- affected declarative families
- affected bundle paths
- scope summary
- LLM profile used

The script validates that change classes are one of
`patch`, `design`, `feature`, or `core`; the selected route exists; expected
neutral path families are present; secret-bearing paths are not emitted; and no
proprietary example terms appear in the output.

## Offline coverage

```powershell
python -m pytest tests/test_live_refinement_classifier_smoke.py tests/test_refinement_execution_plan.py -q
```

These tests run all five cases through the current route resolver, check their impact
sets, and construct execution plans from the resulting routes.

## Failure Meaning

- Invalid `change_class`: the classifier output drifted from the Refinement Engine
  contract.
- Missing route or sequence: `harness.yaml` and
  `extension_registry.json` are out of alignment.
- Missing path family: deterministic impact derivation no longer recognizes the
  neutral refinement surface.
- Secret path emitted: impact scoping leaked credential-bearing files and must
  be fixed before using live refinement.
- Missing destructive warning: data-model migration risk is not being surfaced.

The smoke is intentionally limited to classification plus route and impact
derivation. It does not run AppGenerator, does not rewrite workflows, and does
not mutate generated app output.
