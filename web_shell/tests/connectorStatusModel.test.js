// A saved key is not a working connection. Studio must not list a service as
// connected when the last check of its connector found it cannot work.
import assert from "node:assert/strict";
import path from "node:path";
import test from "node:test";
import { fileURLToPath, pathToFileURL } from "node:url";

const pages = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../factory_app/app/admin/pages");
const model = await import(pathToFileURL(path.join(pages, "connectorStatusModel.js")).href);
const {
  checkOutcome,
  checkProblemMessage,
  connectorCredentialState,
  connectorVerdict,
  displayTone,
  failedCheckReason,
  hasFailedCheck,
  integrationGroup,
  isRejected,
  lastCheckDisplay,
  needsAttention,
  saveAndCheckConnector,
  statusLabel,
  withConnectorOverlay,
} = model;

// A catalog row from workspace_integrations.list_integrations.
const item = (overrides = {}) => ({ id: "anthropic", name: "Anthropic", category: "llms", status: "missing", app_usage_count: 0, ...overrides });

// A saved connector as list_workspace_connectors returns it. The health
// records below were captured from a running Studio.
const savedConnector = (health = {}, overrides = {}) => ({
  service: "anthropic",
  ready: true,
  status: "active",
  lifecycle_status: "active",
  secret_available: true,
  secret_storage: "mongo",
  health: { status: "pending_validation", message: null, error_code: null, health_check_supported: true, ...health },
  ...overrides,
});
// The provider answered and refused the key.
const REFUSED = { status: "unhealthy", message: "Anthropic credential is invalid or has insufficient permissions.", error_code: "auth_failed" };
// The service needs two values and one was saved. The check says so in
// error_code and leaves status alone, and the connector stays `ready`.
const INCOMPLETE_VALUES = {
  status: "pending_validation",
  message: "Connector has required configuration; run its provider health check before use.",
  error_code: "missing_credentials",
};
// The provider could not be reached. Nothing is known about the key.
const UNREACHABLE = { status: "unknown", message: "Could not reach the provider.", error_code: "timeout" };

const classify = (catalogRow, connector) => {
  const merged = withConnectorOverlay(catalogRow, connector);
  return { group: integrationGroup(merged), label: statusLabel(merged.status, merged), tone: displayTone(merged) };
};

test("what a health record says", () => {
  assert.equal(checkOutcome({ status: "healthy" }), "passed");
  assert.equal(checkOutcome(REFUSED), "failed");
  assert.equal(checkOutcome(INCOMPLETE_VALUES), "failed");
  assert.equal(checkOutcome({ status: "unknown", error_code: "missing_api_base" }), "failed");
  // A malformed value is reported as unhealthy by the server.
  assert.equal(checkOutcome({ status: "unhealthy", error_code: "invalid_key_format" }), "failed");
  assert.equal(checkOutcome(UNREACHABLE), "inconclusive");
  // Codes that may be transient say nothing about the saved values.
  for (const code of ["connection_error", "unexpected_status", "secret_unavailable", "ratelimited", "service_unavailable"]) {
    assert.equal(checkOutcome({ status: "unknown", error_code: code }), "inconclusive", code);
  }
  // A database provider reports a connection error as unhealthy: that is a failure.
  assert.equal(checkOutcome({ status: "unhealthy", error_code: "connection_error" }), "failed");
  assert.equal(checkOutcome({ status: "pending_validation", error_code: null }), "none");
  assert.equal(checkOutcome(null), "none");
});

test("a saved key whose check passed, or has not run yet, is connected", () => {
  assert.deepEqual(classify(item(), savedConnector({ status: "healthy" })), { group: "connected", label: "Connected", tone: "success" });
  assert.deepEqual(classify(item(), savedConnector()), { group: "connected", label: "Connected", tone: "success" });
});

test("a saved key the provider refused is not listed as connected", () => {
  const connector = savedConnector(REFUSED);
  assert.equal(hasFailedCheck(connector), true);
  assert.equal(isRejected(connector), true);
  assert.deepEqual(classify(item(), connector), { group: "attention", label: "Check failed", tone: "destructive" });
  assert.equal(needsAttention(item(), connector), true);
});

