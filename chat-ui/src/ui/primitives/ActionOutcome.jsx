/**
 * ActionOutcome — the visible, focused result of one control.
 *
 * A control that does not navigate must answer where the person is looking.
 * The slot scrolls itself into view and moves focus to its result, so a
 * click is never silent and never answered off-screen.
 *
 * Outcome shapes (plain objects, provider-neutral):
 *   { kind: 'navigate', href, label?, external? }
 *       Navigates (onNavigate for in-app paths, location.assign otherwise)
 *       and shows a focused role=status "Opening {label}…" meanwhile.
 *   { kind: 'panel', title, message?, content?, actions?, focus? }
 *       A labelled region. Focus moves to its first form field, or to its
 *       heading when it has none (focus: 'heading' forces the heading).
 *   { kind: 'notice', message, title?, actions?, busy? }
 *       A focused role=status message. busy: true marks a pending answer.
 *   { kind: 'error', message, title?, actions?, retry? }
 *       A focused role=alert message. Retry shows when onRetry is given and
 *       retry !== false.
 *   { kind: 'checkout', session, adapter?, title?, description? }
 *       Opens CheckoutPanel, a focused dialog whose body the adapter mounts.
 *
 * Outcome action: { label, href?, onClick?, variant? }. onClick may return
 * an outcome (or a Promise of one), which replaces this outcome.
 *
 * Fixed headers: a host with a fixed or sticky header sets the CSS variable
 * --mozaiks-scroll-offset (for example `:root { --mozaiks-scroll-offset: 72px }`)
 * once. Every outcome container uses it as scroll-margin-top, so a result
 * scrolled into view lands below the header instead of under it.
 */

import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';

import { Button } from './Button.jsx';
import { CheckoutPanel } from './CheckoutPanel.jsx';
import { cn } from '../lib/cn.js';
import { SCROLL_OFFSET_STYLE } from '../lib/scrollOffset.js';

export const OUTCOME_KINDS = Object.freeze(['navigate', 'panel', 'notice', 'error', 'checkout']);

export function isOutcome(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value) &&
    OUTCOME_KINDS.includes(value.kind);
}

export { SCROLL_OFFSET_STYLE };

function offsetPx(element) {
  const value = parseFloat(getComputedStyle(element).scrollMarginTop);
  return Number.isFinite(value) ? value : 0;
}

const FIELD_SELECTOR = [
  'input:not([type="hidden"]):not([disabled])',
  'textarea:not([disabled])',
  'select:not([disabled])',
].join(',');

function isInAppPath(href) {
  return typeof href === 'string' && href.startsWith('/') && !href.startsWith('//');
}

function OutcomeActions({ outcome, onOutcome, onNavigate }) {
  const { actions } = outcome;
  const [feedback, setFeedback] = useState(null);
  const feedbackId = useId();
  const feedbackRef = useRef(null);
  const request = useRef(0);
  useLayoutEffect(() => {
    setFeedback(null);
    // An answer belongs only to this panel, including when the same card is reopened.
    return () => { request.current += 1; };
  }, [outcome]);

  // Focus once per attempt. Reuse the node on failure so moving on to Dismiss is respected.
  useLayoutEffect(() => {
    feedbackRef.current?.focus();
  }, [feedback?.attempt]);

  async function invoke(action) {
    const current = ++request.current;
    setFeedback({ attempt: current, pending: true });
    try {
      const next = await action.onClick?.();
      if (current !== request.current) return;
      setFeedback(null);
      if (isOutcome(next)) onOutcome?.(next);
    } catch {
      if (current === request.current) setFeedback({ attempt: current, pending: false });
    }
  }

  if (!Array.isArray(actions) || actions.length === 0) return null;
  return (
    <div className="mt-3 flex flex-wrap gap-2">
      {actions.filter((action) => action && action.label).map((action) => {
        if (action.href && !action.onClick) {
          return (
            <a
              key={action.label}
              href={action.href}
              className="inline-flex items-center text-sm font-semibold text-primary underline"
              onClick={(event) => {
                if (onNavigate && isInAppPath(action.href)) {
                  event.preventDefault();
                  onNavigate(action.href);
                }
              }}
            >
              {action.label}
            </a>
          );
        }
        return (
          <Button
            key={action.label}
            variant={action.variant ?? 'secondary'}
            size="sm"
            disabled={feedback?.pending}
            aria-describedby={feedback?.pending ? feedbackId : undefined}
            onClick={() => invoke(action)}
          >
            {action.label}
          </Button>
        );
      })}
      {feedback && (
        <p
          id={feedbackId}
          ref={feedbackRef}
          tabIndex={-1}
          role={feedback.pending ? 'status' : 'alert'}
          aria-busy={feedback.pending || undefined}
        >
          {feedback.pending ? 'Working on it…' : 'Something went wrong. Try again.'}
        </p>
      )}
    </div>
  );
}

