# ADR 0031. Recover an owner-confirmed workflow from Overview

Proposed for the public Studio host, Factory and ChatUI.

## Decision

Treat an advisor suggestion, the owner's decision and the resulting workflow
as separate records. A lost response must leave enough evidence to identify
the original attempt. Inferring consent from a chat message or retrying the
launch on reload could change an app twice.

The first revision of this opt-in Studio review protocol extends
`mozaiks.dashboard.v1`. An advisor can suggest
`confirm_recommended_workflow` or return no suggestion. Only an authenticated
committed turn and a host-authorized refinement decision can create a
protected proposal. The only supported launch is the first step
`ValueEngine` of `full_rebuild`, when the server expressly grants it for free.

## Authority and recovery

- Read the proposal at
  `/api/studio/apps/{dashboard}/advisor/{advisor}/review`. The owner chooses
  an explicit POST to `/confirm` or `/cancel` beneath that path. The only
  request fields are `action_id` and `version`. The version detects stale
  selections. It conveys no authority.
- Verify the owner, workspace, host, dashboard, target app, registry,
  advisor conversation, source build, exact revision and current eligibility.
  Keep the original conversation, build source and launched chat distinct.
  A verified stale proposal can be dismissed without granting launch rights.
  The generic decision endpoint cannot consume it.
- Persist one attempt before allocation. If a confirmation reply is lost,
  **Check status** sends the same selection to `/reconcile` by POST. If a
  cancellation reply is lost, it reads the current review by GET without
  entering a workflow. Never infer success, authorize a fresh attempt or
  promote a build on recovery. Keep unresolved attempts
  guarded. Only a proven pre-allocation stop can cancel a claimed launch.
- Use a transaction-capable MongoDB deployment for completion. Recheck the
  original artifact identities inside the transaction. Record the route and
  invalidate only the reviewed versions once. Release the guard only after
  the durable receipt is verified.

## Alternatives and reversibility

A client-selected URL or workflow ID would bypass server routing. A second
chat engine would split saved history and recovery. Keeping the existing
workflow UI preserves both. To withdraw the integration, stop admitting new
proposals, reconcile outstanding attempts and then remove the registration.
Keep receipts and saved conversations. Existing Ask and workflow links remain
supported.

This adds no paid launch route, hosted entitlement rule, collaboration policy
or provider credential to OSS. Hosts retain their own authorization policy.
