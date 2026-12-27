/**
 * CheckoutPanel — a focused checkout dialog whose body a host adapter mounts.
 *
 * The panel never knows the payment provider. It opens the shared Modal with
 * focus on its heading, hands an empty container to
 * `adapter.mountCheckout(container, session)`, and destroys what was mounted
 * when the person closes the dialog or presses Escape.
 *
 * Checkout adapter:
 *   mountCheckout(container, session) -> handle | Promise<handle>
 *     handle: { destroy(): void } (optional). Throwing or rejecting shows a
 *     focused alert: "Checkout could not open. Nothing was charged."
 *
 * Session: opaque to this panel; the host's checkout action returned it
 * (for example { mode: 'redirect', checkout_url } or an embedded client
 * secret). The default adapter, redirectCheckout, sends the page to
 * session.checkout_url (https only).
 */

import { useCallback, useEffect, useRef, useState } from 'react';

import { Button } from './Button.jsx';
import { Modal } from './Modal.jsx';
import { SCROLL_OFFSET_STYLE } from '../lib/scrollOffset.js';
import { redirectCheckout } from '../lib/checkoutAdapter.js';

export { redirectCheckout, safeCheckoutUrl } from '../lib/checkoutAdapter.js';

export function CheckoutPanel({
  open = true,
  session,
  adapter = redirectCheckout,
  title = 'Checkout',
  description = 'Nothing is charged until you confirm payment.',
  onClose,
}) {
  const [container, setContainer] = useState(null);
  const [state, setState] = useState('loading');
  const [attempt, setAttempt] = useState(0);
  const alertRef = useRef(null);
  const handleRef = useRef(null);
  const mountAdapter = adapter && typeof adapter.mountCheckout === 'function' ? adapter : redirectCheckout;

  const destroy = useCallback(() => {
    const handle = handleRef.current;
    handleRef.current = null;
    try {
      handle?.destroy?.();
    } catch {
      // A provider teardown failure must not keep the dialog open.
    }
  }, []);

  useEffect(() => {
    if (!open || !container) return undefined;
    let cancelled = false;
    setState('loading');
    Promise.resolve()
      .then(() => mountAdapter.mountCheckout(container, session))
      .then((handle) => {
        if (cancelled) {
          handle?.destroy?.();
          return;
        }
        handleRef.current = handle || null;
        setState('mounted');
      })
      .catch(() => {
        if (!cancelled) setState('error');
      });
    return () => {
      cancelled = true;
      destroy();
      container.replaceChildren();
    };
  }, [open, container, session, mountAdapter, attempt, destroy]);

  useEffect(() => {
    if (state === 'error') alertRef.current?.focus();
  }, [state]);

  const close = () => {
    destroy();
    onClose?.();
  };

  return (
    <Modal open={open} title={title} description={description} size="large" initialFocus="title" onClose={close}>
      {state === 'loading' ? (
        <p role="status" aria-busy="true" className="mb-3 text-sm text-muted-foreground">Loading checkout…</p>
      ) : null}
      {state === 'error' ? (
        <div className="mb-3 space-y-2">
          <p ref={alertRef} tabIndex={-1} role="alert" className="text-sm text-destructive outline-none">
            Checkout could not open. Nothing was charged.
          </p>
          <Button variant="secondary" size="sm" onClick={() => setAttempt((value) => value + 1)}>Retry</Button>
        </div>
      ) : null}
      <div ref={setContainer} data-checkout-mount="" style={SCROLL_OFFSET_STYLE} className="min-h-[4rem]" />
    </Modal>
  );
}

export default CheckoutPanel;
