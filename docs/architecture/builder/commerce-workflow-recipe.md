# Commerce workflow recipe

The Commerce pack supplies catalog, cart, checkout requests, orders, inventory,
and fulfillment state. Pack `0.1.18` adds conditional design guidance for an app
whose approved concept also requests AI listing review and post-payment
fulfillment reasoning. A deterministic Store still needs no AI workflow.

The recipe enters through the existing Factory pack selector and owner review.
`DesignDocs/tools/hook_selected_pack_design_context.py` projects the selected
pack's `runtime_boundaries`, exact module action identities and permissions,
and collection ownership into the DesignDocs prompt. It does not supply template
implementations. Selection pins remain `{pack_id, version, digest}`; changing the
contract requires a new reviewed pin. The saved backend design and workflow
surface map then constrain AgentGenerator's existing multi-workflow plan.

| Workflow | Independent business entry | Required workflow input | Backend boundary |
| --- | --- | --- | --- |
| `ListingReview` | Authenticated operator page or `domain.commerce.product.created` v1 for a draft | None | `commerce.get_product` requires `commerce.catalog.read`; draft visibility and `commerce.update_product` additionally need `commerce.catalog.manage` |
| `PaidOrderReview` | Authenticated order-review page or `domain.commerce.order.paid` v1 | None | `commerce.get_order` requires `commerce.orders.read`; an operator's all-order view also needs `commerce.orders.manage`. Verify canonical `payment.status` |
| `Fulfillment` | Declared continuation of the paid-order review | Exact completed `PaidOrderReview` result | Re-read with both order scopes; record `processing` or `fulfilled` through `commerce.update_order_status` with `commerce.orders.manage` |

Manage permissions do not grant the separate read permissions. Supply explicit
read and manage scopes for the operator workflows; keep ordinary buyer reads
scoped to their owned orders under the backend policy.

`ListingReview` is not a prerequisite for an unrelated order. The runtime edge
is `PaidOrderReview → Fulfillment`. AgentGenerator's build-time file task DAG
does not establish that edge. AgentGenerator chooses an AG2 pattern for each
workflow and emits the generated app's own
`workflows/extended_orchestration/extension_registry.json`, beside its workflow
folders. Common commerce templates remain unchanged under `app/modules/commerce`
and `app/ui/pages`; the app owns its additional workflow declarations and tools.

The paid-order review emits the bounded `commerce.fulfillment_request.v1`
informational output: `schema_version`, `order_id`, `order_updated_at`,
`source_event_id`, `currency`, and `reason` strings; `total_amount` in integer
minor units; and `decision` (`approve`, `review_required`, or `already_processed`).
Declare its persisted source and the consumer's typed projections using the registry `inputs`
contract. The admitted `workflow_inputs` snapshot records the producing workflow,
source session, journey position, and value checksum; an artifact source also
names its exact build record. The consumer reads those explicit fields rather
than guessing a latest record or accessing another agent's conversation.
Missing, failed, foreign, incompatible, or changed-registry input blocks
continuation. A review result supplies reasoning input and grants no authority.

All record access and mutations continue through current backend policy. Event
payloads carry identifiers and do not authorize additional reads or writes.
Retain actor/tenant scope, module action permissions, and `module_action`
persistence. Use the existing trigger guard for repeated event IDs and verify
canonical order state before repeated fulfillment. After successful dispatch, repeating a
paid callback for the same order preserves fulfillment, stock and the original
payment reference. A new, unrecognized reference on a paid order is rejected.
Paid references must fit the 160-character storage limit. The paid event
targets an in-app receipt only when checkout recorded a signed-in buyer.
Session-only and older orders without that evidence skip the buyer notice.

If checkout recording or dispatch is interrupted after payment is recorded,
the same callback resumes with the stored event ID. The dispatch receipt only
confirms synchronous delivery. Test duplicate suppression at the receiving
workflow too. Concurrent callbacks can both observe an unpaid order.

`commerce.update_order_status` has no compare-and-swap contract. A canonical
reread rejects staleness already observed, but another writer can change the
order between that read and the status write. This recipe makes no atomic
concurrency claim.

Commerce's internal `record_checkout_result` stays inaccessible from pages.
An explicitly selected merchant integration verifies payment results and owns
its checkout subscription. Workflows neither collect nor refund money. Setting
the existing `refunded` state is not a refund transaction. Returns intake,
multi-merchant settlement, shipping carriers, and provider mechanics are outside
this recipe.

