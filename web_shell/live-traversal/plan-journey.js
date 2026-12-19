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
 * menu). Controls on every tab of the root are covered. `exclude(control)`
 * may skip controls by name, for example a sign-out link.
 *
 * Throws an Error listing every control that did not answer. Resolves to
 * { root, answered: [{ name, tab, answer }], skipped: [{ name, why }] }.
 */
export async function assertEveryControlAnswers(page, {
  root = 'main',
  timeout = 1500,
  settle = 10000,
  reset,
  prepare,
  exclude,
} = {}) {
  const startUrl = page.url();
  const restart = async () => {
    if (reset) await reset(page);
    else await page.goto(startUrl, { waitUntil: 'domcontentloaded' });
    if (prepare) await prepare(page);
    await injectProbe(page);
  };

  // Tab states: the initial view, then each tab that is not selected at start.
  await restart();
  const initial = await readProbe(page, 'list', root);
  const tabStates = [null, ...initial.filter((item) => item.kind === 'tab' && !item.selected && !item.disabled)
    .map((item) => item.name)];

  const answered = [];
  const skipped = [];
  const failures = [];
  const seen = new Set();

  const openTab = async (tabName) => {
    if (tabName === null) return;
    const tabs = await readProbe(page, 'list', root);
    const tab = tabs.find((item) => item.kind === 'tab' && item.name === tabName);
    if (!tab) throw new Error(`Tab "${tabName}" disappeared`);
    await page.locator(`[data-mozaiks-control="${tab.index}"]`).click({ timeout: 5000 });
  };

  for (const tabName of tabStates) {
    await restart();
    await openTab(tabName);
    const controls = await readProbe(page, 'list', root);
    for (const item of controls) {
      const key = `${item.kind}:${item.name}`;
      if (item.kind === 'tab') continue; // Tabs are exercised by visiting each state.
      if (seen.has(key)) continue;
      seen.add(key);
      if (exclude?.(item)) {
        skipped.push({ name: item.name, why: 'excluded' });
        continue;
      }
      if (item.disabled) {
        if (!item.reason) failures.push(`"${item.name}" is disabled without a visible reason (aria-describedby)`);
        else skipped.push({ name: item.name, why: `disabled: ${item.reason}` });
        continue;
      }
      await restart();
      await openTab(tabName);
      const now = await readProbe(page, 'list', root);
      const target = now.find((candidate) => candidate.index === item.index && candidate.name === item.name)
        || now.find((candidate) => candidate.name === item.name && candidate.kind === item.kind);
      if (!target) {
        failures.push(`"${item.name}" could not be found again after a reset`);
        continue;
      }
      const result = await clickAndClassify(page, target, { timeout, settle });
      if (result.answer) answered.push({ name: item.name, tab: tabName, answer: result.answer });
      else failures.push(`"${item.name}"${tabName ? ` (tab ${tabName})` : ''} did not answer: ${result.reason}`);
    }
  }
  // Leave the page where it started.
  await restart().catch(() => {});

  // Every selectable tab must answer in place too.
  for (const tabName of tabStates.slice(1)) {
    await restart();
    const tabs = await readProbe(page, 'list', root);
    const tab = tabs.find((item) => item.kind === 'tab' && item.name === tabName);
    const result = tab ? await clickAndClassify(page, tab, { timeout, settle }) : { reason: 'tab missing' };
    if (result.answer) answered.push({ name: tabName, tab: null, answer: result.answer });
    else failures.push(`tab "${tabName}" did not answer: ${result.reason}`);
  }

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
