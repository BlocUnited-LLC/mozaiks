# ADR 0030. Owner-selected evidence and reviewed subscription changes

Proposed for the public runtime, reference Factory and ChatUI.

## Decision

A workflow may pause to offer an optional evidence provider before it drafts
a concept. An app may also offer a subscription upgrade in place when the
runtime refuses a gated action. Both use a server-owned reference to resume
the originating task. An evidence selection, checkout return or notification
click cannot approve a concept, publish terms or change a subscription.

## Contracts and authority

- The optional `workflow_evidence` field extends the public
  `mozaiks.platform_extensions.v1` bundle. A single installed provider prepares
  the interview reference and resolves a selected report against the same
  authenticated subject and build. Factory accepts a bounded summary and
  opaque reference. The contents are untrusted input to drafting. Without
  the extension, basic discovery and approval continue unchanged.
- The public subscription configuration remains `mozaiks.subscriptions.v2`.
  The runtime resolves implemented capabilities against the active catalog.
  The editor and subscription chat share a draft. Publication requires
  current owner authority, scope, revision and impact review. A stale
  selection requires a new quote. A return from checkout only permits
  checking access again. The original action still has to pass dispatch.
- The public managed billing v1 interface adds catalog, review and decision
  operations. Subscriber choices require an authenticated billing manager,
  a matching purchase, a current review version and an explicit POST.
  The billing service enforces eligibility, timing, consent and idempotency.
  It alone can confirm a provider change. An unverified outcome stays pending.
- The v1 generated billing module receives targeted notices through the
  authenticated fulfillment boundary. A deployment credential authorizes
  delivery only for the scoped customer. Delivery statuses distinguish
  durable inbox creation from acceptance by the email transport. A link
  opens a review and never performs a mutation.

## Alternatives and consequences

Separate checkout and research sessions lose the context needed to recheck
authority. Sending proposed terms or unverified evidence back from the
browser makes the client authoritative. Rebuilding for every plan edit
couples code deployment to pricing. The chosen design instead requires
stable identities, versioned drafts and explicit replay handling.

Publishing these generic contracts lets operators audit permission checks
and implement compatible services. The commercial boundary stays unchanged.
Provider credentials, seller operations, product pricing and proprietary
research stay with each operator. Evidence from one customer cannot be used
to authorize another customer's workflow.

## Reversibility

An operator can disable the evidence provider and retain existing reviews.
Restore pricing through a newly reviewed revision, preserving purchase
history and pending obligations. Rolling back code alone cannot reverse a
provider transaction or recall a delivered message. Existing generated apps
need the matching billing module and UI before enabling the new operations.

See [customer plans](../architecture/mozaiksai/subscription-pricing-catalog.md),
[provider operations](../architecture/modules-systems/mozaikspay-provider-contract.md)
and [delivery receipts](../architecture/app/subscriber-price-notices.md).
