// Reusable plan journey checks for any subscription app, provider-neutral.
//
//   assertEveryControlAnswers(page, options)  every enabled control answers visibly
//   runPlanJourney({ page, plan, actor, steps })  pay -> access -> cancel -> period end -> no access
//   planStateFixtures(catalog)  the five pricing states a page must handle
//
// `page` is a Playwright Page. The answer rule lives in control-answer-probe.js,
// which the Python Factory validation injects too.
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

export const PROBE_PATH = path.join(path.dirname(fileURLToPath(import.meta.url)), 'control-answer-probe.js');
const PROBE_SOURCE = fs.readFileSync(PROBE_PATH, 'utf8');

export const PLAN_JOURNEY_RECEIPT_SCHEMA = 'mozaiks.plan_journey.v1';

async function injectProbe(page) {
  await page.evaluate(PROBE_SOURCE);
}

// How long a page must stay unchanged to count as rendered (see readSettled).
const QUIET_MS = 1000;
// How long no request may be in flight for the network to count as quiet.
const NETWORK_QUIET_MS = 500;

function sleep(page, ms) {
  return page.waitForTimeout(ms);
}

async function readProbe(page, fn, ...args) {
  return page.evaluate(([name, values]) => globalThis.__mozaiksControlProbe[name](...values), [fn, args]);
}

/**
 * Click every enabled control under `root` and require a visible answer.
 *
 * Within `timeout` ms (default 1500) each click must produce a navigation, an
 * on-screen dialog or result panel holding the focused element, or an on-screen
 * focused role=status / role=alert; a selected tab or toggled disclosure
 * answers in place. A busy (aria-busy) status is provisional: the harness then
 * waits up to `settle` ms (default 10000) for the final answer. A disabled
 * control must show its reason through aria-describedby.
 *
 * The page is reset before every click: `reset(page)` when given, otherwise
 * `page.goto(<url at call time>)`; `prepare(page)` then runs (sign in, open a
 * menu). Controls on every tab of the root are covered, each identified by its
 * tab and position, so same-label controls are checked separately.
 * `exclude(control)` may skip a control, for example a sign-out link; it
 * receives { index, name, kind, disabled, reason, inTabpanel }.
 *
 * A state (the first view, each tab) is read once it has settled: the network
 * quiet and the document unchanged for 1 s, within `settle` ms. A page must
 * render its controls by then; one that changes later is read as it was. A
 * root with no control at all fails.
 *
 * Throws an Error listing every control that did not answer (error.failures).
 * Resolves to { root, answered: [{ name, index, tab, answer }], skipped: [{ name, index, why }] }.
 */
export async function assertEveryControlAnswers(page, options = {}) {
  // The page's requests in flight. Playwright's networkidle is a load state reached once per
  // navigation, so it never sees a request that a later click (a tab loading its panel) starts.
  const net = { inflight: new Set(), changedAt: Date.now() };
  const onRequest = (request) => { net.inflight.add(request); net.changedAt = Date.now(); };
  const onDone = (request) => { net.inflight.delete(request); net.changedAt = Date.now(); };
  page.on('request', onRequest);
  page.on('requestfinished', onDone);
  page.on('requestfailed', onDone);
  try {
    return await checkEveryControl(page, net, options);
  } finally {
    page.off('request', onRequest);
    page.off('requestfinished', onDone);
    page.off('requestfailed', onDone);
  }
}