export function ActionOutcome({
  outcome,
  onNavigate,
  onOutcome,
  onRetry,
  onDismiss,
  className,
}) {
  const slotRef = useRef(null);
  const focusRef = useRef(null);
  const navigateRef = useRef(onNavigate);
  navigateRef.current = onNavigate;
  const headingId = useId();

  useEffect(() => {
    if (!isOutcome(outcome) || outcome.kind === 'checkout') return undefined;
    const slot = slotRef.current;
    if (!slot) return undefined;
    slot.scrollIntoView?.({ block: 'nearest' });
    let target = focusRef.current;
    if (outcome.kind === 'panel' && outcome.focus !== 'heading') {
      target = slot.querySelector(FIELD_SELECTOR) || target;
    }
    // Focus without the browser's own scroll, which ignores the header offset.
    target?.focus({ preventScroll: true });
    const box = target?.getBoundingClientRect();
    if (box && (box.top < offsetPx(slot) || box.bottom > window.innerHeight)) {
      window.scrollBy({ top: box.top - offsetPx(slot) - 8 });
    }
    if (outcome.kind !== 'navigate' || typeof outcome.href !== 'string' || !outcome.href) return undefined;
    // Let the status paint before the document unloads.
    const timer = setTimeout(() => {
      const navigate = navigateRef.current;
      if (!outcome.external && navigate && isInAppPath(outcome.href)) navigate(outcome.href);
      else window.location.assign(outcome.href);
    }, 0);
    return () => clearTimeout(timer);
    // Each new outcome object answers once; a new onNavigate identity must not repeat it.
  }, [outcome]);

  if (!isOutcome(outcome)) return null;

  if (outcome.kind === 'checkout') {
    return (
      <CheckoutPanel
        open
        session={outcome.session}
        adapter={outcome.adapter}
        title={outcome.title}
        description={outcome.description}
        onClose={() => onDismiss?.()}
      />
    );
  }

  const dismiss = onDismiss && outcome.kind !== 'navigate' && !outcome.busy ? (
    <Button variant="ghost" size="sm" onClick={() => onDismiss()}>Dismiss</Button>
  ) : null;

  if (outcome.kind === 'panel') {
    return (
      <section
        ref={slotRef}
        role="region"
        aria-labelledby={headingId}
        data-action-outcome="panel"
        style={SCROLL_OFFSET_STYLE}
        className={cn('rounded-lg border border-border/60 bg-card/60 p-4 text-left', className)}
      >
        <h3 id={headingId} ref={focusRef} tabIndex={-1} className="text-base font-semibold text-foreground outline-none">
          {outcome.title}
        </h3>
        {outcome.message ? <p className="mt-2 text-sm leading-6 text-muted-foreground">{outcome.message}</p> : null}
        {outcome.content ? <div className="mt-3">{outcome.content}</div> : null}
        <OutcomeActions outcome={outcome} onOutcome={onOutcome} onNavigate={onNavigate} />
        {dismiss ? <div className="mt-2">{dismiss}</div> : null}
      </section>
    );
  }

  const isError = outcome.kind === 'error';
  const message = outcome.kind === 'navigate'
    ? `Opening ${outcome.label || 'the next page'}…`
    : outcome.message;
  return (
    <div
      ref={slotRef}
      data-action-outcome={outcome.kind}
      style={SCROLL_OFFSET_STYLE}
      className={cn(
        'rounded-lg border p-3 text-left text-sm',
        isError ? 'border-destructive/40 bg-destructive/10 text-destructive' : 'border-border/60 bg-card/60 text-foreground',
        className,
      )}
    >
      <div
        ref={focusRef}
        tabIndex={-1}
        role={isError ? 'alert' : 'status'}
        aria-busy={outcome.busy === true || outcome.kind === 'navigate' ? 'true' : undefined}
        className="outline-none"
      >
        {outcome.title ? <p className="font-semibold">{outcome.title}</p> : null}
        <p className={outcome.title ? 'mt-1' : undefined}>{message}</p>
      </div>
      <OutcomeActions outcome={outcome} onOutcome={onOutcome} onNavigate={onNavigate} />
      {(isError && onRetry && outcome.retry !== false) || dismiss ? (
        <div className="mt-2 flex flex-wrap gap-2">
          {isError && onRetry && outcome.retry !== false ? (
            <Button variant="secondary" size="sm" onClick={() => onRetry()}>Retry</Button>
          ) : null}
          {dismiss}
        </div>
      ) : null}
    </div>
  );
}

export default ActionOutcome;