test("a connector whose check found values missing is not listed as connected", () => {
  // The server still calls this connector ready.
  const connector = savedConnector(INCOMPLETE_VALUES);
  assert.equal(hasFailedCheck(connector), true);
  assert.equal(isRejected(connector), false);
  assert.deepEqual(classify(item(), connector), { group: "attention", label: "Check failed", tone: "destructive" });
});

test("a provider that could not be reached does not change the list", () => {
  const connector = savedConnector(UNREACHABLE);
  assert.equal(hasFailedCheck(connector), false);
  assert.deepEqual(classify(item(), connector), { group: "connected", label: "Connected", tone: "success" });
});

test("a connector the owner has fixed is connected again", () => {
  // The record after a later check that found nothing wrong but can only
  // confirm the shape of the values (it answers `configured`, stored as
  // pending_validation). The server clears the earlier error code.
  const fixed = savedConnector({
    status: "pending_validation",
    message: "Connector has required configuration; run its provider health check before use.",
    error_code: null,
  });
  assert.equal(checkOutcome(fixed.health), "none");
  assert.deepEqual(classify(item(), fixed), { group: "connected", label: "Connected", tone: "success" });
  assert.equal(connectorCredentialState(fixed), "ok");
  // The response to that same check reports no problem, after a save or a test.
  assert.equal(checkProblemMessage({ status: "unknown", error_code: null, message: "Credentials are present." }, "Google"), null);
});

test("a failed check is not hidden by an environment variable or an incomplete connector", () => {
  // The service is also configured by an environment variable (status
  // configured), and the saved connector is not ready.
  const notReady = savedConnector(REFUSED, { ready: false, lifecycle_status: null });
  assert.deepEqual(classify(item({ status: "configured" }), notReady), { group: "attention", label: "Check failed", tone: "destructive" });
  // Without a failed check, an incomplete connector leaves the environment status in place.
  const incomplete = savedConnector({}, { ready: false, lifecycle_status: null });
  assert.deepEqual(classify(item({ status: "configured" }), incomplete), { group: "connected", label: "Connected", tone: "success" });
});

test("the other states keep their lists and labels", () => {
  // Expiring soon: still needs attention, and is no longer labelled "Available".
  assert.deepEqual(
    classify(item(), savedConnector({ status: "healthy" }, { lifecycle_status: "expiring", days_until_expiry: 3 })),
    { group: "attention", label: "Expiring soon", tone: "warning" },
  );
  // Expired outranks a failed check.
  assert.equal(classify(item(), savedConnector(REFUSED, { ready: false, lifecycle_status: "expired" })).group, "attention");
  // Saved but incomplete.
  assert.deepEqual(classify(item({ status: "partial" }), null), { group: "attention", label: "Needs setup", tone: "warning" });
  // Nothing saved, an app depends on it.
  assert.deepEqual(classify(item({ app_usage_count: 2 }), null), { group: "attention", label: "Needs setup", tone: "destructive" });
  // Nothing saved, nothing depends on it.
  assert.deepEqual(classify(item(), null), { group: "available", label: "Available", tone: "default" });
  // Configured by an environment variable, no saved connector.
  assert.deepEqual(classify(item({ status: "configured" }), null), { group: "connected", label: "Connected", tone: "success" });
});

test("every service lands in exactly one list", () => {
  const rows = [
    withConnectorOverlay(item({ id: "a" }), savedConnector({ status: "healthy" })),
    withConnectorOverlay(item({ id: "b" }), savedConnector(REFUSED)),
    withConnectorOverlay(item({ id: "c", app_usage_count: 1 }), null),
    withConnectorOverlay(item({ id: "d" }), null),
  ];
  assert.deepEqual(rows.map((row) => `${row.id}:${integrationGroup(row)}`), ["a:connected", "b:attention", "c:attention", "d:available"]);
});

