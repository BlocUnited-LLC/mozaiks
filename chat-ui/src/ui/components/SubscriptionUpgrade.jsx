import { useEffect, useRef, useState } from 'react';
import { createRoot } from 'react-dom/client';
import { Modal } from '../primitives/Modal.jsx';
import { PricingCatalog } from '../primitives/PricingCatalog.jsx';
import { Button } from '../primitives/Button.jsx';
import {
  billingPortalUpgrade, CheckoutNotStarted, currentOffers, forgetCheckout, handleCheckoutReturn, hasAccess,
  readCheckout, returnUrls, routeDigest, saveCheckout, validAttempt,
} from '../lib/subscriptionUpgrade.js';

let adapter = billingPortalUpgrade;
let installed = false;

/**
 * The billing adapter in effect: the host's installSubscriptionUpgrade(billing)
 * adapter, or the MozaiksPay pack's billing_portal adapter by default. Pricing
 * pages call its startCheckout; profile billing calls loadSubscription,
 * changePlanHref and openPayments.
 */
export function subscriptionAdapter() {
  return adapter;
}

export function installSubscriptionUpgrade(billing) {
  if (typeof document === 'undefined') return;
  if (billing) adapter = billing;
  // Some hosts fix the pricing return route on the server. A same-tab
  // correlation can only dismiss or request an access check.
  const returned = billing?.checkoutReturn?.();
  if (returned) handleCheckoutReturn(returned);
  if (installed) return;
  installed = true;
  if (handleCheckoutReturn()) return;
  const container = document.createElement('div');
  container.dataset.mozaiksOverlay = 'upgrade-prompt';
  document.body.appendChild(container);
  createRoot(container).render(<SubscriptionUpgrade />);
}

function current(attempt) {
  return attempt.href === window.location.href && !attempt.controller.signal.aborted;
}

function restorePosition(attempt) {
  if (attempt.href !== window.location.href) return;
  const trigger = attempt.trigger || (attempt.focus && document.getElementById(attempt.focus));
  trigger?.focus({ preventScroll: true });
  if (attempt.scroll) window.scrollTo(...attempt.scroll);
}

