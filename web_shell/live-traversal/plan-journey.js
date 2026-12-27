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

// A state is ready once its controls (names, kinds, states) have not changed for
// STABLE_MS and it is read at a quiet moment: no relevant request in flight from
// QUIET_MS before the read began until it ended, so the page has had time to
// react to the last answer (render it, or send the next request), and no request
// it sent while the read was on its way can have gone unseen.
const STABLE_MS = 1000;
const QUIET_MS = 50;
// A single read of the page may take this long, even at the end of a budget; a page that takes
// longer has stopped answering.
const READ_MS = 1000;
// The requests that can decide what a state shows; others (streams, sockets, media, beacons) are
// never waited for.
const RELEVANT_RESOURCE_TYPES = new Set(['document', 'fetch', 'xhr', 'script']);

function sleep(page, ms) {
  return page.waitForTimeout(ms);
}

async function readProbe(page, fn, ...args) {
  return page.evaluate(([name, values]) => globalThis.__mozaiksControlProbe[name](...values), [fn, args]);
}

const TIMED_OUT = Symbol('timed out');
// `work`, or TIMED_OUT once `until` passes: no caller step or page read may outlive its budget.
function bounded(work, until) {
  let timer;
  const expiry = new Promise((resolve) => { timer = setTimeout(() => resolve(TIMED_OUT), Math.max(until - performance.now(), 0)); });
  return Promise.race([Promise.resolve(work), expiry]).finally(() => clearTimeout(timer));
}

