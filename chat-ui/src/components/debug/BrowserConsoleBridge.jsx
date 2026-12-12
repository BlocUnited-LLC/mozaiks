import { useLayoutEffect, useMemo, useRef } from 'react';

const GLOBAL_KEY = '__mozaiksBrowserConsoleBridgeState__';
const DEFAULT_BATCH_SIZE = 25;
const DEFAULT_FLUSH_INTERVAL_MS = 500;
const MAX_SAFE_STRING_LENGTH = 4000;

function getGlobalState() {
  if (typeof window === 'undefined') {
    return null;
  }

  if (!window[GLOBAL_KEY]) {
    window[GLOBAL_KEY] = {
      owners: new Map(),
      generation: 0,
      scopeKey: null,
      patched: false,
      enabled: false,
      endpointUrl: null,
      metadata: {},
      buffer: [],
      flushTimer: null,
      originalConsole: null,
      originalOnError: null,
      originalOnUnhandledRejection: null,
    };
  }

  return window[GLOBAL_KEY];
}

function normalizeEndpointUrl(endpointUrl) {
  if (typeof endpointUrl !== 'string' || !endpointUrl.trim()) {
    return null;
  }

  const trimmed = endpointUrl.trim().replace(/\/+$/, '');
  return `${trimmed}/api/debug/client-console`;
}

function safeString(value) {
  if (value === null || value === undefined) {
    return null;
  }
  if (typeof value === 'string') {
    return value.length > MAX_SAFE_STRING_LENGTH
      ? `${value.slice(0, MAX_SAFE_STRING_LENGTH)}…[truncated]`
      : value;
  }
  if (typeof value === 'number' || typeof value === 'boolean') {
    return value;
  }
  if (typeof value === 'bigint') {
    return value.toString();
  }
  if (value instanceof Error) {
    return {
      name: value.name,
      message: value.message,
      stack: value.stack || null,
    };
  }
  if (value instanceof Date) {
    return value.toISOString();
  }
  if (typeof value === 'function') {
    return '[Function]';
  }
  if (typeof value === 'symbol') {
    return value.toString();
  }
  return value;
}

function safeSerialize(value, depth = 2, seen = new WeakSet()) {
  if (value === null || value === undefined) {
    return value;
  }
  if (typeof value === 'string') {
    return safeString(value);
  }
  if (typeof value === 'number' || typeof value === 'boolean' || typeof value === 'bigint') {
    return safeString(value);
  }
  if (typeof value === 'function' || typeof value === 'symbol') {
    return safeString(value);
  }
  if (value instanceof Error) {
    return safeString(value);
  }
  if (Array.isArray(value)) {
    if (depth <= 0) {
      return '[Array]';
    }
    return value.slice(0, 20).map((item) => safeSerialize(item, depth - 1, seen));
  }
  if (typeof value === 'object') {
    if (seen.has(value)) {
      return '[Circular]';
    }
    if (depth <= 0) {
      return '[Object]';
    }
    seen.add(value);
    const out = {};
    for (const [key, item] of Object.entries(value)) {
      if (key === 'stack' && typeof item === 'string') {
        out[key] = safeString(item);
      } else {
        out[key] = safeSerialize(item, depth - 1, seen);
      }
    }
    seen.delete(value);
    return out;
  }
  return safeString(value);
}

function captureWindowMetadata() {
  if (typeof window === 'undefined') {
    return {};
  }

  const url = new URL(window.location.href);
  return {
    app_id: url.searchParams.get('app_id') || url.searchParams.get('appId') || null,
    chat_id: url.searchParams.get('chat_id') || url.searchParams.get('chatId') || null,
    workflow_name: url.searchParams.get('workflow') || url.searchParams.get('workflow_name') || null,
    conversation_mode: url.searchParams.get('mode') || url.searchParams.get('conversation_mode') || null,
    pathname: url.pathname,
    href: url.href,
    origin: url.origin,
    title: typeof document !== 'undefined' ? document.title || null : null,
  };
}