export function SubscriptionUpgrade() {
  const [view, setView] = useState(null);
  const [checkoutId, setCheckoutId] = useState(() => readCheckout()?.id);
  const active = useRef(null);

  function clearBookmark(id) {
    forgetCheckout(id);
    setCheckoutId(saved => saved === id ? undefined : saved);
  }

  function dismiss({ forget = false } = {}) {
    const attempt = active.current;
    if (!attempt) return;
    attempt.controller.abort();
    if (forget || attempt.managing) clearBookmark(attempt.id);
    active.current = null;
    setView(null);
    requestAnimationFrame(() => restorePosition(attempt));
  }

  function resume(attempt) {
    // Only an attached view for the exact conversation/idea can opt into
    // resumption. Never replay the denied request, including after a reload.
    if (attempt.resumeKey) {
      const event = new CustomEvent('mozaiks:upgrade-resume', {
        cancelable: true, detail: { resumeKey: attempt.resumeKey },
      });
      window.dispatchEvent(event);
      if (!event.defaultPrevented) {
        setView({ waiting: true, message: 'Access confirmed. Return to your original task to continue.' });
        return;
      }
    } else {
      attempt.onGranted?.();
    }
    dismiss({ forget: true });
    window.dispatchEvent(new Event('mozaiks:subscription-updated'));
  }

  async function refresh(attempt) {
    if (!attempt || attempt.busy || !current(attempt)) return;
    if (attempt.id && (attempt.expires <= Date.now() || readCheckout()?.id !== attempt.id)) {
      dismiss();
      return;
    }
    attempt.busy = true;
    const { signal } = attempt.controller;
    try {
      const granted = await hasAccess(attempt, signal);
      if (!current(attempt)) return;
      const pending = readCheckout();
      if (!attempt.id && pending?.scopeKey === attempt.scopeKey) {
        const digest = await routeDigest(attempt.href);
        if (!current(attempt)) return;
        if (pending.digest !== digest || pending.resumeKey !== attempt.resumeKey ||
            pending.capabilityId !== attempt.capabilityId || pending.moduleName !== attempt.moduleName ||
            pending.actionName !== attempt.actionName) {
          setView({ message: 'A checkout is already open. Return to the original task to check access.' });
          return;
        }
        attempt.id = pending.id;
        attempt.expires = pending.expires;
        attempt.managing = pending.managing;
      }
      if (granted) {
        resume(attempt);
      } else if (attempt.id) {
        setView({ waiting: true, message: 'Waiting for subscription access. You can continue working while it updates.' });
      } else {
        const plans = await currentOffers(attempt, adapter, signal);
        if (current(attempt)) {
          setView(prev => ({
            plans,
            review: plans.find(plan => plan.quote === prev?.review?.quote),
            message: !plans.length ? adapter.unavailable || 'No eligible plan is available right now.' : null,
          }));
        }
      }
    } catch {
      if (current(attempt)) setView({ waiting: true,
        message: 'Could not verify this account or its plans. Check your billing workspace and try again.' });
    } finally {
      attempt.busy = false;
    }
  }

  useEffect(() => {
    const begin = detail => {
      if (!validAttempt(detail) || detail.href !== window.location.href) return;
      if (active.current) {
        if (current(active.current)) return;
        dismiss();
      }
      const attempt = { ...detail, controller: new AbortController() };
      setView(null);
      active.current = attempt;
      void refresh(attempt);
    };
    const start = ({ detail }) => {
      if (validAttempt(detail)) return begin(detail);
      // Older callers can ask for plan information. They cannot reach
      // checkout or register an action to resume without a scoped denial.
      if (!active.current && adapter.Information && !detail?.scopeKey && !detail?.capabilityId &&
          typeof detail?.moduleName === 'string' && typeof detail.actionName === 'string') {
        setView({ information: { moduleName: detail.moduleName, actionName: detail.actionName } });
      }
    };
    const check = () => {
      const attempt = active.current;
      if (!attempt) return;
      if (!current(attempt)) dismiss();
      else if (!document.hidden) void refresh(attempt);
    };
    let stopped = false;
    const restore = resumeKey => {
      const pending = readCheckout();
      if (!pending || (resumeKey && resumeKey !== pending.resumeKey)) return;
      const href = window.location.href;
      routeDigest(href).then(digest => {
        if (!stopped && digest === pending.digest && readCheckout()?.id === pending.id) begin({ ...pending, href });
      });
    };
    const ready = event => {
      const key = event.detail?.resumeKey;
      if (!key) return;
      // The view may remount after navigation while this overlay stays mounted.
      // Only its original route and draft can request another server access check.
      if (!active.current || !current(active.current)) restore(key);
      else if (active.current.resumeKey === key) check();
    };
    restore();
    const poll = setInterval(check, 10000);
    window.addEventListener('mozaiks:entitlement-required', start);
    window.addEventListener('mozaiks:upgrade-ready', ready);
    window.addEventListener('mozaiks:subscription-updated', check);
    window.addEventListener('focus', check);
    window.addEventListener('popstate', check);
    window.navigation?.addEventListener('currententrychange', check);
    document.addEventListener('visibilitychange', check);
    return () => {
      stopped = true;
      clearInterval(poll);
      active.current?.controller.abort();
      window.removeEventListener('mozaiks:entitlement-required', start);
      window.removeEventListener('mozaiks:upgrade-ready', ready);
      window.removeEventListener('mozaiks:subscription-updated', check);
      window.removeEventListener('focus', check);
      window.removeEventListener('popstate', check);
      window.navigation?.removeEventListener('currententrychange', check);
      document.removeEventListener('visibilitychange', check);
    };
  }, []);

  useEffect(() => {
    // The provider can return after the owner dismissed the overlay.
    const id = checkoutId;
    if (!id || typeof BroadcastChannel === 'undefined') return;
    const channel = new BroadcastChannel('mozaiks:checkout:' + id);
    channel.onmessage = event => {
      if (!['cancelled', 'returned'].includes(event.data) || readCheckout()?.id !== id) return;
      channel.postMessage('received');
      if (event.data === 'cancelled') {
        clearBookmark(id);
        if (active.current?.id === id) dismiss();
      }
      if (event.data === 'returned' && active.current?.id === id) void refresh(active.current);
    };
    return () => channel.close();
  }, [checkoutId]);

  async function checkout(plan) {
    const attempt = active.current;
    if (!attempt || !current(attempt) || attempt.busy || attempt.id || plan.disabled) return;
    const tab = window.open('about:blank', '_blank');
    if (!tab) {
      setView(plan.resumeOnManage
        ? { waiting: true, message: 'Allow a new billing tab, then check access again.' }
        : { review: plan, message: 'Allow a new checkout tab, then try again.' });
      return;
    }
    tab.opener = null;
    attempt.busy = true;
    setView({ message: 'Checking the price and your access…' });
    const { signal } = attempt.controller;
    try {
      const digest = await routeDigest(attempt.href);
      const plans = await currentOffers(attempt, adapter, signal);
      const granted = await hasAccess(attempt, signal);
      if (!current(attempt) || tab.closed) throw new Error();
      if (granted) {
        tab.close();
        resume(attempt);
        return;
      }
      if (!plans.some(option => option.quote === plan.quote && !option.disabled &&
        option.managePath === plan.managePath && option.resumeOnManage === plan.resumeOnManage)) {
        tab.close();
        setView({ plans, message: 'These options changed. Review the current plans before continuing.' });
        return;
      }
      const managing = plan.resumeOnManage === true && !!plan.managePath;
      const destination = managing ? new URL(plan.managePath, window.location.origin) : null;
      if (destination && destination.origin !== window.location.origin) throw new Error();
      const pending = saveCheckout(attempt, digest, managing);
      Object.assign(attempt, pending);
      setCheckoutId(pending.id);
      if (destination) {
        setView({ waiting: true, message: 'Review your plan in the billing tab. Your work stays here.' });
        tab.location.replace(destination.href);
        return;
      }
      setView({ waiting: true, message: 'Complete checkout in the new tab. Your work stays here.' });
      const result = await adapter.checkout(attempt, plan, returnUrls(pending.id), tab);
      if (!current(attempt) || result?.success === false || !result?.checkout_url) throw new Error();
      const url = new URL(result.checkout_url);
      if (url.protocol !== 'https:' || url.username || url.password) throw new Error();
      tab.location.replace(url.href);
    } catch (error) {
      tab.close();
      if (error instanceof CheckoutNotStarted && attempt.id) {
        clearBookmark(attempt.id);
        delete attempt.id;
        delete attempt.expires;
        if (current(attempt)) setView({ waiting: true, requote: true,
          message: 'Checkout did not start. Review the current plans before trying again.' });
        return;
      }
      if (current(attempt)) setView({ waiting: true, message: attempt.id
        ? 'Checkout could not be verified. Check access before trying another payment.'
        : 'Could not open checkout. Verify your account and try again.' });
    } finally {
      attempt.busy = false;
    }
  }

  if (!view) return null;
  if (view.information) {
    const Information = adapter.Information;
    return Information ? <Information refused={view.information} dismiss={() => setView(null)} /> : null;
  }
  const plan = view.review;
  return (
    <Modal open title="Upgrade to unlock this feature" size="large"
      description="Your work stays here. Checkout opens in a separate tab."
      onClose={() => dismiss()} className="z-[9999] overflow-x-hidden">
      {view.message && <p role="status" className="mb-4 text-sm text-muted-foreground">{view.message}</p>}
      {plan ? (
        <div className="space-y-4">
          <p>Subscribe to <strong>{plan.label}</strong> for <strong>{plan.price_display}</strong> recurring.</p>
          <Button onClick={() => checkout(plan)}>Continue to checkout</Button>
          <Button variant="ghost" onClick={() => {
            setView({ message: 'Refreshing plans…' });
            void refresh(active.current);
          }}>Review other plans</Button>
        </div>
      ) : (
        <PricingCatalog plans={view.plans || []} onPlanAction={selected => {
          if (selected.managePath && selected.resumeOnManage) void checkout(selected);
          else if (selected.managePath) window.open(selected.managePath, '_blank', 'noopener,noreferrer');
          else setView({ review: selected });
        }} />
      )}
      {!view.waiting && !plan && !view.plans?.length && adapter.contactPath &&
        <a className="text-primary underline" href={adapter.contactPath} target="_blank" rel="noopener noreferrer">Contact sales</a>}
      <div className="mt-4 flex flex-wrap gap-3">
        {view.waiting && <Button onClick={() => refresh(active.current)}>
          {view.requote ? 'Review current plans' : 'Check access'}
        </Button>}
        <Button variant="secondary" onClick={() => dismiss()}>Continue without upgrading</Button>
      </div>
    </Modal>
  );
}
