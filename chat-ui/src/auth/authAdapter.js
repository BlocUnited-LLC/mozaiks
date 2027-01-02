/** Shared OIDC code flow. The host's validated auth contract owns configuration. */
import { createBrowserAuthorizationTransport } from './browserAuthorizationTransport.js';
const TRANSACTION_TTL_MS = 15 * 60 * 1000;
// Renew an access token this long before it expires, or halfway through a shorter one.
const REFRESH_LEAD_MS = 60 * 1000;
// A renewal that has not answered by then (or by expiry, if sooner) has failed.
const REFRESH_TIMEOUT_MS = 15 * 1000;

export function safeReturnPath(value, fallback = '/') {
  if (typeof value !== 'string') return fallback;
  let decoded;
  try { decoded = decodeURIComponent(value); } catch { return fallback; }
  if (!decoded.startsWith('/') || decoded.startsWith('//')
      || /[\\\u0000-\u0020\u007f]/.test(decoded)) return fallback;
  const target = new URL(value, window.location.origin);
  return target.origin === window.location.origin ? target.pathname + target.search + target.hash : fallback;
}

function publicUrl(value, label) {
  let url;
  try { url = new URL(value); } catch { throw new Error(`${label} must be an absolute URL`); }
  const loopback = ['localhost', '127.0.0.1', '[::1]'].includes(url.hostname);
  if ((url.protocol !== 'https:' && !(url.protocol === 'http:' && loopback))
      || url.username || url.password || url.hash) throw new Error(`${label} must use HTTPS`);
  return url;
}