test("whether a connector can be used", () => {
  assert.equal(connectorCredentialState(null), "missing");
  assert.equal(connectorCredentialState({ secret_available: false, ready: false }), "missing");
  assert.equal(connectorCredentialState(savedConnector({ status: "healthy" })), "ok");
  assert.equal(connectorCredentialState(savedConnector()), "ok");
  assert.equal(connectorCredentialState(savedConnector(REFUSED)), "check_failed");
  assert.equal(connectorCredentialState(savedConnector(INCOMPLETE_VALUES)), "check_failed");
  // A credential is saved but the server says setup is not complete.
  assert.equal(connectorCredentialState(savedConnector({}, { ready: false, lifecycle_status: null })), "incomplete");
  assert.equal(connectorCredentialState(savedConnector({ status: "healthy" }, { lifecycle_status: "expired" })), "expired");
  // An older response without `ready` is not called incomplete.
  const { ready, ...withoutReady } = savedConnector({ status: "healthy" });
  assert.equal(ready, true);
  assert.equal(connectorCredentialState(withoutReady), "ok");
});

test("what the owner is told about the check that follows a save", () => {
  assert.equal(
    checkProblemMessage(REFUSED, "Anthropic"),
    "The key was saved, but the check with Anthropic failed: Anthropic credential is invalid or has insufficient permissions.",
  );
  assert.equal(
    checkProblemMessage({ status: "unknown", error_code: "missing_credentials", message: "Twilio requires both TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN." }, "Twilio"),
    "The key was saved, but the check with Twilio failed: Twilio requires both TWILIO_ACCOUNT_SID and TWILIO_AUTH_TOKEN.",
  );
  assert.equal(checkProblemMessage({ status: "unhealthy" }, ""), "The key was saved, but the check with the provider failed.");
  assert.equal(
    checkProblemMessage(UNREACHABLE, "Anthropic"),
    "The key was saved, but Anthropic could not be checked: Could not reach the provider. Use Test connection to try again.",
  );
  // A check that passed, or reported nothing, is not a problem.
  assert.equal(checkProblemMessage({ status: "healthy" }, "Anthropic"), null);
  assert.equal(checkProblemMessage({ status: "pending_validation" }, "Anthropic"), null);
  assert.equal(checkProblemMessage(null, "Anthropic"), null);
});

test("one verdict per connector for both app pages", () => {
  // The shapes the server sends on both app connection lists.
  const cases = [
    [savedConnector(REFUSED), "Check failed", "destructive"],
    [savedConnector(INCOMPLETE_VALUES), "Check failed", "destructive"],
    [savedConnector({ status: "healthy" }, { lifecycle_status: "expired", ready: false }), "Expired", "destructive"],
    [savedConnector(), "Ready", "success"],
    [savedConnector({ status: "healthy" }), "Ready", "success"],
    [savedConnector(UNREACHABLE), "Ready", "success"],
    // A connection record saved without a credential.
    [{ service: "crm", status: "metadata_only", lifecycle_status: "metadata_only", ready: false, secret_available: false, health: {} }, "Needs secret", "warning"],
    // A credential saved, setup not complete: the stored status still says "active".
    [savedConnector({ status: "not_configured" }, { ready: false }), "Needs setup", "warning"],
  ];
  for (const [connector, pill, tone] of cases) {
    const verdict = connectorVerdict(connector);
    assert.deepEqual([verdict.pill, verdict.tone], [pill, tone], JSON.stringify(connector));
  }
  assert.equal(connectorVerdict(savedConnector(REFUSED)).detail, "Anthropic credential is invalid or has insufficient permissions.");
});

test("a retry hint names the button the page has", () => {
  assert.equal(
    checkProblemMessage(UNREACHABLE, "Mail", { afterSave: false, retryAction: "Check status" }),
    "Mail could not be checked: Could not reach the provider. Use Check status to try again.",
  );
});

test("Test connection reports what the check found, without claiming a save", () => {
  assert.equal(
    checkProblemMessage(REFUSED, "Anthropic", { afterSave: false }),
    "The check with Anthropic failed: Anthropic credential is invalid or has insufficient permissions.",
  );
  assert.equal(
    checkProblemMessage(UNREACHABLE, "Anthropic", { afterSave: false }),
    "Anthropic could not be checked: Could not reach the provider. Use Test connection to try again.",
  );
  assert.equal(checkProblemMessage({ status: "healthy" }, "Anthropic", { afterSave: false }), null);
});