async function checkEveryControl(page, net, {
  root = 'main',
  timeout = 1500,
  settle = 10000,
  reset,
  prepare,
  exclude,
} = {}) {
  const startUrl = page.url();
  const restart = async () => {
    net.inflight.clear(); // a reset abandons the previous page's requests
    net.changedAt = Date.now();
    if (reset) await reset(page);
    else await page.goto(startUrl, { waitUntil: 'domcontentloaded' });
    if (prepare) await prepare(page);
    await injectProbe(page);
  };

  // No request in flight, and none started or ended, for NETWORK_QUIET_MS.
  const networkQuiet = () => net.inflight.size === 0 && Date.now() - net.changedAt >= NETWORK_QUIET_MS;

  // A state's controls are read once it has settled: at the moment of reading,
  // no request has been in flight for NETWORK_QUIET_MS and nothing in the
  // document has changed for QUIET_MS (the probe's quiet()). A request that
  // starts while the document settles sends the read round again. The network
  // is waited for at most 3 s in all (pages that never go quiet), everything
  // within `settle` ms (or by `until`). A state with no control yet keeps
  // waiting until then.
  const readSettled = async (until) => {
    const deadline = until ?? Date.now() + Math.max(settle, 0);
    const networkCap = Date.now() + Math.max(Math.min(deadline - Date.now(), 3000), 0);
    for (;;) {
      while (!networkQuiet() && Date.now() < networkCap) await page.waitForTimeout(50);
      const left = deadline - Date.now();
      if (left > 0) await readProbe(page, 'quiet', Math.min(QUIET_MS, left), left);
      if (!networkQuiet() && Date.now() < networkCap && Date.now() < deadline) continue;
      const current = await readProbe(page, 'list', root);
      if (current.length || Date.now() >= deadline) return current;
      await page.waitForTimeout(100);
    }
  };

  // Tab states: the initial view, then each tab that is not selected at start.
  // Tabs and controls are identified by position, never by label, so two
  // controls with the same text are checked separately.
  await restart();
  const initial = await readSettled();
  if (!initial.length) {
    const error = new Error(`Controls that did not answer visibly:\n- no control found under ${root}`);
    error.failures = [`no control found under ${root}`];
    throw error;
  }
  const tabs = initial.filter((item) => item.kind === 'tab' && !item.selected && !item.disabled);

  const answered = [];
  const skipped = [];
  const failures = [];
  const describe = (item, tab) => `"${item.name}" (control ${item.index}${tab ? `, tab "${tab.name}"` : ''})`;
  const same = (a, b) => a && b && a.index === b.index && a.name === b.name && a.kind === b.kind;
  const shapeOf = (list) => JSON.stringify(list.map(({ index, name, kind }) => [index, name, kind]));
  // After a reset, the state settles again (as readSettled) and a control is
  // taken only once the page shows the same controls in the same places as the
  // settled state it came from, so a page still rendering never lends one
  // control's position to another. Until `settle` runs out; then it has
  // changed between resets.
  const findAfterReset = async (state, wanted) => {
    const want = shapeOf(state);
    const deadline = Date.now() + Math.max(settle, 0);
    for (;;) {
      // Every snapshot taken is itself settled, so a placeholder briefly in the
      // right shape is never accepted.
      const current = await readSettled(deadline);
      if (shapeOf(current) === want) return current.find((item) => same(item, wanted));
      if (Date.now() >= deadline) return undefined;
    }
  };

  // Reset and open the tab state (each click starts from a fresh page).
  const visit = async (tab) => {
    await restart();
    if (tab) {
      const current = await findAfterReset(initial, tab);
      if (!current) throw new Error(`Tab "${tab.name}" changed between resets`);
      await page.locator(`[data-mozaiks-control="${current.index}"]`).click({ timeout: 5000 });
    }
  };

  for (const tab of [null, ...tabs]) {
    // The controls to check: the settled first view, or the tab state once it
    // has settled after its tab was clicked.
    let controls = initial;
    if (tab) {
      await visit(tab);
      controls = await readSettled();
    }
    for (const item of controls) {
      if (item.kind === 'tab') continue; // Tabs answer in the loop below.
      // Controls outside the tab panels were covered in the initial view.
      if (tab && !item.inTabpanel) continue;
      if (exclude?.(item)) {
        skipped.push({ name: item.name, index: item.index, why: 'excluded' });
        continue;
      }
      if (item.disabled) {
        if (!item.reason) failures.push(`${describe(item, tab)} is disabled without a visible reason (aria-describedby)`);
        else skipped.push({ name: item.name, index: item.index, why: `disabled: ${item.reason}` });
        continue;
      }
      await visit(tab);
      const target = await findAfterReset(controls, item);
      if (!target) {
        failures.push(`${describe(item, tab)} changed between resets`);
        continue;
      }
      const result = await clickAndClassify(page, target, { timeout, settle });
      if (result.answer) answered.push({ name: item.name, index: item.index, tab: tab?.name ?? null, answer: result.answer });
      else failures.push(`${describe(item, tab)} did not answer: ${result.reason}`);
    }
  }

  // Every selectable tab must answer in place too.
  for (const tab of tabs) {
    await visit(null);
    const target = await findAfterReset(initial, tab);
    const result = target ? await clickAndClassify(page, target, { timeout, settle }) : { reason: 'tab missing' };
    if (result.answer) answered.push({ name: tab.name, index: tab.index, tab: null, answer: result.answer });
    else failures.push(`tab ${describe(tab, null)} did not answer: ${result.reason}`);
  }
  // Leave the page where it started.
  await restart().catch(() => {});

  if (failures.length) {
    const error = new Error(`Controls that did not answer visibly:\n- ${failures.join('\n- ')}`);
    error.failures = failures;
    throw error;
  }
  return { root, answered, skipped };
}