function createRecord(level, method, args, metadata, category = 'console') {
  const timestamp = new Date().toISOString();
  const safeArgs = Array.isArray(args) ? args.map((arg) => safeSerialize(arg)) : [];
  const message = safeArgs
    .map((arg) => {
      if (typeof arg === 'string') return arg;
      try {
        return JSON.stringify(arg);
      } catch {
        return String(arg);
      }
    })
    .join(' ');

  return {
    category,
    level,
    method,
    message,
    args: safeArgs,
    timestamp,
    ...metadata,
  };
}

function isCurrent(state, generation) {
  return state.enabled && state.generation === generation;
}

function scheduleFlush(state, reason = 'timer') {
  if (!state.enabled || state.flushTimer) return;
  const generation = state.generation;
  state.flushTimer = window.setTimeout(() => {
    if (!isCurrent(state, generation)) return;
    state.flushTimer = null;
    void flushBuffer(state, reason);
  }, DEFAULT_FLUSH_INTERVAL_MS);
}

async function postPayload(endpointUrl, payload) {
  const json = JSON.stringify(payload);
  const blob = new Blob([json], { type: 'application/json' });
  if (typeof navigator !== 'undefined' && typeof navigator.sendBeacon === 'function') {
    try {
      if (navigator.sendBeacon(endpointUrl, blob)) return true;
    } catch {
      // Fall through to fetch.
    }
  }
  const response = await fetch(endpointUrl, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: json,
    keepalive: true,
    credentials: 'include',
  });
  return response.ok;
}

async function flushBuffer(state, reason = 'manual') {
  if (!state.enabled || !state.endpointUrl || !state.buffer.length) return;
  const generation = state.generation;
  const endpointUrl = state.endpointUrl;
  const entries = state.buffer.splice(0, state.buffer.length);
  const payload = {
    source: 'browser_console',
    reason,
    metadata: { ...captureWindowMetadata(), ...state.metadata },
    entries,
    sent_at: new Date().toISOString(),
  };
  try {
    const ok = await postPayload(endpointUrl, payload);
    if (!ok && isCurrent(state, generation)) {
      state.buffer.unshift(...entries.slice(0, DEFAULT_BATCH_SIZE));
    }
  } catch {
    if (isCurrent(state, generation)) {
      state.buffer.unshift(...entries.slice(0, DEFAULT_BATCH_SIZE));
    }
  }
}

function patchConsole(state) {
  if (state.patched || !state.enabled || typeof window === 'undefined') return;
  const generation = state.generation;
  const originalConsole = { ...window.console };
  const originalOnError = window.onerror;
  const originalOnUnhandledRejection = window.onunhandledrejection;
  state.originalConsole = originalConsole;
  state.originalOnError = originalOnError;
  state.originalOnUnhandledRejection = originalOnUnhandledRejection;

  ['log', 'info', 'warn', 'error', 'debug', 'trace'].forEach((method) => {
    const original = typeof originalConsole[method] === 'function'
      ? originalConsole[method].bind(window.console) : null;
    window.console[method] = (...args) => {
      try { original?.(...args); } catch { /* Preserve the page if console is unavailable. */ }
      if (!isCurrent(state, generation)) return;
      try {
        state.buffer.push(createRecord(method, method, args, state.metadata, 'console'));
        if (state.buffer.length >= DEFAULT_BATCH_SIZE) void flushBuffer(state, 'batch');
        else scheduleFlush(state);
      } catch { /* Diagnostics must not break the app. */ }
    };
  });

  window.onerror = (message, source, lineno, colno, error) => {
    if (isCurrent(state, generation)) {
      try {
        state.buffer.push({
          category: 'error', level: 'error', method: 'window.onerror',
          message: safeString(message), args: [], timestamp: new Date().toISOString(),
          source: safeString(source), lineno: lineno ?? null, colno: colno ?? null,
          error: safeSerialize(error), ...state.metadata,
        });
        void flushBuffer(state, 'window.onerror');
      } catch { /* Diagnostics must not break the app. */ }
    }
    if (typeof originalOnError === 'function') {
      try { return originalOnError(message, source, lineno, colno, error); } catch { return false; }
    }
    return false;
  };
  window.onunhandledrejection = (event) => {
    if (isCurrent(state, generation)) {
      try {
        state.buffer.push({
          category: 'error', level: 'error', method: 'unhandledrejection',
          message: 'Unhandled promise rejection', args: [safeSerialize(event?.reason)],
          timestamp: new Date().toISOString(), reason: safeSerialize(event?.reason), ...state.metadata,
        });
        void flushBuffer(state, 'unhandledrejection');
      } catch { /* Diagnostics must not break the app. */ }
    }
    if (typeof originalOnUnhandledRejection === 'function') {
      try { return originalOnUnhandledRejection(event); } catch { return undefined; }
    }
    return undefined;
  };
  state.patched = true;
}