test("the panel's last-check block agrees with the status beside it", () => {
  const word = (status) => `[${status}]`;
  // Values missing: the stored status is still pending_validation. Showing it
  // next to "Check failed" would contradict it.
  assert.deepEqual(lastCheckDisplay(savedConnector(INCOMPLETE_VALUES), { statusLabel: word }), {
    label: "Failed",
    tone: "destructive",
    message: "The check found required values missing. Use Test connection to see which.",
  });
  // The provider's own answer is shown as it is.
  assert.deepEqual(lastCheckDisplay(savedConnector(REFUSED), { statusLabel: word }), {
    label: "[unhealthy]",
    tone: "destructive",
    message: "Anthropic credential is invalid or has insufficient permissions.",
  });
  assert.deepEqual(lastCheckDisplay(savedConnector({ status: "healthy", message: "Key is valid." }), { statusLabel: word }), {
    label: "[healthy]",
    tone: "success",
    message: "Key is valid.",
  });
});

test("the stored record gives a reason only when the provider gave one", () => {
  assert.equal(failedCheckReason(savedConnector(REFUSED)), "Anthropic credential is invalid or has insufficient permissions.");
  // Values missing: the stored message is a generic status line, not a reason.
  assert.equal(failedCheckReason(savedConnector(INCOMPLETE_VALUES)), "");
  assert.equal(failedCheckReason(savedConnector({ status: "healthy", message: "ok" })), "");
  assert.equal(failedCheckReason(null), "");
});

// The page's save flow, with the page's three calls replaced by recorders.
function flow({ saveResult = { success: true, health_check_supported: true }, health = { status: "healthy" }, saveError = null, checkError = null }) {
  const calls = [];
  return {
    calls,
    steps: {
      displayName: "Anthropic",
      save: async () => { calls.push("save"); if (saveError) throw saveError; return saveResult; },
      check: async () => { calls.push("check"); if (checkError) throw checkError; return health; },
      reload: async () => { calls.push("reload"); },
    },
  };
}

test("a save asks the provider before it reloads the list", async () => {
  const accepted = flow({});
  assert.deepEqual(await saveAndCheckConnector(accepted.steps), { problem: null });
  // The reload must come after the check, or the list is read before the result exists.
  assert.deepEqual(accepted.calls, ["save", "check", "reload"]);

  const refused = flow({ health: REFUSED });
  assert.deepEqual(await saveAndCheckConnector(refused.steps), {
    problem: "The key was saved, but the check with Anthropic failed: Anthropic credential is invalid or has insufficient permissions.",
  });
  assert.deepEqual(refused.calls, ["save", "check", "reload"]);
});

test("a save for a service with no health check does not call one", async () => {
  const unchecked = flow({ saveResult: { success: true, health_check_supported: false } });
  assert.deepEqual(await saveAndCheckConnector(unchecked.steps), { problem: null });
  assert.deepEqual(unchecked.calls, ["save", "reload"]);
});

test("a check that cannot run is reported, not treated as success", async () => {
  const broken = flow({ checkError: new Error("502 Bad Gateway") });
  assert.deepEqual(await saveAndCheckConnector(broken.steps), {
    problem: "The key was saved, but the check with Anthropic could not run. Use Test connection to try again.",
  });
  assert.deepEqual(broken.calls, ["save", "check", "reload"]);
});

test("a refused save reloads the list and reports the refusal", async () => {
  const refusal = new Error("The key could not be stored.");
  const refused = flow({ saveError: refusal });
  await assert.rejects(() => saveAndCheckConnector(refused.steps), refusal);
  // No check for a key that was not stored; the list is still refreshed.
  assert.deepEqual(refused.calls, ["save", "reload"]);
});

const { appAttentionCount, appIntegrationItems } =
  await import(pathToFileURL(path.join(pages, "appIntegrationCatalog.js")).href);

