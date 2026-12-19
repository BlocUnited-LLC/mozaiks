// Provider-neutral checkout mounting. CheckoutPanel hands an empty container
// to an adapter; this default one sends the page to a provider-hosted checkout.

export function safeCheckoutUrl(value) {
  let url;
  try {
    url = new URL(String(value || ''));
  } catch {
    throw new Error('Checkout is unavailable');
  }
  if (url.protocol !== 'https:' || url.username || url.password) {
    throw new Error('Checkout is unavailable');
  }
  return url.href;
}

/** Default adapter: hand the page to the provider-hosted checkout. */
export const redirectCheckout = Object.freeze({
  mountCheckout(container, session) {
    const href = safeCheckoutUrl(session?.checkout_url);
    const note = container.ownerDocument.createElement('p');
    note.textContent = 'Opening secure checkout…';
    container.appendChild(note);
    window.location.assign(href);
    return { destroy() { note.remove(); } };
  },
});