async function clickAndClassify(page, control, { timeout, settle, clickTimeout = 5000 }) {
  const startUrl = page.url();
  let navigated = false;
  const onRequest = (request) => {
    if (request.isNavigationRequest() && request.frame() === page.mainFrame()) navigated = true;
  };
  const onPopup = () => { navigated = true; };
  page.on('request', onRequest);
  page.on('popup', onPopup);
  try {
    await readProbe(page, 'arm', control.index);
    try {
      await page.locator(`[data-mozaiks-control="${control.index}"]`).click({ timeout: clickTimeout });
    } catch {
      return { answer: null, reason: 'could not be clicked: not visible, enabled and stable' };
    }
    const started = Date.now();
    let pendingText = null;
    let last = { answer: null, reason: 'nothing happened' };
    for (;;) {
      if (navigated || page.url() !== startUrl) return { answer: 'navigation' };
      try {
        last = await readProbe(page, 'classify', control.index);
      } catch {
        // The document unloaded: only a navigation does that.
        if (navigated || page.url() !== startUrl) return { answer: 'navigation' };
        last = { answer: null, reason: 'the page context was lost without a navigation' };
      }
      if (last.answer && !last.pending) return last;
      if (last.pending) pendingText = last.text || pendingText;
      const limit = pendingText ? settle : timeout;
      if (Date.now() - started > limit) {
        return {
          answer: null,
          reason: pendingText ? `still pending after ${settle} ms ("${pendingText}")` : last.reason || 'no answer',
        };
      }
      await sleep(page, 50);
    }
  } finally {
    page.off('request', onRequest);
    page.off('popup', onPopup);
  }
}

function now() {
  return new Date().toISOString();
}

function granted(value) {
  if (typeof value === 'boolean') return value;
  if (value && typeof value === 'object' && typeof value.granted === 'boolean') return value.granted;
  throw new Error('readAccess must return a boolean or { granted: boolean }');
}

/**
 * Drive one plan through its life and return a receipt.
 *
 * steps (each async, receives { page, plan, actor, phase }):
 *   pay                   complete the purchase (host-specific: provider test card, stub, a person)
 *   readAccess            -> boolean | { granted, ...detail } for the plan's access right now
 *   cancel                cancel at period end
 *   advancePastPeriodEnd  move time past the paid period (test clock, fixture clock)
 * A step set to null is recorded as skipped and the verdict is "incomplete".
 *
 * Expected access: before pay false, after pay true, after cancel still true
 * (the plan runs to period end), after period end false. Step failures are
 * recorded, never thrown; invalid arguments throw.
 *
 * Receipt: { schema: 'mozaiks.plan_journey.v1', plan_id, actor, started_at,
 *   finished_at, verdict: 'passed'|'failed'|'incomplete', failure?: { step, message },
 *   steps: [{ name, phase?, ok, at, url?, expected?, granted?, detail? , skipped? }] }
 */
