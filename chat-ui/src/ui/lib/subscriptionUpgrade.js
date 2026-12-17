import { authFetch } from '../../adapters/api.js';

const BOOKMARK = 'mozaiks:subscription-checkout';
const CHECKOUT = '/api/modules/billing_portal/start_subscription_checkout';
const TOKEN = /^[a-f0-9-]{36}$/;
const NAME = /^[A-Za-z0-9_-]{1,64}$/;

export class CheckoutNotStarted extends Error {}

function scopedPath(path, scope) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(scope || {})) {
    if (!['tenant_id', 'workspace_id'].includes(key) || typeof value !== 'string' || !value.trim()) {
      throw new Error('Invalid billing scope');
    }
    query.set(key, value);
  }
  return query.size ? path + '?' + query : path;
}

async function post(path, scope, payload, signal) {
  const response = await authFetch(scopedPath(path, scope), {
    method: 'POST', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  });
  if (!response.ok) throw new Error('Subscription details unavailable');
  const result = await response.json();
  // Only these local validations run before the generated billing facade
  // contacts the provider. Network failures and provider errors are ambiguous.
  if (path === CHECKOUT && result?.success === false && !result.checkout_url &&
      ['CATALOG_CHANGED', 'PLAN_UNAVAILABLE', 'INVALID_INPUT'].includes(result.error_code)) {
    throw new CheckoutNotStarted();
  }
  if (result?.success === false) throw new Error('Billing unavailable');
  return result;
}

export const billingPortalUpgrade = {
  checkoutModule: 'billing_portal',
  checkoutAction: 'start_subscription_checkout',
  async offers({ scope, capabilityId }, signal) {
    const catalog = await post('/api/modules/billing_portal/list_plans', scope, {}, signal);
    const status = await post('/api/modules/billing_portal/get_subscription_status', scope, {}, signal);
    const free = status.success === true && status.on_free_plan === true &&
      (!status.status || status.status === 'active') &&
      (!status.plan_id || status.plan_id === catalog.default_plan_id);
    return catalog.plans.filter(plan => plan.plan_id !== catalog.default_plan_id &&
      Array.isArray(plan.capabilities) && plan.capabilities.includes(capabilityId)
    ).map(plan => ({
      ...plan, revision: catalog.revision,
      unavailable: !free ? 'Manage your existing subscription' : '',
      managePath: !free ? '/billing' : null,
    }));
  },
  checkout({ scope }, plan, urls) {
    return post(CHECKOUT, scope, {
      plan_id: plan.plan_id, revision: plan.revision, ...urls,
    });
  },
};

export function validAttempt(attempt) {
  return !!attempt && NAME.test(attempt.moduleName || '') && NAME.test(attempt.actionName || '') &&
    typeof attempt.capabilityId === 'string' && !!attempt.capabilityId &&
    /^[a-f0-9]{64}$/.test(attempt.scopeKey) &&
    (!attempt.resumeKey || /^[a-f0-9]{64}$/.test(attempt.resumeKey));
}

export async function hasAccess(attempt, signal, billing = null) {
  const { moduleName, actionName, scope, scopeKey, capabilityId } = attempt;
  const resource = billing ? billing.checkoutModule + '/' + billing.checkoutAction : moduleName + '/' + actionName;
  const result = await post('/api/subscriptions/access/' + resource, scope, {}, signal);
  if (result.scope_key !== scopeKey || typeof result.granted !== 'boolean' ||
      (!billing && result.capability_id !== capabilityId && !(result.granted && result.capability_id === null))) {
    throw new Error('Subscription scope changed');
  }
  return result.granted;
}

export async function currentOffers(attempt, adapter, signal) {
  const [offers, canManage] = await Promise.all([
    adapter.offers(attempt, signal),
    hasAccess(attempt, signal, adapter).catch(() => false),
  ]);
  return offers.map(plan => {
    const { amount_cents: cents, currency, interval } = plan.price || {};
    const recurring = Number.isSafeInteger(cents) && cents > 0 && /^[A-Za-z]{3}$/.test(currency) &&
      ['day', 'week', 'month', 'year'].includes(interval);
    const unavailable = !canManage ? 'Ask your billing administrator' :
      plan.unavailable || (!recurring ? 'Contact sales for pricing' : '');
    const price_display = recurring
      ? currency.toUpperCase() + ' ' + (cents / 100).toFixed(2) + '/' + interval
      : plan.price_display;
    return {
      ...plan, price_display,
      managePath: canManage ? plan.managePath : null,
      cta_label: unavailable || 'Review ' + plan.label,
      disabled: !!unavailable && !(canManage && plan.managePath),
      quote: JSON.stringify([plan.plan_id, plan.product_id, plan.revision, price_display, unavailable]),
    };
  });
}

// The original page stays mounted throughout a provider redirect. The bookmark
// contains only identifiers, never input, history, provider URLs or a redirect destination.
export async function routeDigest(href) {
  const bytes = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(href));
  return Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('');
}

export function saveCheckout(attempt, digest, managing = false) {
  const { moduleName, actionName, scopeKey, scope, capabilityId, resumeKey } = attempt;
  const pending = { moduleName, actionName, scopeKey, scope, capabilityId, resumeKey,
    digest, ...(managing ? { managing: true } : {}), id: crypto.randomUUID(), expires: Date.now() + 30 * 60 * 1000,
    scroll: [window.scrollX, window.scrollY], focus: attempt.trigger?.id || null };
  sessionStorage.setItem(BOOKMARK, JSON.stringify(pending));
  return pending;
}

export function readCheckout() {
  try {
    const pending = JSON.parse(sessionStorage.getItem(BOOKMARK));
    if (validAttempt(pending) && TOKEN.test(pending.id) && pending.expires > Date.now()) return pending;
    sessionStorage.removeItem(BOOKMARK);
  } catch { /* Disabled storage cannot authorize an upgrade. */ }
  return null;
}

export function forgetCheckout(id) {
  if (id && readCheckout()?.id === id) sessionStorage.removeItem(BOOKMARK);
}

export function returnUrls(id) {
  const base = new URL('/', window.location.origin);
  base.searchParams.set('upgrade_return', id);
  const success_url = base.href;
  base.searchParams.set('cancelled', '1');
  return { success_url, cancel_url: base.href };
}

// A returned tab can only ask the original tab to re-check or dismiss.
// Even a replayed success URL carries no authority to grant access.
export function handleCheckoutReturn(correlation) {
  const url = new URL(window.location.href);
  const id = correlation ? correlation.id : url.searchParams.get('upgrade_return');
  if (!TOKEN.test(id || '')) return false;
  const cancelled = correlation ? correlation.cancelled === true : url.searchParams.get('cancelled') === '1';
  if (!correlation) history.replaceState(history.state, '', '/');
  if (typeof BroadcastChannel !== 'undefined') {
    const channel = new BroadcastChannel('mozaiks:checkout:' + id);
    channel.onmessage = event => {
      if (event.data === 'received') {
        channel.close();
        window.close();
      }
    };
    channel.postMessage(cancelled ? 'cancelled' : 'returned');
    setTimeout(() => channel.close(), 3000);
  }
  return true;
}