function resetBridge(state) {
  // Never flush old authority on teardown, disable, or app/actor replacement.
  state.enabled = false;
  state.generation += 1;
  if (state.flushTimer) window.clearTimeout(state.flushTimer);
  state.flushTimer = null;
  state.buffer = [];
  if (state.patched) {
    ['log', 'info', 'warn', 'error', 'debug', 'trace'].forEach((method) => {
      window.console[method] = state.originalConsole[method];
    });
    window.onerror = state.originalOnError;
    window.onunhandledrejection = state.originalOnUnhandledRejection;
  }
  state.patched = false;
  state.endpointUrl = null;
  state.scopeKey = null;
  state.metadata = {};
}

function reconcileOwners(state) {
  const owners = [...state.owners.values()];
  const first = owners[0];
  // Unknown and conflicting authorities fail closed, including disabled owners.
  const consistent = first?.endpointUrl && first?.scopeKey && owners.every(owner =>
    owner.endpointUrl === first.endpointUrl && owner.scopeKey === first.scopeKey);
  const active = consistent && owners.find(owner => owner.enabled);
  if (!active) {
    resetBridge(state);
    return;
  }
  if (state.endpointUrl !== active.endpointUrl || state.scopeKey !== active.scopeKey) {
    resetBridge(state);
  }
  state.endpointUrl = active.endpointUrl;
  state.scopeKey = active.scopeKey;
  state.metadata = { ...active.metadata, bridge: 'browser_console' };
  state.enabled = true;
  patchConsole(state);
}

function useBrowserConsoleBridge(endpointUrl, metadata, enabled, scopeKey) {
  const ownerId = useRef(Symbol('browser-console-owner'));
  const stableMetadata = useMemo(() => metadata || {}, [JSON.stringify(metadata || {})]);
  useLayoutEffect(() => {
    const state = getGlobalState();
    if (!state) return undefined;
    const id = ownerId.current;
    state.owners.set(id, {
      endpointUrl: normalizeEndpointUrl(endpointUrl),
      scopeKey: typeof scopeKey === 'string' && scopeKey.trim() ? scopeKey : null,
      enabled: enabled === true,
      metadata: stableMetadata,
    });
    reconcileOwners(state);
    const handleVisibilityChange = () => {
      if (document.visibilityState === 'hidden') void flushBuffer(state, 'visibilitychange');
    };
    const handlePageHide = () => { void flushBuffer(state, 'pagehide'); };
    window.addEventListener('visibilitychange', handleVisibilityChange);
    window.addEventListener('pagehide', handlePageHide);
    return () => {
      window.removeEventListener('visibilitychange', handleVisibilityChange);
      window.removeEventListener('pagehide', handlePageHide);
      resetBridge(state);
      state.owners.delete(id);
      reconcileOwners(state);
    };
  }, [enabled, endpointUrl, scopeKey, stableMetadata]);
}

export default function BrowserConsoleBridge({
  endpointUrl = null,
  metadata = {},
  enabled = false,
  scopeKey = null,
}) {
  useBrowserConsoleBridge(endpointUrl, metadata, enabled, scopeKey);
  return null;
}