export async function runPlanJourney({ page, plan, actor, steps } = {}) {
  if (!plan || typeof plan.plan_id !== 'string' || !plan.plan_id) throw new TypeError('plan.plan_id is required');
  if (!steps || typeof steps !== 'object') throw new TypeError('steps are required');
  for (const name of ['pay', 'cancel', 'advancePastPeriodEnd', 'readAccess']) {
    if (steps[name] !== null && typeof steps[name] !== 'function') {
      throw new TypeError(`steps.${name} must be a function or null`);
    }
  }
  if (typeof steps.readAccess !== 'function') throw new TypeError('steps.readAccess is required');

  const receipt = {
    schema: PLAN_JOURNEY_RECEIPT_SCHEMA,
    plan_id: plan.plan_id,
    actor: typeof actor === 'string' ? actor : actor?.id ?? actor?.name ?? null,
    started_at: now(),
    finished_at: null,
    verdict: 'passed',
    steps: [],
  };
  const url = () => {
    try { return page?.url?.() ?? null; } catch { return null; }
  };
  const fail = (step, error) => {
    if (receipt.verdict !== 'failed') {
      receipt.verdict = 'failed';
      receipt.failure = { step, message: String(error?.message || error).slice(0, 300) };
    }
  };

  const access = async (phase, expected) => {
    const entry = { name: 'readAccess', phase, expected, ok: false, at: null };
    receipt.steps.push(entry);
    try {
      const value = await steps.readAccess({ page, plan, actor, phase });
      entry.granted = granted(value);
      if (value && typeof value === 'object') entry.detail = { ...value };
      entry.ok = entry.granted === expected;
      if (!entry.ok) fail(`readAccess:${phase}`, `access was ${entry.granted ? 'granted' : 'denied'}, expected ${expected ? 'granted' : 'denied'}`);
    } catch (error) {
      fail(`readAccess:${phase}`, error);
    }
    entry.at = now();
    entry.url = url();
    return entry.ok;
  };

  const act = async (name) => {
    const entry = { name, ok: false, at: null };
    receipt.steps.push(entry);
    if (steps[name] === null) {
      entry.skipped = true;
      entry.at = now();
      if (receipt.verdict === 'passed') receipt.verdict = 'incomplete';
      return false;
    }
    try {
      const detail = await steps[name]({ page, plan, actor, phase: name });
      if (detail !== undefined) entry.detail = detail;
      entry.ok = true;
    } catch (error) {
      fail(name, error);
    }
    entry.at = now();
    entry.url = url();
    return entry.ok;
  };

  if (await access('before_pay', false) && await act('pay') && await access('after_pay', true)) {
    if (await act('cancel') && await access('after_cancel', true)) {
      if (await act('advancePastPeriodEnd')) await access('after_period_end', false);
    }
  }
  receipt.finished_at = now();
  return receipt;
}

/**
 * The five states a pricing page must answer, built from a catalog
 * ({ plans: [{ plan_id, label, price? }], default_plan_id? }).
 *
 * Each fixture: { id, label, signed_in, sales_open, checkout, expect, catalog }
 *   checkout: what the host's checkout call returns in this state, provider-neutral:
 *     { result: 'sign_in' | 'closed' | 'opened' | 'dry_run' | 'error', status?, error_code? }
 *   expect: the visible answer a plan button must give: { outcome, role }
 *     outcome: 'navigate' | 'panel' | 'checkout' | 'error'; role: the focused element's role.
 *   catalog: a deep copy with each paid plan's `sale` state for that fixture.
 */
export function planStateFixtures(catalog) {
  const plans = Array.isArray(catalog?.plans) ? catalog.plans.filter((plan) => plan && plan.plan_id) : [];
  if (plans.length === 0) throw new TypeError('catalog.plans must list at least one plan');
  const paid = plans.filter((plan) => plan.price || plan.price_display);
  if (paid.length === 0) throw new TypeError('catalog must include a paid plan');
  const copy = (sale) => ({
    ...structuredClone(catalog),
    plans: plans.map((plan) => ((plan.price || plan.price_display) ? { ...structuredClone(plan), sale } : structuredClone(plan))),
  });
  return [
    {
      id: 'signed_out',
      label: 'Signed out',
      signed_in: false,
      sales_open: true,
      checkout: { result: 'sign_in', status: 401 },
      expect: { outcome: 'panel', role: 'region' },
      catalog: copy('open'),
    },
    {
      id: 'sales_closed',
      label: 'Signed in, sales closed',
      signed_in: true,
      sales_open: false,
      checkout: { result: 'closed', error_code: 'PLAN_UNAVAILABLE' },
      expect: { outcome: 'panel', role: 'region' },
      catalog: copy('closed'),
    },
    {
      id: 'sales_open',
      label: 'Signed in, sales open',
      signed_in: true,
      sales_open: true,
      checkout: { result: 'opened' },
      expect: { outcome: 'checkout', role: 'dialog' },
      catalog: copy('open'),
    },
    {
      id: 'dry_run',
      label: 'Dry run',
      signed_in: true,
      sales_open: true,
      checkout: { result: 'dry_run' },
      expect: { outcome: 'checkout', role: 'dialog' },
      catalog: copy('dry_run'),
    },
    {
      id: 'error',
      label: 'Error',
      signed_in: true,
      sales_open: true,
      checkout: { result: 'error', status: 503 },
      expect: { outcome: 'error', role: 'alert' },
      catalog: copy('open'),
    },
  ];
}