test("app cards combine a requirement and its connection without borrowing workspace status", () => {
  const details = {
    connectors: [
      { service: "mailer", display_name: "Member reminders", ready: true, secret_available: true },
      { service: "custom", ready: true, secret_available: true, health: { status: "unhealthy" } },
    ],
    declarations: [
      { service: "mailer", catalog_id: "postmark", purpose: "Send reminders", removable: true },
      { service: "stripe", catalog_id: "stripe", workspace_status: "configured", optional: false },
      { service: "slack", optional: true },
    ],
    catalog: [
      { id: "postmark", name: "Postmark", category: "email" },
      { id: "stripe", name: "Stripe", category: "payments" },
      { id: "future", name: "Future", category: "storage", status: "configured" },
    ],
  };
  const rows = appIntegrationItems(details);
  assert.deepEqual(rows.map(item => item.id), ["mailer", "stripe", "slack", "custom", "future"]);
  assert.deepEqual(rows.map(integrationGroup), ["connected", "attention", "available", "attention", "available"]);
  assert.equal(rows[0].category, "email");
  assert.equal(rows[0].name, "Member reminders");
  assert.equal(rows[0].description, "Send reminders");
  assert.ok(rows[0].requirements[0].removable);
  assert.equal(rows[3].verdict.pill, "Check failed");
  assert.equal(appAttentionCount(details), 2);
});

test("app attention includes expiring connections and failed checks take priority", () => {
  const details = {
    connectors: [
      savedConnector({ status: "healthy" }, { lifecycle_status: "expiring" }),
      savedConnector(REFUSED, { service: "payment", lifecycle_status: "expiring" }),
    ],
    declarations: [],
    catalog: [],
  };
  const [expiring, refused] = appIntegrationItems(details);
  assert.equal(integrationGroup(expiring), "attention");
  assert.equal(statusLabel(expiring.status, expiring), "Expiring soon");
  assert.equal(integrationGroup(refused), "attention");
  assert.equal(refused.verdict.pill, "Check failed");
  assert.equal(appAttentionCount(details), 2);
});

test("two declared services sharing a provider keep separate app statuses", () => {
  const rows = appIntegrationItems({
    connectors: [savedConnector({ status: "healthy" }, { service: "receipts" })],
    declarations: [
      { service: "receipts", catalog_id: "postmark" },
      { service: "alerts", catalog_id: "postmark", optional: false },
    ],
    catalog: [{ id: "postmark", name: "Postmark", category: "email" }],
  });
  assert.deepEqual(rows.map(row => row.id), ["receipts", "alerts"]);
  assert.deepEqual(rows.map(row => row.name), ["receipts", "alerts"]);
  assert.deepEqual(rows.map(integrationGroup), ["connected", "attention"]);
  assert.equal(rows[1].connector, undefined);
  assert.equal(rows[1].requirements[0].service, "alerts");
});

test("duplicate app connection names show both service IDs even across status groups", () => {
  const rows = appIntegrationItems({
    connectors: [savedConnector({ status: "healthy" }, { service: "receipts", display_name: "Postmark" })],
    declarations: [
      { service: "receipts", catalog_id: "postmark" },
      { service: "alerts", catalog_id: "postmark", display_name: "Postmark" },
      { service: "support", catalog_id: "postmark", display_name: "Support" },
    ],
    catalog: [{ id: "postmark", name: "Postmark", category: "email" }],
  });
  assert.deepEqual(rows.map(row => row.name), ["Postmark", "Postmark", "Support"]);
  assert.deepEqual(rows.filter(row => row.showServiceId).map(row => row.id), ["receipts", "alerts"]);
  assert.deepEqual(rows.map(integrationGroup), ["connected", "attention", "attention"]);
});

test("app requirements use the saved service key and keep their original removal IDs", () => {
  const declarations = [
    { service: "Mail Relay", catalog_id: "mailer", removable: true, optional: true },
    { service: "mail_relay", catalog_id: "mailer", removable: false, optional: false },
  ];
  const details = {
    connectors: [savedConnector({ status: "healthy" }, { service: "mail_relay" })],
    declarations,
    catalog: [{ id: "mailer", name: "Mailer", category: "email" }],
  };
  const rows = appIntegrationItems(details);
  assert.deepEqual(rows.map(row => row.id), ["mail_relay"]);
  assert.equal(appAttentionCount(details), 0);
  assert.deepEqual(rows[0].requirements, declarations);
  assert.equal(appAttentionCount({ ...details, connectors: [] }), 1);
  const [single] = appIntegrationItems({ ...details, declarations: declarations.slice(0, 1) });
  assert.equal(single.id, "mail_relay");
  assert.equal(single.requirements[0].service, "Mail Relay");
  assert.equal(integrationGroup(single), "connected");
});