// A response that streams events (text/event-stream) stays open by design and decides nothing
// about the controls once it has started.
function isEventStream(response) {
  return (response.headers()['content-type'] || '').toLowerCase().startsWith('text/event-stream');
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
 * Readiness: a state (the first view, each tab, and each state again after a
 * reset) is checked only once it is ready: nothing has touched its controls
 * for 1 s (no control added, removed, re-labelled or changed state, by the
 * probe's own count as well as the list), and it is read at a quiet moment: no
 * relevant request (document, fetch, XHR, script, unless
 * `ignoreRequest(request)` accepts it) in flight from 50 ms before the read
 * until it ends, so the page has reacted to the last answer. The harness waits
 * for such a moment by event, so polling does not hold a state back as long as
 * all relevant requests together pause for longer than 50 ms plus one read (a
 * few ms) now and then; requests that never pause that long are
 * indistinguishable from a page loading in steps and must be named with
 * `ignoreRequest`. Times are measured on a monotonic clock. A response streaming events (text/event-stream)
 * is not waited for once it has started. Each state has its own `ready` budget (default 10000 ms),
 * which also bounds the reset's navigation, the caller's `reset`/`prepare` and
 * every page read; a state not ready within it fails ("did not load", "did not
 * settle") instead of being read part-way, and so does a root with no control.
 * Animation or text outside the controls does not hold a state back.
 * Requests are tracked from the call on: with a `reset` that does not
 * navigate, work started before the call is not seen.
 *
 * Throws an Error listing every control that did not answer (error.failures).
 * Resolves to { root, answered: [{ name, index, tab, answer }], skipped: [{ name, index, why }] }.
 */
export async function assertEveryControlAnswers(page, options = {}) {
  // The page's relevant requests in flight. Playwright's networkidle is a load state reached
  // once per navigation, so it never sees a request a later click (a tab loading its panel) starts.
  const ignored = (request) => !RELEVANT_RESOURCE_TYPES.has(request.resourceType())
    || Boolean(options.ignoreRequest?.(request));
  const inflight = new Set();
  // How many relevant requests have started, when the last one ended, and who waits for the moment
  // nothing is in flight: a poll can leave only brief gaps, so a read waits for one by event
  // instead of sampling for it.
  const net = { inflight, started: 0, idleAt: performance.now(), waiters: [] };
  net.waitIdle = (ms) => new Promise((resolve) => {
    if (!inflight.size) { resolve(); return; }
    const timer = setTimeout(resolve, Math.max(ms, 0));
    net.waiters.push(() => { clearTimeout(timer); resolve(); });
  });
  const onRequest = (request) => {
    if (ignored(request)) return;
    inflight.add(request);
    net.started += 1;
  };
  const onDone = (request) => {
    if (!inflight.delete(request) || inflight.size) return;
    net.idleAt = performance.now();
    for (const wake of net.waiters.splice(0)) wake();
  };
  const onResponse = (response) => { if (isEventStream(response)) onDone(response.request()); };
  page.on('request', onRequest);
  page.on('response', onResponse);
  page.on('requestfinished', onDone);
  page.on('requestfailed', onDone);
  try {
    return await checkEveryControl(page, net, options);
  } finally {
    page.off('request', onRequest);
    page.off('response', onResponse);
    page.off('requestfinished', onDone);
    page.off('requestfailed', onDone);
  }
}

async function checkEveryControl(page, net, {
  root = 'main',
  timeout = 1500,
  settle = 10000,
  ready = 10000,
  reset,
  prepare,
  exclude,
} = {}) {
  const { inflight } = net;
  const startUrl = page.url();
  // Reset within the readiness budget that ends at `until`; false when the page did not load in time.
  const restart = async (until = performance.now() + Math.max(ready, 0)) => {
    try {
      if (reset) {
        // A caller's reset need not navigate, so requests still running stay tracked.
        if (await bounded(reset(page), until) === TIMED_OUT) return false;
      } else {
        inflight.clear(); // navigating abandons the previous page's requests
        net.idleAt = performance.now();
        await page.goto(startUrl, { waitUntil: 'domcontentloaded', timeout: Math.max(until - performance.now(), 1) });
      }
      if (prepare && await bounded(prepare(page), until) === TIMED_OUT) return false;
      return await bounded(injectProbe(page), until) !== TIMED_OUT;
    } catch (error) {
      if (error?.name === 'TimeoutError') return false;
      throw error;
    }
  };

  // Read a state once it is ready, by `until` at the latest: { ready, controls, reason }. Expiry is
  // judged first, so a state that becomes ready only after its deadline still fails.
  const readReady = async (until) => {
    const deadline = until ?? performance.now() + Math.max(ready, 0);
    let last = null;
    let stableSince = 0;
    let reads = 0; // equal reads in a row
    let taken = 0; // reads in all
    let everShown = false; // some read showed a control
    for (;;) {
      const startedAt = performance.now();
      const startedBefore = net.started;
      // Quiet as the read begins: nothing in flight, the last answer QUIET_MS before it.
      const quietBefore = !inflight.size && startedAt - net.idleAt >= QUIET_MS;
      // The change count and the list are read at one instant.
      const sample = await bounded(readProbe(page, 'sample', root), Math.max(deadline, startedAt + READ_MS));
      const now = performance.now();
      if (sample === TIMED_OUT) return { ready: false, controls: [], reason: 'the page did not answer' };
      const { changes: touched, controls } = sample;
      taken += 1;
      everShown = everShown || controls.length > 0;
      const print = JSON.stringify([touched, controls]);
      if (print !== last) {
        last = print;
        stableSince = now;
        reads = 1;
      } else {
        reads += 1;
      }
      const settled = controls.length > 0 && reads >= 2 && now - stableSince >= STABLE_MS;
      if (now >= deadline) {
        // Settled controls that were never read at a quiet moment were held back by requests.
        // "no control found" only when no read showed one: a control that comes and goes is changing.
        const reason = !everShown ? 'no control found'
          : inflight.size || settled ? 'requests still in flight'
            : taken < 2 ? 'its budget ran out' : 'still changing';
        return { ready: false, controls, reason };
      }
      if (settled) {
        // ...and still quiet as it ends: nothing started while the read was on its way, so the page
        // cannot have sent a request before it was read without the driver seeing it.
        if (quietBefore && net.started === startedBefore && !inflight.size) return { ready: true, controls };
        // Wait for the next one: the moment nothing is in flight, then QUIET_MS for the page to react
        // (on the driver's own clock, so the read follows at once).
        if (inflight.size) await net.waitIdle(deadline - performance.now());
        const react = Math.min(QUIET_MS - (performance.now() - net.idleAt), deadline - performance.now());
        if (react > 0) await new Promise((resolve) => { setTimeout(resolve, react); });
        continue;
      }
      await page.waitForTimeout(100);
    }
  };

  const fail = (failures) => {
    const error = new Error(`Controls that did not answer visibly:\n- ${failures.join('\n- ')}`);
    error.failures = failures;
    return error;
  };

  // Tab states: the initial view, then each tab that is not selected at start.
  // Tabs and controls are identified by position, never by label, so two
  // controls with the same text are checked separately.
  const firstDeadline = performance.now() + Math.max(ready, 0);
  const first = (await restart(firstDeadline))
    ? await readReady(firstDeadline)
    : { ready: false, controls: [], reason: 'did not load' };
  if (!first.ready) {
    throw fail([first.reason === 'no control found'
      ? `no control found under ${root}`
      : `the page did not settle within ${ready} ms (${first.reason})`]);
  }
  const initial = first.controls;
  const tabs = initial.filter((item) => item.kind === 'tab' && !item.selected && !item.disabled);

  const answered = [];
  const skipped = [];
  const failures = [];
  const describe = (item, tab) => `"${item.name}" (control ${item.index}${tab ? `, tab "${tab.name}"` : ''})`;
  const same = (a, b) => a && b && a.index === b.index && a.name === b.name && a.kind === b.kind;
  const shapeOf = (list) => JSON.stringify(list.map(({ index, name, kind }) => [index, name, kind]));
  // After a reset the state must be ready again and show the same controls in
  // the same places as the state it came from before a control is taken, so a
  // page still rendering never lends one control's position to another.
  // Returns { target } or { reason }.
  const findAfterReset = async (state, wanted, until) => {
    const want = shapeOf(state);
    const deadline = until ?? performance.now() + Math.max(ready, 0);
    let otherShape = false; // a ready state that showed other controls was seen
    for (;;) {
      const now = await readReady(deadline);
      if (!now.ready) return { reason: otherShape ? 'changed between resets' : `did not settle after a reset (${now.reason})` };
      otherShape = shapeOf(now.controls) !== want;
      if (!otherShape) {
        const target = now.controls.find((item) => same(item, wanted));
        return target ? { target } : { reason: 'changed between resets' };
      }
      if (performance.now() >= deadline) return { reason: 'changed between resets' };
    }
  };

  // Reset and open the tab state (each click starts from a fresh page); null
  // when open, else why the tab could not be opened.
  // Each state a visit reaches has its own readiness budget: the first view's covers the reset's
  // navigation, and a tab's starts when the tab is clicked. `deadline` is the budget of the state
  // the visit ends on, for the read that follows.
  let deadline = 0;
  const visit = async (tab) => {
    deadline = performance.now() + Math.max(ready, 0);
    if (!(await restart(deadline))) return 'did not load after a reset';
    if (!tab) return null;
    const found = await findAfterReset(initial, tab, deadline);
    if (!found.target) return found.reason;
    deadline = performance.now() + Math.max(ready, 0); // the tab state's budget includes its click
    try {
      await page.locator(`[data-mozaiks-control="${found.target.index}"]`)
        .click({ timeout: Math.max(Math.min(5000, deadline - performance.now()), 1) });
    } catch (error) {
      if (error?.name === 'TimeoutError') return 'could not be clicked';
      throw error;
    }
    return null;
  };

  for (const tab of [null, ...tabs]) {
    // The controls to check: the ready first view, or the tab state once it is
    // ready after its tab was clicked.
    let controls = initial;
    if (tab) {
      const why = await visit(tab);
      if (why) {
        failures.push(`tab ${describe(tab, null)} ${why}`);
        continue;
      }
      const opened = await readReady(deadline);
      if (!opened.ready) {
        failures.push(`tab ${describe(tab, null)} did not settle within ${ready} ms (${opened.reason})`);
        continue;
      }
      controls = opened.controls;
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
      const why = await visit(tab);
      if (why) {
        failures.push(`${describe(item, tab)}: its tab ${why}`);
        continue;
      }
      const found = await findAfterReset(controls, item, deadline);
      if (!found.target) {
        failures.push(`${describe(item, tab)} ${found.reason}`);
        continue;
      }
      const result = await clickAndClassify(page, found.target, { timeout, settle });
      if (result.answer) answered.push({ name: item.name, index: item.index, tab: tab?.name ?? null, answer: result.answer });
      else failures.push(`${describe(item, tab)} did not answer: ${result.reason}`);
    }
  }

  // Every selectable tab must answer in place too.
  for (const tab of tabs) {
    const why = await visit(null);
    const found = why ? { reason: why } : await findAfterReset(initial, tab, deadline);
    const result = found.target ? await clickAndClassify(page, found.target, { timeout, settle }) : { reason: found.reason };
    if (result.answer) answered.push({ name: tab.name, index: tab.index, tab: null, answer: result.answer });
    else failures.push(`tab ${describe(tab, null)} did not answer: ${result.reason}`);
  }
  // Leave the page where it started.
  await restart().catch(() => {});

  if (failures.length) throw fail(failures);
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
    if (await bounded(readProbe(page, 'arm', control.index), performance.now() + READ_MS) === TIMED_OUT) {
      return { answer: null, reason: 'the page did not answer' };
    }
    try {
      await page.locator(`[data-mozaiks-control="${control.index}"]`).click({ timeout: clickTimeout });
    } catch {
      return { answer: null, reason: 'could not be clicked: not visible, enabled and stable' };
    }
    const started = performance.now();
    let pending = false; // a busy answer was seen, with or without text
    let pendingText = null;
    let last = { answer: null, reason: 'nothing happened' };
    for (;;) {
      if (navigated || page.url() !== startUrl) return { answer: 'navigation' };
      // A read may take as long as the answer may still take (a click can start a long task), and
      // never less than READ_MS.
      const left = (pending ? settle : timeout) - (performance.now() - started);
      try {
        last = await bounded(readProbe(page, 'classify', control.index), performance.now() + Math.max(READ_MS, left));
        if (last === TIMED_OUT) return { answer: null, reason: 'the page did not answer' };
      } catch {
        // The document unloaded: only a navigation does that.
        if (navigated || page.url() !== startUrl) return { answer: 'navigation' };
        last = { answer: null, reason: 'the page context was lost without a navigation' };
      }
      if (last.answer && !last.pending) return last;
      if (last.pending) {
        pending = true;
        pendingText = last.text || pendingText;
      }
      if (performance.now() - started > (pending ? settle : timeout)) {
        return {
          answer: null,
          reason: !pending ? last.reason || 'no answer'
            : `still pending after ${settle} ms${pendingText ? ` ("${pendingText}")` : ''}`,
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
