# Reference build prompts

These files are the reference ideas that measure build reliability on
[issue #1198](https://github.com/BlocUnited-LLC/mozaiks/issues/1198): a
tool-lending library, a volunteer shift board and a maintenance request
tracker. Each row on #1198 is one live build of one of these prompts from
`main`. Keeping the prompts here, instead of in a local batch folder, means
every run and every agent uses the same words.

| File | Idea | `expected_money_flows` | `test_only` |
|---|---|---|---|
| `tool-lending-library.json` | Tool-lending library | `[]` | `false` |
| `volunteer-shift-board.json` | Volunteer shift board | `[]` | `false` |
| `maintenance-request-tracker.json` | Maintenance request tracker | `[]` | `false` |
| `tool-lending-library-subscriptions.json` | Tool-lending library with a paid membership for power tools | `["subscriptions"]` | `true` |

## Format

Each file is one JSON object with exactly these keys
(`schema_version: mozaiks.traversal_scenario.v1`):

- `idea`: the first message typed into Studio;
- `answers`: the replies given in order, each carrying real information;
- `anchors`: replies that cycle once the answers run out, each restating the
  scope so repetition cannot drift the concept;
- `expected_money_flows`: the money flows the approved concept should carry;
- `test_only`: `true` for a prompt whose app must never be provisioned for real
  sales.

`web_shell/live-traversal/scenario.js` loads a file strictly and refuses
unknown or missing keys. `web_shell/tests/traversalScenarios.test.js` loads
every file here in the required frontend job.

## Running one

The live traversal drives an already-running Studio; see
[`web_shell/live-traversal/README.md`](../../web_shell/live-traversal/README.md)
for the prerequisites. From `web_shell/`:

```bash
MOZAIKS_TRAVERSAL_SCENARIO=<absolute path to a file here> \
  npx playwright test --config=live-traversal/traversal.config.js
```

Without `MOZAIKS_TRAVERSAL_SCENARIO` the traversal uses
`tool-lending-library.json`.

## What a row should show

The three reference ideas say "no payments", so they take no money.

- Current: a passing row ends at a validated artifact. The pricing designer
  takes no model turn on these builds: `subscription_entry_outcome` (WP3E,
  #1302) records the no-subscription result from code and ends the designer's
  run as `not_monetized` before any agent turn, when neither
  `MONETIZATION_ENABLED` nor **Build with monetization** is on, the run
  carries no change request, no saved subscription is being revised and no
  selected app's saved contract sells. A designer model turn on such a build
  is a defect.
- Planned ([ADR 0029](../../docs/adr/0029-deterministic-subscriptions.md)):
  once `money_flows` replaces those switches (WP3C), these rows also record
  `money_flows: []`.

## The subscriptions prompt

`tool-lending-library-subscriptions.json` is used only from WP5 of ADR 0029,
on an app flagged `test_only`, never provisioned for real sales. The chat
contains no prices: the owner types every amount on the pricing card, and the
card inputs the harness needs are added in WP5.

## Paid builds

A live build calls paid AI models. Paid live builds run only at milestones the
owner approves, on the cheapest working model, within the owner's budget. They
never run in CI, and agents never start them on their own.
