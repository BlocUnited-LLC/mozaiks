export function featureName(key) {
  return key.replace(/^feature\.module\./, '').split('.').map(part =>
    part.replaceAll('_', ' ').replace(/^./, first => first.toUpperCase())).join(' · ');
}
