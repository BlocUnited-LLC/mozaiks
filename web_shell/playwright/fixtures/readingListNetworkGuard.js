// Keyless acceptance diagnostics. The permit/abort rule is unchanged.
export const NETWORK_CATEGORIES = Object.freeze([
  'external_font_stylesheet', 'external_font_binary', 'other_external',
]);
export const MAX_NETWORK_COUNT = 1000;

export function createReadingListNetworkGuard(external, onCounts = () => {}) {
  if (!Array.isArray(external)) throw new TypeError('network_violation_array_required');
  const counts = Object.fromEntries(NETWORK_CATEGORIES.map(category => [category, 0]));
  const snapshot = () => ({...counts});
  const emit = () => { try { onCounts(snapshot()); } catch {} };
  emit();
  return {
    counts: snapshot,
    handle(route) {
      let category = 'other_external';
      try {
        const request = route.request();
        const url = new URL(request.url());
        if (['127.0.0.1', 'localhost', '[::1]'].includes(url.hostname)) return route.continue();
        const kind = request.resourceType();
        if (kind === 'font') category = 'external_font_binary';
        else if (kind === 'stylesheet' && url.hostname === 'fonts.googleapis.com') {
          category = 'external_font_stylesheet';
        }
      } catch {} // Malformed requests are also refused; never echo their data.
      if (external.length < MAX_NETWORK_COUNT) external.push(category);
      counts[category] = Math.min(MAX_NETWORK_COUNT, counts[category] + 1);
      emit();
      return route.abort();
    },
  };
}