## Qualification and current limits

`tests/test_commerce_workflow_design_recipe.py` runs the actual selected-pack
prompt middleware and DesignDocs save/normalization boundary. It checks exact
pins, owner review, replacement of prompt sections, and preservation of the same
commerce collections for deterministic and workflow variants. Storage and owner
responses are fixtures. These tests make no model or payment-provider calls and
do not prove generated workflow execution.

Typed registry handoffs are owned by
[#1167](https://github.com/BlocUnited-LLC/mozaiks/pull/1167), merged to main as
`17e8af8a1c031422dc6edb43460be1c98bfa9db7`. Earlier local qualification on
reviewed commit `d379f3d724affe36f30711088c50cc7e09d61316` remains evidence only
for that revision; qualify the commerce app again against the actual current
main before merging. The reviewed implementation has an active-transport gap:
backend-only completion does not establish transport-free journey auto-advance. An event
trigger or a successful router/input-snapshot test alone cannot demonstrate a
complete unattended `PaidOrderReview → Fulfillment` run. Use a supported
authenticated page/journey continuation for acceptance and report any unverified
background continuation. Do not fill the gap with another graph or scheduler.

Run the isolated harness from an activated development environment with an
existing loopback MongoDB. Use fresh output directories for each run:

```bash
python scripts/smoke_commerce_workflow_recipe.py --serve \
  --mongo-uri mongodb://127.0.0.1:27017 --port 8765 \
  --variant standard --output-dir .local/commerce-standard
```

In a second terminal:

```bash
node web_shell/scripts/smoke-commerce-workflow-recipe.mjs \
  --base-url http://127.0.0.1:8765 \
  --evidence-dir .local/commerce-standard-browser
```

To check **View Order** after a scripted refinement, add `--refine` to the
standard Python command and `--generated-app .local/commerce-standard/workspace/app`
to the browser command. Use fresh directories and point the browser at the
same generated app. It verifies the detail files against the archive, opens and
reloads an order for each customer, and checks that the other customer's link
is denied. Commerce 0.1.21 adds `commerce.get_order_summary` to the reviewed
reads under `commerce.orders.read`. Review the new selection and permissions
before using it. Existing signed selections stay pinned.

Repeat with `--variant careful` and new output directories. Stop each server
after qualification and inspect its final cleanup evidence. The Python harness
uses native AG2 execution with a bounded loopback OpenAI-compatible response
fixture; model replies and generation plans are authored deterministic data.
The browser builds existing review and page-renderer components and exercises
real loopback HTTP and authenticated WebSockets against the fixture host.
Authentication, host/socket composition, and provider responses remain harness
boundaries. This is neither production-shell acceptance nor live-model
generation. Record the exact runtime SHA, substitutions, observed results, and
cleanup for every run; the presence of these scripts is not a passing result.

Fixture qualification on 2026-12-02, based on main
`17e8af8a1c031422dc6edb43460be1c98bfa9db7`, completed both variants in Playwright.
Each authenticated page journey completed three native AG2 workflows with five
bounded loopback model requests and one declared workflow dependency. The exact
producer snapshot, checksum, journey/registry identity, and archive source pins
were checked against persisted records. A repeated paid-event envelope was
suppressed; foreign-app requests, internal payment HTTP access, and read-only
order mutation were refused. Existing catalog and order pages loaded through
the shared module HTTP router.

The standard variant published the listing and recorded the order as fulfilled;
the careful variant retained the draft listing and paid order for review.
Both canonical app archives matched all 69 generated files byte for byte.
The 14 common Commerce module files, collection migration, and four Commerce
page schemas were identical across variants. Each harness confirmed its owned
tasks stopped, provider client closed, and isolated database dropped. The
fixture and host limits above apply to these results.

Full app acceptance must start at the existing Factory recipe/review entry,
materialize through the real AgentGenerator/AppGenerator path, launch the app,
and use isolated authenticated fixtures to exercise both business entries and
the exact cross-workflow input. Assert persisted outputs, prerequisite and
provenance edges, duplicate-event behavior, rejected unauthorized input, and a
second valid variant that reuses common commerce files. Report fixtures versus
live model calls separately; no live merchant/customer data or transactions are
needed for this proof.
