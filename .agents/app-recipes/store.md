# Store

Use this recipe when the approved concept describes one merchant selling products
through a catalog, cart, and orders. A basic Store can run all three, plus
inventory and checkout requests, without an AI workflow. Add listing or paid-order
review only when the owner asks for it.

## How the Factory builds the Store

1. **Select Commerce in DesignDocs.** `DesignPackSelectionAgent` sees the
   approved concept and a compact catalog. It proposes `commerce` for a Store.
   The selector verifies the pack ID, version, and digest and records a
   candidate for owner review.
2. **Design the app around the selected pack.** DesignDocs receives the pack's
   rules, actions, permissions, and collection ownership. Record any requested
   workflows, their triggers, and their inputs and outputs in the backend
   design and workflow surface map. The owner reviews the selection alongside
   the proposed permissions and page access. The reusable template files stay on disk.
3. **Generate the app's workflows.** For the approved workflow surfaces,
   AgentGenerator chooses an AG2 pattern for each and produces the app's
   `workflows/<name>/` files. Cross-workflow dependencies and input bindings
   belong in `workflows/extended_orchestration/extension_registry.json`.
4. **Assemble and review the app.** AppGenerator uses the reviewed selection
   to assemble the pack's data declarations, Commerce module, and four page
   schemas (products, product detail, cart, and orders) alongside app-owned
   files. The generated build is staged for review before promotion.

This page is an on-demand reference for agents working in the repository.
Factory workers get the relevant context through the existing pack selector and
design hooks. [Pack selection and prompt inputs](../../docs/guides/build-context-selection.md)
· [Commerce contract and template ownership](../../factory_app/build_context/commerce/contract.yaml)

## Optional workflows in the running app

| Workflow | What starts it | What it can do |
| --- | --- | --- |
| `ListingReview` | An authenticated operator action or a `domain.commerce.product.created` event for a draft | Re-read the draft and publish through `commerce.update_product` if it meets the store's listing policy. |
| `PaidOrderReview` | An authenticated order-review action or a `domain.commerce.order.paid` event | Re-read the order, verify its payment status, and record a fulfillment decision. It can run independently of listing review. |
| `Fulfillment` | Continuation from a completed `PaidOrderReview` | Read that exact decision, recheck the order, and call `commerce.update_order_status` when the decision, current state, and permissions allow it. |

The only handoff is **PaidOrderReview → Fulfillment**. The registry binds
`commerce.fulfillment_request.v1` to the producing run. It carries the order
ID and update time, event ID, amount in minor units, currency, decision, and
reason. A missing or mismatched result blocks continuation. The receiving
workflow still needs its own Commerce read and manage permissions.

Goods checkout starts a pending order. A separately selected merchant payment
integration verifies payment and records the result. If the store also sells
memberships, the optional MozaiksPay pack supplies subscription checkout for
approved plans. The review workflows have no payment or refund authority.

## What an agent can customize

| Owner request | Where to make the change |
| --- | --- |
| Change the brand, navigation, or storefront experience | Use `app/brand/` and `app/config/shell.json`. Add app-owned pages under `app/ui/` and register routes in `app/ui/route_manifest.json`. The four shipped Commerce page schemas are pack-owned. |
| Publish only listings with detailed descriptions, or hold larger orders for review | Put the policy in the app-owned workflows under `workflows/`. The two tested variants varied the minimum description length and the order amount eligible for automatic fulfillment. |
| Extend Commerce behavior | Use the workspace-owned `app/modules/commerce/backend/handler.py`, which is preserved across regeneration. Keep module actions, permissions, and data ownership consistent with the Commerce contract. |

## What has been tested

- **Factory selection and design.** Offline tests exercise the actual selected-pack
  prompt hook and DesignDocs save path with fixture owner responses and storage.
  They check reviewed pack identities, reselection, and Commerce collection
  ownership for Stores with and without workflows. [Design tests](../../tests/test_commerce_workflow_design_recipe.py)
- **Authenticated browser handoff.** On December 2, 2026, two Playwright
  variants based on `17e8af8a` each ran three native AG2 workflows with
  five scripted local model responses. The standard variant published the
  listing and fulfilled the order. The careful variant kept the listing in
  draft and the paid order pending review. Both used identical Commerce
  module files, migration, and page schemas. The harness verified the exact
  persisted handoff and suppression of a repeated paid event.
  [Qualification record and reproduction commands](../../docs/architecture/builder/commerce-workflow-recipe.md#qualification-and-current-limits)
- **Open evidence gaps.** The browser runs used authored generation plans and
  a local fixture host. Live-model generation from a Store brief through both
  generators, production-shell execution, and unattended continuation after a
  background event still need separate proof. Those five local requests per
  variant do not establish a production token count or cost.
