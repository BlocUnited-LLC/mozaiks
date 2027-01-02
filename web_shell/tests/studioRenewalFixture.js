import { createAuthAdapter } from '../../chat-ui/src/auth/authAdapter.js';

// Use the stock adapter and its actual renewal timer. Discovery, tokens and
// the authenticated profile are scripted. No session identifier is supplied by the test.
export async function renewableSession(onChange) {
  const authority = location.origin;
  const discovery = authority + '/.well-known/openid-configuration';
  const key = 'mozaiks:studio:browser:' + encodeURIComponent(discovery) + ':session';
  sessionStorage.setItem(key, JSON.stringify({
    user: { id: 'owner', user_id: 'owner' }, accessToken: 'fixture-token',
    refreshToken: 'fixture-refresh', expiresAt: Date.now() + 120000,
  }));
  const adapter = createAuthAdapter({ appId: 'studio', apiBaseUrl: '', authConfig: {
    required: true, runtime: { enabled: true, local_development: false, provider: 'jwt' },
    frontend: { authority, client_id: 'browser', scope: 'openid' },
    contract: {
      schema_version: 'mozaiks.auth.v2', auth_required: true, strategy: 'oidc',
      routes: { login: '/login', callback: '/auth/callback', logout: '/login', post_login_default: '/' },
      frontend: { adapter: 'oidc_pkce' },
    },
  } });
  await adapter.getCurrentUser();
  let initialUser;
  adapter.onAuthStateChange(user => {
    if (!initialUser) initialUser = user;
    else onChange(user, adapter.getAccessToken());
  });
  return { adapter, initialUser };
}

export async function installRenewal(page, change) {
  await page.clock.install();
  let count = 0;
  const profile = { user_id: 'owner', app_id: 'studio-host', tenant_id: 'tenant', workspace_id: 'first',
    admin_entry: null, roles: ['admin'], scopes: ['support'] };
  await page.addInitScript(() => { window.testRenewal = true; });
  await page.route('**/api/me', route => {
    const authorization = route.request().headers().authorization;
    if (!count && authorization === 'Bearer fixture-token') return route.fulfill({ json: profile });
    if (authorization !== 'Bearer renewed-' + count) return route.abort();
    if (typeof change === 'number') return route.fulfill({ status: change, json: {} });
    return route.fulfill({ json: { ...profile, ...change } });
  });
  await page.route('**/.well-known/openid-configuration', route => {
    const issuer = new URL(route.request().url()).origin;
    return route.fulfill({ json: { issuer, authorization_endpoint: issuer + '/authorize', token_endpoint: issuer + '/token' } });
  });
  await page.route('**/token', route => {
    const form = new URLSearchParams(route.request().postData());
    if (form.get('grant_type') !== 'refresh_token') return route.abort();
    return route.fulfill({ json: { access_token: 'renewed-' + (++count), token_type: 'Bearer', expires_in: 120 } });
  });
}

export async function renew(page) {
  const previous = await page.evaluate(() => window.mozaiksAuth.getAccessToken());
  await page.clock.fastForward(61000);
  await page.waitForFunction(old => {
    const next = window.mozaiksAuth.getAccessToken();
    return next?.startsWith('renewed-') && next !== old && window.fixtureToken === next;
  }, previous);
}