function nativeRedirectUri(value, callbackRoute) {
  let url;
  try { url = new URL(value); } catch { throw new Error('Native OIDC redirect URI must be an absolute URL'); }
  if (!/^[a-z](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+:$/.test(url.protocol)
      || url.host || url.username || url.password || url.search || url.hash
      || url.pathname !== callbackRoute || value !== `${url.protocol}${callbackRoute}`) {
    throw new Error('Native OIDC redirect URI must use a reverse-domain scheme and the exact application callback path');
  }
  return value;
}

function randomValue() {
  const bytes = window.crypto.getRandomValues(new Uint8Array(32));
  return base64Url(bytes);
}

function base64Url(bytes) {
  return btoa(String.fromCharCode(...bytes)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function jwtClaims(token) {
  if (typeof token !== 'string' || token.split('.').length !== 3) return null;
  try {
    const value = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const bytes = Uint8Array.from(atob(value), character => character.charCodeAt(0));
    const claims = JSON.parse(new TextDecoder().decode(bytes));
    return claims && typeof claims === 'object' && !Array.isArray(claims) ? claims : null;
  } catch { return null; }
}

function readJson(key) {
  try { return JSON.parse(sessionStorage.getItem(key)); } catch { return null; }
}

function fixedAdapter(user, routes) {
  return {
    routes,
    getCurrentUser: async () => user,
    getAccessToken: () => null,
    hasPendingAuthorization: () => false,
    onAuthStateChange: callback => { callback(user); return () => {}; },
    login: async () => {},
    logout: async () => { window.location.assign(routes.logout); },
    handleCallback: async () => { throw new Error('No OIDC sign-in is active'); },
  };
}

function validateAuthBootstrap(authConfig) {
  const runtime = authConfig?.runtime;
  if (!runtime || typeof runtime.enabled !== 'boolean'
      || typeof runtime.local_development !== 'boolean' || typeof runtime.provider !== 'string' || !runtime.provider.trim()) {
    throw new Error('The host did not provide a valid authentication configuration');
  }
  if (typeof authConfig.required !== 'boolean'
      || (authConfig.required && authConfig.contract?.auth_required !== true)
      || (!authConfig.required && authConfig.contract !== null)) {
    throw new Error('The host did not provide consistent application authentication intent');
  }
  if (runtime.local_development && (runtime.enabled || runtime.provider !== 'none')) {
    throw new Error('Local development identity cannot be used with enabled authentication');
  }
  return runtime;
}

export function createAuthAdapter({ authConfig, appId = 'mozaiks', env = {}, authorizationTransport, apiBaseUrl } = {}) {
  const runtime = validateAuthBootstrap(authConfig);
  const contract = authConfig.contract;
  const routes = contract?.routes || { login: '/login', callback: '/auth/callback', logout: '/login', post_login_default: '/' };
  for (const key of ['login', 'callback', 'logout', 'post_login_default']) {
    const path = routes[key];
    if (safeReturnPath(path, null) !== path) throw new Error('Authentication routes must be safe local paths');
  }
  if (runtime.local_development) {
    const user = runtime.user;
    if (!user || typeof user.id !== 'string' || !user.id) {
      throw new Error('The host did not provide its local development identity');
    }
    return fixedAdapter(user, routes);
  }
  if (!authConfig.required) return fixedAdapter(null, routes);
  if (!runtime.enabled) {
    throw new Error('Authentication is required but unavailable');
  }
  if (contract?.schema_version !== 'mozaiks.auth.v2' || contract.strategy !== 'oidc'
      || contract.frontend?.adapter !== 'oidc_pkce') throw new Error('A canonical OIDC contract is required');
  if (authorizationTransport !== undefined && typeof authorizationTransport?.open !== 'function') {
    throw new Error('Authorization transport must provide open');
  }

  // Build-time Vite values remain valid browser inputs. They never decide the
  // runtime's enabled/local mode; only the verified backend projection does.
  const frontend = Object.fromEntries(['authority', 'discovery_url', 'client_id', 'redirect_uri', 'scope'].map(key => {
    const publicValue = authConfig.frontend?.[key];
    const buildValue = env[contract.frontend[`${key}_env`]];
    return [key, (typeof publicValue === 'string' && publicValue.trim())
      || (typeof buildValue === 'string' && buildValue.trim()) || ''];
  }));
  if (!frontend.scope) frontend.scope = (contract.frontend.default_scopes || []).join(' ');
  const clientId = frontend?.client_id;
  if (typeof clientId !== 'string' || !clientId.trim()) throw new Error('OIDC client ID is missing');
  const authority = frontend.authority ? publicUrl(frontend.authority, 'OIDC authority').href.replace(/\/$/, '') : '';
  const discoveryUrl = publicUrl(frontend.discovery_url || (authority && `${authority}/.well-known/openid-configuration`), 'OIDC discovery URL').href;
  const nativeTransport = authorizationTransport && authorizationTransport.kind !== 'browser';
  const redirectUri = nativeTransport
    ? nativeRedirectUri(frontend.redirect_uri, routes.callback)
    : publicUrl(frontend.redirect_uri || new URL(routes.callback, window.location.origin).href, 'OIDC redirect URI').href;
  if (!nativeTransport && redirectUri !== new URL(routes.callback, window.location.origin).href) {
    throw new Error('OIDC redirect URI must match this application callback route');
  }
  const scope = frontend.scope;
  if (typeof scope !== 'string' || !scope.split(/\s+/).includes('openid')) throw new Error('OIDC scope must include openid');

  const prefix = `mozaiks:${encodeURIComponent(appId)}:${encodeURIComponent(clientId)}:${encodeURIComponent(discoveryUrl)}`;
  const sessionKey = `${prefix}:session`;
  const transactionKey = `${prefix}:transactions`;
  const listeners = new Set();
  let metadataPromise;
  let callbackPromise;
  let callbackInProgress;
  let authorizationPending = false;
  let sessionRevision = 0;
  // Only notifications linked by a successful renewal share a UI lifetime.
  // Keep no credentials or serialized user identifiers in this association.
  let renewalUsers = new WeakSet();
  let profileVerified = false;
  const renewalObservers = new Set();
  let expirationTimer;
  let refreshPromise;

  // The stored session whatever its expiry; only a renewal may use it once expired.
  function storedSession() {
    const session = readJson(sessionKey);
    if (!session || typeof session.accessToken !== 'string' || !session.accessToken
        || !Number.isFinite(session.expiresAt)
        || typeof session.user?.id !== 'string' || !session.user.id
        || (session.refreshToken !== undefined && (typeof session.refreshToken !== 'string' || !session.refreshToken))) {
      sessionStorage.removeItem(sessionKey);
      return null;
    }
    return session;
  }

  function readSession() {
    const session = storedSession();
    if (!session || session.expiresAt > Date.now()) return session;
    // An expired session is kept only while a renewal can still replace it.
    if (!session.refreshToken) sessionStorage.removeItem(sessionKey);
    return null;
  }

  function withoutAppScope(user) {
    return { ...user, admin_entry: null, app_id: null, tenant_id: null, workspace_id: null, scopes: [] };
  }

  async function hydrateAppUser(user, accessToken, renewalSignal) {
    // Optional profile data suffices for login. Continuing a draft requires a
    // positive, complete server projection for the *new* credential.
    const unavailable = { user: withoutAppScope(user), verified: false };
    if (apiBaseUrl === undefined) return unavailable;
    const controller = new AbortController();
    const abort = () => controller.abort();
    const timeout = setTimeout(abort, 5000);
    renewalSignal?.addEventListener('abort', abort, { once: true });
    try {
      if (renewalSignal?.aborted) return unavailable;
      const response = await fetch(`${apiBaseUrl.replace(/\/$/, '')}/api/me`, {
        headers: { Accept: 'application/json', Authorization: `Bearer ${accessToken}` },
        signal: controller.signal,
      });
      if (!response.ok) return unavailable;
      const profile = await response.json();
      if (profile.user_id !== user.id || !Array.isArray(profile.roles)) return unavailable;
      const entry = profile.admin_entry;
      const parts = typeof entry === 'string' ? entry.replace(/\/$/, '').split('/') : [];
      const validEntry = /^\/admin(?:\/[A-Za-z0-9._~-]+)*\/?$/.test(entry || '')
        && parts.every(part => part !== '.' && part !== '..');
      const verified = typeof profile.app_id === 'string' && !!profile.app_id.trim()
        && [profile.workspace_id, profile.tenant_id].every(id => id === null || (typeof id === 'string' && id.trim()))
        && (entry === null || validEntry) && Array.isArray(profile.scopes)
        && [...profile.roles, ...profile.scopes].every(value => typeof value === 'string');
      const projected = {
        ...user, roles: profile.roles.filter(role => typeof role === 'string'), admin_entry: validEntry ? entry : null,
        app_id: typeof profile.app_id === 'string' && profile.app_id ? profile.app_id : null,
        tenant_id: typeof profile.tenant_id === 'string' && profile.tenant_id ? profile.tenant_id : null,
        workspace_id: typeof profile.workspace_id === 'string' && profile.workspace_id ? profile.workspace_id : null,
        scopes: Array.isArray(profile.scopes) ? profile.scopes.filter(scope => typeof scope === 'string') : [],
      };
      return { user: projected, verified };
    } catch {
      return unavailable;
    } finally {
      renewalSignal?.removeEventListener('abort', abort);
      clearTimeout(timeout);
    }
  }

  function notify(renewedRevision) {
    clearTimeout(expirationTimer);
    const stored = storedSession();
    // An expired but renewable session is renewed before anyone is told it ended.
    if (stored?.refreshToken && stored.expiresAt <= Date.now() && listeners.size) {
      void refreshSession();
      return;
    }
    const session = readSession();
    // Never anchor a draft to cached claims after an unobserved refresh,
    // even if a subsequent listener subscribes before the next renewal.
    if (!session) profileVerified = false;
    if (!profileVerified || renewedRevision !== sessionRevision) renewalUsers = new WeakSet();
    if (session && profileVerified) renewalUsers.add(session.user);
    for (const callback of listeners) callback(session?.user || null);
    if (session && listeners.size) {
      const remaining = session.expiresAt - Date.now();
      expirationTimer = session.refreshToken
        ? setTimeout(refreshSession, Math.min(remaining > 2 * REFRESH_LEAD_MS ? remaining - REFRESH_LEAD_MS : remaining / 2, 2147483647))
        : setTimeout(notify, Math.min(remaining + 1, 2147483647));
    }
  }

  function transactions() {
    const stored = readJson(transactionKey);
    return Object.fromEntries(Object.entries(stored && typeof stored === 'object' ? stored : {}).filter(([, entry]) => (
      entry && typeof entry.verifier === 'string' && typeof entry.nonce === 'string'
      && Number.isFinite(entry.createdAt) && entry.createdAt <= Date.now()
      && Date.now() - entry.createdAt < TRANSACTION_TTL_MS && entry.redirectUri === redirectUri
    )));
  }

  async function metadata() {
    if (!metadataPromise) {
      metadataPromise = (async () => {
        const response = await fetch(discoveryUrl, { headers: { Accept: 'application/json' } });
        if (!response.ok) throw new Error(`OIDC discovery failed: HTTP ${response.status}`);
        const document = await response.json();
        const issuer = publicUrl(document.issuer, 'OIDC issuer').href.replace(/\/$/, '');
        if (authority && issuer !== authority) throw new Error('OIDC discovery issuer does not match the configured authority');
        publicUrl(document.authorization_endpoint, 'OIDC authorization endpoint');
        publicUrl(document.token_endpoint, 'OIDC token endpoint');
        if (document.end_session_endpoint) publicUrl(document.end_session_endpoint, 'OIDC logout endpoint');
        return document;
      })().catch(error => { metadataPromise = undefined; throw error; });
    }
    return metadataPromise;
  }

  function callbackParameters(value) {
    let url;
    try { url = new URL(value); } catch { throw new Error('Invalid authorization callback URL'); }
    if (typeof value !== 'string' || /[\u0000-\u0020\u007f]/.test(value)
        || value.includes('#') || value.split('?')[0] !== redirectUri) {
      throw new Error('Authorization callback URI does not match the configured redirect URI');
    }
    return url.searchParams;
  }

  async function exchangeCallback(callbackUrl) {
    const revision = sessionRevision;
    const params = callbackParameters(callbackUrl);
    const state = params.get('state');
    const pending = transactions();
    const transaction = state && Object.hasOwn(pending, state) ? pending[state] : null;
    if (!transaction) throw new Error('Login state is missing or expired. Restart sign-in.');
    delete pending[state];
    sessionStorage.setItem(transactionKey, JSON.stringify(pending));
    if (!authorizationTransport) {
      const cleanUrl = new URL(window.location.href);
      for (const key of ['code', 'state', 'error', 'error_description', 'session_state', 'iss']) cleanUrl.searchParams.delete(key);
      window.history.replaceState(window.history.state, '', cleanUrl.pathname + cleanUrl.search + cleanUrl.hash);
    }
    if (params.has('error')) throw new Error('Sign-in was not completed. Please try again.');
    const code = params.get('code');
    if (!code || params.getAll('code').length !== 1 || params.getAll('state').length !== 1) throw new Error('Invalid sign-in callback');
    const document = await metadata();
    if (params.has('iss') && params.get('iss') !== document.issuer) throw new Error('Sign-in callback issuer mismatch');
    const data = await requestTokens(document, { grant_type: 'authorization_code', client_id: clientId, redirect_uri: redirectUri, code, code_verifier: transaction.verifier }, 'Token exchange');
    const { claims, expiresAt, refreshToken } = verifyTokenResponse(data, document, { nonce: transaction.nonce });
    const roles = claims.realm_access?.roles || claims.roles;
    const identity = {
      id: claims.sub, user_id: claims.sub,
      email: typeof claims.email === 'string' ? claims.email : null,
      name: claims.name || claims.preferred_username || claims.email || claims.sub,
      firstName: claims.given_name || null, lastName: claims.family_name || null,
      roles: Array.isArray(roles) ? roles.filter(role => typeof role === 'string') : [],
    };
    const { user, verified } = await hydrateAppUser(identity, data.access_token);
    if (sessionRevision !== revision) throw new Error('Sign-in was cancelled. Restart sign-in.');
    sessionRevision += 1;
    profileVerified = verified;
    sessionStorage.setItem(sessionKey, JSON.stringify({
      accessToken: data.access_token, idToken: data.id_token, expiresAt, user, ...(refreshToken ? { refreshToken } : {}),
    }));
    notify();
    return { returnPath: safeReturnPath(transaction.returnPath, routes.post_login_default) };
  }

  async function requestTokens(document, form, label, signal) {
    const response = await fetch(document.token_endpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
      body: new URLSearchParams(form).toString(),
      ...(signal ? { signal } : {}),
    });
    if (!response.ok) throw new Error(`${label} failed: HTTP ${response.status}`);
    return response.json();
  }

  // Tokens come directly from the configured HTTPS token endpoint. Validate the
  // OIDC identity claims before using them; the API independently verifies
  // access tokens. A sign-in must return an ID token bound to its nonce. A
  // refresh may omit the ID token, and any it returns must name the same subject.
  function verifyTokenResponse(data, document, { nonce, subject }) {
    const refreshing = subject !== undefined;
    const now = Date.now() / 1000;
    let claims = null;
    if (!refreshing || data?.id_token !== undefined) {
      claims = jwtClaims(data?.id_token);
      let header;
      try { header = JSON.parse(atob(data.id_token.split('.')[0].replace(/-/g, '+').replace(/_/g, '/'))); } catch { header = null; }
      const audiences = typeof claims?.aud === 'string' ? [claims.aud] : claims?.aud;
      if (!claims || typeof header?.alg !== 'string' || header.alg === 'none' || !data.id_token.split('.')[2]
          || claims.iss !== document.issuer || !Array.isArray(audiences) || !audiences.includes(clientId)
          || (audiences.length > 1 && claims.azp !== clientId) || (claims.azp && claims.azp !== clientId)
          || typeof claims.sub !== 'string' || !claims.sub
          || (refreshing ? claims.sub !== subject : claims.nonce !== nonce)
          || !Number.isFinite(claims.exp) || claims.exp <= now
          || !Number.isFinite(claims.iat) || claims.iat > now + 60) throw new Error('Invalid OIDC identity token');
    }
    if (typeof data.access_token !== 'string' || !data.access_token.trim()
        || typeof data.token_type !== 'string' || data.token_type.toLowerCase() !== 'bearer') throw new Error('Invalid OIDC access token response');
    const accessClaims = jwtClaims(data.access_token);
    const lifetime = Number.isFinite(data.expires_in) && data.expires_in > 0 ? now + data.expires_in : accessClaims?.exp;
    const expiresAt = Math.min(lifetime, claims ? claims.exp : Infinity, Number.isFinite(accessClaims?.exp) ? accessClaims.exp : Infinity) * 1000;
    if (!Number.isFinite(expiresAt) || expiresAt <= Date.now()) throw new Error('OIDC token lifetime is missing or expired');
    const refreshToken = typeof data.refresh_token === 'string' && data.refresh_token.trim() ? data.refresh_token : null;
    return { claims, expiresAt, refreshToken };
  }

  // Short-lived access tokens (Keycloak issues five-minute ones by default)
  // would otherwise end the session mid-task. When the provider issued a
  // refresh token, renew shortly before expiry; a failed renewal leaves the
  // session to end at its own expiry, exactly as it would without one.
  async function refreshSession() {
    if (!refreshPromise) {
      refreshPromise = (async () => {
        const revision = sessionRevision;
        const stored = storedSession();
        if (!stored?.refreshToken) return;
        // A renewal must settle before the token it replaces expires, so a
        // stalled provider cannot keep an expired session looking signed in.
        const remaining = stored.expiresAt - Date.now();
        const budget = remaining > 0 ? Math.min(REFRESH_TIMEOUT_MS, remaining) : REFRESH_TIMEOUT_MS;
        const controller = new AbortController();
        let timer;
        try {
          const deadline = new Promise((_, reject) => {
            timer = setTimeout(() => { controller.abort(); reject(new Error('Token refresh timed out')); }, budget);
          });
          const { data, expiresAt, refreshToken, profile } = await Promise.race([(async () => {
            const document = await metadata();
            const form = { grant_type: 'refresh_token', client_id: clientId, refresh_token: stored.refreshToken };
            const data = await requestTokens(document, form, 'Token refresh', controller.signal);
            const verified = verifyTokenResponse(data, document, { subject: stored.user.id });
            // Only mounted consumers requesting continuity need a scope read.
            // Finish it inside the renewal deadline, before exposing the token.
            const profile = renewalObservers.size && sessionRevision === revision
              ? await hydrateAppUser(stored.user, data.access_token, controller.signal) : undefined;
            return { data, ...verified, profile };
          })(), deadline]);
          // An ordinary renewal retains any concurrent profile hydration.
          const current = storedSession();
          if (sessionRevision !== revision || current?.refreshToken !== stored.refreshToken) return;
          sessionStorage.setItem(sessionKey, JSON.stringify({
            ...current,
            user: !profile ? current.user : profile.verified ? profile.user : withoutAppScope({ ...current.user, roles: [] }),
            accessToken: data.access_token, idToken: data.id_token ?? current.idToken, expiresAt,
            refreshToken: refreshToken || current.refreshToken,
          }));
          profileVerified = profile?.verified === true;
          if (profileVerified) return revision;
        } catch {
          const current = storedSession();
          if (sessionRevision === revision && current?.refreshToken === stored.refreshToken) {
            const { refreshToken: _spent, ...rest } = current;
            sessionStorage.setItem(sessionKey, JSON.stringify(rest));
          }
        } finally {
          clearTimeout(timer);
        }
      })().finally(() => { refreshPromise = undefined; });
    }
    const renewedRevision = await refreshPromise;
    notify(renewedRevision);
  }

  function handleCallback(callbackUrl) {
    const value = callbackUrl === undefined ? window.location.href : callbackUrl;
    if (callbackPromise) {
      if (callbackUrl === undefined || value === callbackInProgress) return callbackPromise;
      return Promise.reject(new Error('A different sign-in callback is already in progress'));
    }
    // Reject unrelated native links before consuming state or changing identity.
    try { callbackParameters(value); } catch (error) { return Promise.reject(error); }
    callbackInProgress = value;
    callbackPromise = exchangeCallback(value).catch(error => {
      sessionStorage.removeItem(sessionKey);
      notify();
      throw error;
    }).finally(() => { callbackPromise = undefined; callbackInProgress = undefined; });
    return callbackPromise;
  }

  return {
    routes,
    getCurrentUser: async () => {
      const stored = storedSession();
      if (stored?.refreshToken && stored.expiresAt <= Date.now()) await refreshSession();
      const revision = sessionRevision;
      const session = readSession();
      if (!session) return null;
      const { user, verified } = await hydrateAppUser(session.user, session.accessToken);
      // Never overwrite a renewed scope with the prior token's late profile.
      const current = readSession();
      if (sessionRevision !== revision || current?.user.id !== session.user.id) return null;
      if (current.accessToken !== session.accessToken) return current.user;
      sessionStorage.setItem(sessionKey, JSON.stringify({ ...current, user }));
      profileVerified = verified;
      if (!verified) renewalUsers = new WeakSet();
      return user;
    },
    // Presentation continuity only. Route checks still receive every new user.
    observeSessionRenewals: () => {
      const observer = {};
      renewalObservers.add(observer);
      return () => { renewalObservers.delete(observer); };
    },
    isSessionRenewal: (previous, next) => renewalUsers.has(previous) && renewalUsers.has(next),
    getAccessToken: () => readSession()?.accessToken || null,
    onAuthStateChange: callback => {
      listeners.add(callback);
      notify();
      return () => { listeners.delete(callback); if (!listeners.size) clearTimeout(expirationTimer); };
    },
    login: async ({ returnPath, reauthenticate = false } = {}) => {
      if (typeof reauthenticate !== 'boolean') throw new Error('Reauthentication must be a boolean');
      if (authorizationTransport && authorizationPending) throw new Error('Authorization is already in progress');
      if (authorizationTransport) authorizationPending = true;
      const revision = sessionRevision;
      let state;
      try {
        authorizationTransport?.prepare?.();
        const document = await metadata();
        const verifier = randomValue();
        const challenge = base64Url(new Uint8Array(await window.crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))));
        if (sessionRevision !== revision) throw new Error('Sign-in was cancelled. Restart sign-in.');
        state = randomValue();
        const nonce = randomValue();
        const pending = transactions();
        pending[state] = { verifier, nonce, createdAt: Date.now(), redirectUri, returnPath: safeReturnPath(returnPath, routes.post_login_default) };
        sessionStorage.setItem(transactionKey, JSON.stringify(pending));
        const url = new URL(document.authorization_endpoint);
        for (const [key, value] of Object.entries({ client_id: clientId, redirect_uri: redirectUri, response_type: 'code', scope, code_challenge: challenge, code_challenge_method: 'S256', state, nonce })) url.searchParams.set(key, value);
        if (reauthenticate) url.searchParams.set('prompt', 'login');
        if (!authorizationTransport) { window.location.assign(url.href); return; }
        const callbackUrl = await authorizationTransport.open({ url: url.href, callbackUri: redirectUri });
        if (sessionRevision !== revision) throw new Error('Sign-in was cancelled. Restart sign-in.');
        if (callbackParameters(callbackUrl).get('state') !== state) throw new Error('Invalid sign-in callback state');
        return await handleCallback(callbackUrl);
      } finally {
        if (authorizationTransport) {
          const pending = transactions();
          if (state) delete pending[state];
          sessionStorage.setItem(transactionKey, JSON.stringify(pending));
          authorizationPending = false;
          authorizationTransport.cancel?.();
        }
      }
    },
    hasPendingAuthorization: () => Object.keys(transactions()).length > 0,
    logout: async () => {
      const session = readSession();
      sessionRevision += 1;
      sessionStorage.removeItem(sessionKey);
      sessionStorage.removeItem(transactionKey);
      notify();
      if (authorizationTransport && !authorizationPending) authorizationTransport.prepare?.();
      let document;
      try { document = await metadata(); } catch { /* Local logout still succeeds. */ }
      if (!document?.end_session_endpoint) {
        authorizationTransport?.cancel?.();
        window.location.assign(routes.logout); return;
      }
      const url = new URL(document.end_session_endpoint);
      url.searchParams.set('client_id', clientId);
      url.searchParams.set('post_logout_redirect_uri', authorizationTransport ? redirectUri : new URL(routes.logout, window.location.origin).href);
      if (session?.idToken) url.searchParams.set('id_token_hint', session.idToken);
      if (!authorizationTransport) { window.location.assign(url.href); return; }
      if (authorizationPending) throw new Error('Authorization is already in progress');
      authorizationPending = true;
      try {
        const state = randomValue();
        const startedAt = Date.now();
        url.searchParams.set('state', state);
        const callbackUrl = await authorizationTransport.open({ url: url.href, callbackUri: redirectUri });
        const params = callbackParameters(callbackUrl);
        if (params.getAll('state').length !== 1 || params.get('state') !== state
            || params.has('code') || params.has('error') || Date.now() < startedAt
            || Date.now() - startedAt > TRANSACTION_TTL_MS) {
          throw new Error('Invalid sign-out callback');
        }
        window.location.assign(routes.logout);
      } finally {
        authorizationPending = false;
        authorizationTransport.cancel?.();
      }
    },
    handleCallback,
  };
}

/** One verified bootstrap, shared by shell navigation and the chosen auth adapter. */
export async function loadShellAuth({ apiBaseUrl = '', createAppAuthAdapter, env = {} } = {}) {
  const response = await fetch(`${apiBaseUrl.replace(/\/$/, '')}/api/shell-config`, { headers: { Accept: 'application/json' } });
  if (!response.ok) throw new Error(`Application sign-in configuration failed: HTTP ${response.status}`);
  const shellConfig = await response.json();
  const runtime = validateAuthBootstrap(shellConfig.auth);
  const options = { authConfig: shellConfig.auth, appId: shellConfig.appId, env, apiBaseUrl,
    ...(window.self !== window.top ? { authorizationTransport: createBrowserAuthorizationTransport() } : {}),
  };
  const authAdapter = await (runtime.enabled && shellConfig.auth.required && typeof createAppAuthAdapter === 'function'
    ? createAppAuthAdapter(options) : createAuthAdapter(options));
  for (const name of ['getCurrentUser', 'getAccessToken', 'onAuthStateChange', 'login', 'logout']) {
    if (typeof authAdapter?.[name] !== 'function') throw new Error(`App authentication adapter is missing ${name}`);
  }
  return { authAdapter, shellConfig };
}
