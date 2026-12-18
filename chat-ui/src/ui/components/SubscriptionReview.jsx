import { useEffect, useRef, useState } from 'react';
import { useLocation } from 'react-router-dom';
import { authFetch } from '../../adapters/api.js';
import { Button } from '../primitives/Button.jsx';
import { Modal } from '../primitives/Modal.jsx';

function date(value) {
  const instant = new Date(value);
  return value && Number.isFinite(instant.getTime()) ? instant.toUTCString() : 'Pending confirmation';
}

function terms(plan) {
  const { amount_cents, currency, interval } = plan.price;
  return plan.label + ' · ' + currency.toUpperCase() + ' ' + (amount_cents / 100).toFixed(2) + '/' + interval +
    ' from ' + date(plan.effective_at);
}

async function billing(action, input, signal) {
  const response = await authFetch('/api/modules/billing_portal/' + action, {
    method: 'POST', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input),
  });
  if (!response.ok) throw new Error();
  const data = await response.json();
  if (data?.success !== true || !Array.isArray(data.reviews) ||
      (input.review_id && data.reviews.some(row => row.review_id !== input.review_id))) {
    throw new Error();
  }
  return data.reviews;
}

function ReviewList({ ids }) {
  const [reviews, setReviews] = useState(null);
  const [choice, setChoice] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [receipt, setReceipt] = useState('');
  const [generation, setGeneration] = useState(0);
  const controller = useRef(null);
  const pending = useRef(false);

  useEffect(() => {
    if (ids.length > 1 || (ids.length === 1 && !/^[0-9a-f]{64}$/.test(ids[0]))) {
      setError('This review link is invalid. Open Billing to see your current subscription.');
      return;
    }
    const request = new AbortController();
    controller.current = request;
    setError('');
    setReviews(null);
    billing('review_subscription_change', ids.length ? { review_id: ids[0] } : {}, request.signal)
      .then(rows => { if (!request.signal.aborted) setReviews(rows); })
      .catch(() => {
        if (!request.signal.aborted) setError('Could not load your subscription. Sign in with the billing account and try again.');
      });
    return () => request.abort();
  }, [generation]);

  async function confirm() {
    if (pending.current || !choice) return;
    pending.current = true;
    setSubmitting(true);
    setReceipt('');
    const { review, action, plan } = choice;
    const { signal } = controller.current;
    try {
      await billing('decide_subscription_change', {
        review_id: review.review_id, version: review.version, action,
        ...(plan ? { plan_id: plan.plan_id } : {}),
      }, signal);
      if (signal.aborted) return;
      if (action === 'cancel') {
        setReceipt('Cancellation confirmed. Access continues until ' + date(review.renewal_at) + '.');
        setReviews(rows => rows.filter(item => item.review_id !== review.review_id));
      } else {
        setReceipt(plan ? 'Plan change confirmed. ' + terms(plan) : 'The new terms have been accepted.');
        setGeneration(n => n + 1);
      }
      window.dispatchEvent(new Event('mozaiks:subscription-updated'));
    } catch {
      if (signal.aborted) return;
      setReviews(null);
      setError('This decision could not be confirmed. Reload your current terms before making another choice.');
    } finally {
      pending.current = false;
      if (!signal.aborted) {
        setChoice(null);
        setSubmitting(false);
      }
    }
  }

  if (!error && !receipt && !ids.length && reviews?.length === 0) return null;
  return (
    <section className="mb-6 space-y-4 rounded-xl border border-border bg-card p-4 text-foreground"
      aria-label="Subscription changes">
      <h2 className="text-lg font-semibold">Subscription changes</h2>
      {receipt && <p role="status">{receipt}</p>}
      {error ? <>
        <p role="alert">{error}</p>
        <Button variant="outline" onClick={() => setGeneration(n => n + 1)}>Reload subscription</Button>
      </> : !reviews ? <p role="status">Checking your subscription…</p>
        : !reviews.length && !receipt ? <p>There are no current changes to review.</p> : null}
      {reviews?.map(review => (
        <article key={review.review_id} className="space-y-3">
          <h3 className="font-semibold">{review.subject}</h3>
          <p className="whitespace-pre-wrap break-words">{review.body}</p>
          <dl className="grid gap-2 text-sm sm:grid-cols-3">
            {[['Renewal', review.renewal_at], ['Decide by', review.deadline], ['First affected charge', review.first_charge_at]]
              .map(([label, when]) => <div key={label}>
                <dt className="text-muted-foreground">{label}</dt><dd>{date(when)}</dd>
              </div>)}
          </dl>
          <div className="flex flex-wrap gap-2">
            {review.can_consent && <Button onClick={() => setChoice({ review, action: 'consent' })}>Review new terms</Button>}
            {review.can_cancel && <Button variant="outline" onClick={() => setChoice({ review, action: 'cancel' })}>
              Cancel subscription
            </Button>}
          </div>
          {review.can_switch && review.alternatives.length > 0 && <details>
            <summary className="cursor-pointer font-medium text-primary">Change plan</summary>
            {review.alternatives.map(plan => (
              <Button key={plan.plan_id} variant="secondary" className="mt-2 h-auto w-full whitespace-normal"
                onClick={() => setChoice({ review, action: 'switch', plan })}>{terms(plan)}</Button>
            ))}
          </details>}
        </article>
      ))}
      {choice && <Modal open onClose={() => { if (!pending.current) setChoice(null); }}
        title={{ cancel: 'Cancel subscription?', switch: 'Confirm plan change', consent: 'Accept the new terms?' }[choice.action]}
        description="Review your choice before confirming.">
        <p className="mb-4 whitespace-pre-wrap">{choice.action === 'switch' ? terms(choice.plan) :
          choice.action === 'cancel' ? 'Stop the next renewal and keep paid access until ' + date(choice.review.renewal_at) + '.' :
            choice.review.body}</p>
        <div className="flex flex-wrap gap-2">
          <Button disabled={submitting} onClick={confirm}>
            {submitting ? 'Checking…' : { cancel: 'Confirm cancellation', switch: 'Confirm switch', consent: 'Confirm new terms' }[choice.action]}
          </Button>
          <Button variant="secondary" disabled={submitting} onClick={() => setChoice(null)}>Go back</Button>
        </div>
      </Modal>}
    </section>
  );
}

export function SubscriptionReview() {
  const location = useLocation();
  const ids = new URLSearchParams(location.search).getAll('review_id');
  return <ReviewList key={location.key + location.search} ids={ids} />;
}
