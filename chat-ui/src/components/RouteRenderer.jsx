/**
 * Route Renderer
 *
 * ChatPage owns the core chat routes and the undeclared-root fallback.
 * Platform extensions are registered explicitly at shell bootstrap and routed
 * through backend navigation entries composed from page/UI/workflow owner manifests.
 * app.json controls `landing_spot`; shell.json controls header chrome.
 * All routes require auth unless explicitly opted out via meta.requiresAuth: false.
 *
 * @module @mozaiks/chat-ui/components/RouteRenderer
 */

import { Suspense, useMemo, useEffect, useState, useCallback, useRef } from 'react';
import { Routes, Route, Navigate, useNavigate, useParams, useLocation } from 'react-router-dom';
import { useNavigation } from '../providers/NavigationProvider';
import { getComponent, hasComponent } from '../registry/componentRegistry';
import { TransitionScreen } from '../ui/screens/TransitionScreen';
import { useChatUI } from '../context/ChatUIContext';
import { authFetch } from '../adapters/api';
import Header from './layout/Header';
import Footer from './layout/Footer';
import MobileBottomBar from './layout/MobileBottomBar';
import { useTheme } from '../styles/useTheme';
import { getChatBackgroundSrc } from '../styles/brandAssets';
import { getUserRoles, roleMatches } from '../navigation/shellActions';
import { safeReturnPath } from '../auth/authAdapter.js';
import { getShellRoutes } from '../navigation/shellRoutes';

const resolveRouteAppId = (config, user) => {
  return (
    user?.app_id ||
    config?.chat?.defaultAppId ||
    config?.appId ||
    config?.app_id ||
    'default'
  );
};

const resolveRouteUserId = (user) => {
  return (
    user?.id ||
    user?.user_id ||
    user?.email ||
    null
  );
};

const buildWorkflowChatPath = (workflowId, chatId) => {
  const params = new URLSearchParams({
    mode: 'workflow',
    workflow: String(workflowId),
    chat_id: String(chatId),
  });
  return `/chat?${params.toString()}`;
};

const resolveShellMode = (route, chrome) => {
  const declared =
    route?.meta?.shellMode ||
    route?.meta?.shell_mode ||
    route?.shellMode ||
    route?.shell_mode;
  if (declared && chrome?.modes?.[declared]) return declared;
  if (chrome?.defaultMode && chrome?.modes?.[chrome.defaultMode]) return chrome.defaultMode;
  return 'standard';
};

const isChromeSlotVisible = (value, fallback = false) => {
  if (value === undefined || value === null) return fallback;
  if (typeof value === 'string') return !['hidden', 'false', 'none'].includes(value.toLowerCase());
  return value !== false;
};

const viewportClassName = ({ desktop, mobile }) => {
  if (desktop && mobile) return '';
  if (desktop && !mobile) return 'hidden md:block';
  if (!desktop && mobile) return 'md:hidden';
  return 'hidden';
};

const getAccessToken = () => {
  if (typeof window !== 'undefined' && window.mozaiksAuth?.getAccessToken) {
    return window.mozaiksAuth.getAccessToken();
  }
  if (typeof localStorage === 'undefined') return null;
  return (
    localStorage.getItem('mozaiks_access_token') ||
    localStorage.getItem('chatui_token') ||
    localStorage.getItem('access_token')
  );
};

const authHeaders = () => {
  const token = getAccessToken();
  return token ? { Authorization: `Bearer ${token}` } : {};
};

const getValueByPath = (source, path) => {
  if (!source || typeof path !== 'string' || !path) return undefined;
  return path.split('.').reduce((current, key) => (
    current && typeof current === 'object' ? current[key] : undefined
  ), source);
};

const resolveRouteAuthParam = (value, { routeParams, query, route, user }) => {
  if (typeof value !== 'string') return value;
  if (value.startsWith('$route.')) return routeParams[value.slice('$route.'.length)] || '';
  if (value.startsWith('$query.')) return query.get(value.slice('$query.'.length)) || '';
  if (value.startsWith('$meta.')) return getValueByPath(route?.meta, value.slice('$meta.'.length)) || '';
  if (value.startsWith('$user.')) return getValueByPath(user, value.slice('$user.'.length)) || '';
  if (value === '$path') return route?.path || '';
  return value;
};

const buildRouteAuthInput = (routeAuth, context) => {
  const params = routeAuth?.params && typeof routeAuth.params === 'object' ? routeAuth.params : {};
  return Object.fromEntries(
    Object.entries(params).map(([key, value]) => [key, resolveRouteAuthParam(value, context)])
  );
};

const RouteAccessDenied = ({ message = 'You do not have access to this page.' }) => (
  <div className="flex min-h-screen items-center justify-center bg-background px-6">
    <div className="max-w-md rounded-xl border border-border bg-card p-6 text-center shadow-sm">
      <h1 className="text-lg font-semibold text-foreground">Access denied</h1>
      <p className="mt-2 text-sm text-muted-foreground">{message}</p>
    </div>
  </div>
);

/**
 * Default loading component for lazy-loaded routes
 */
const DefaultLoadingFallback = () => (
  <div className="flex items-center justify-center min-h-screen bg-background">
    <div className="flex flex-col items-center gap-3">
      <div className="h-8 w-8 animate-spin rounded-full border-2 border-primary border-t-transparent" />
      <p className="text-sm text-muted-foreground">Loading…</p>
    </div>
  </div>
);

/**
 * Component for rendering 404 / not found pages
 */
const NotFoundPage = () => (
  <div className="flex items-center justify-center min-h-screen bg-background">
    <div className="text-center">
      <h1 className="text-4xl font-black text-foreground mb-4">404</h1>
      <p className="text-muted-foreground">Page not found</p>
    </div>
  </div>
);

/**
 * Component for rendering when a registered component is not found
 */
const ComponentNotFound = ({ componentName }) => (
  <div className="flex items-center justify-center min-h-screen bg-background">
    <div className="rounded-xl border border-destructive/40 bg-destructive/10 p-8 text-center max-w-md">
      <h1 className="text-lg font-black text-destructive mb-3">Component Not Registered</h1>
      <p className="text-sm text-muted-foreground mb-2">
        <code className="font-mono text-foreground">{componentName}</code> is referenced in navigation but not registered.
      </p>
      <p className="text-xs text-muted-foreground">
        Register it using: <code className="font-mono">registerComponent('{componentName}', YourComponent)</code>
      </p>
    </div>
  </div>
);

/**
 * TransitionRoute — mounts a shell transition directly.
 *
 * When the user resolves:
 *   - backend resolves the transition against SessionRouter
 *   - next transition -> mount it
 *   - workflow target -> backend creates the chat session and returns chat_id
 *
 * Shell entry points use route.transition. When a route enters a workflow
 * sequence, the route-level sequence id is forwarded so branch transitions can
 * keep or override the active journey explicitly.
 */
function TransitionRoute({ route }) {
  const navigate = useNavigate();
  const { user, config, auth } = useChatUI();
  const [currentTransitionId, setCurrentTransitionId] = useState(null);
  const [currentJourneyId, setCurrentJourneyId] = useState(route.sequence || null);
  const [accumulatedContext, setAccumulatedContext] = useState({});
  const [buildRegistryId, setBuildRegistryId] = useState(null);
  const [refinementModel, setRefinementModel] = useState(null);
  const entryTransitionId = route.transition || null;
  const resolvedAppId = resolveRouteAppId(config, user);
  const resolvedUserId = resolveRouteUserId(user);

  useEffect(() => {
    if (entryTransitionId) {
      setCurrentTransitionId(entryTransitionId);
    }
  }, [entryTransitionId]);

  const handleNavigate = useCallback(
    async (option_id = null, contextVariables = {}, launchOptions = {}) => {
      const mergedContext = { ...accumulatedContext, ...contextVariables };
      if (option_id != null) setAccumulatedContext(mergedContext);
      const selectedRegistryId = launchOptions.build_registry_id || buildRegistryId;
      if (selectedRegistryId) setBuildRegistryId(selectedRegistryId);
      const selectedModel = launchOptions.refinement_model || refinementModel;
      if (selectedModel) setRefinementModel(selectedModel);

      try {
        const res = await authFetch('/api/transitions/resolve', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            transition_id: currentTransitionId,
            option_id,
            journey_id: currentJourneyId,
            context_variables: mergedContext,
            app_id: resolvedAppId,
            user_id: resolvedUserId,
            ...(selectedRegistryId ? { build_registry_id: selectedRegistryId } : {}),
            ...(selectedModel ? { refinement_model: selectedModel } : {}),
          }),
        }, { auth });

        if (!res.ok) {
          const err = await res.json().catch(() => ({ detail: res.statusText }));
          throw new Error(err.detail || 'Failed to resolve transition');
        }

        const data = await res.json();
        if (data.resolution_type === 'transition' && data.transition?.id) {
          setAccumulatedContext(data.context_variables ?? mergedContext);
          setCurrentTransitionId(data.transition.id);
          if (data.journey_id && data.journey_id !== currentJourneyId) {
            setCurrentJourneyId(data.journey_id);
          }
          return true;
        }

        if (['workflow', 'chat_session'].includes(data.resolution_type) && data.chat_id && data.workflow_id) {
          navigate(buildWorkflowChatPath(data.workflow_id, data.chat_id));
          return true;
        }

        throw new Error('Transition resolution returned an unsupported response');
      } catch (err) {
        // Swallowing this stranded the user on a dead button: the balance gate
        // rejects with a 400 whose detail explains exactly what to do, and it
        // only ever reached the console. Let it reach the screen.
        console.error('❌ [TransitionRoute] transition resolution failed:', err);
        throw err;
      }
    },
    [accumulatedContext, auth, buildRegistryId, currentJourneyId, currentTransitionId, navigate, refinementModel, resolvedAppId, resolvedUserId]
  );

  if (!currentTransitionId) return null;

  return <TransitionScreen transitionId={currentTransitionId} onNavigate={handleNavigate}
    context={{ ...accumulatedContext, ...(buildRegistryId ? { build_registry_id: buildRegistryId } : {}) }} />;
}

function WorkflowEntryRoute({ route }) {
  const navigate = useNavigate();
  const { user, config, auth } = useChatUI();
  const [error, setError] = useState(null);
  const workflowId = route.workflow || null;
  const resolvedAppId = resolveRouteAppId(config, user);
  const resolvedUserId = resolveRouteUserId(user);

  useEffect(() => {
    if (!workflowId) return undefined;
    let cancelled = false;

    async function startWorkflow() {
      try {
        const res = await authFetch('/api/workflows/trigger', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            workflow_id: workflowId,
            trigger_source: 'route',
            journey_id: route.sequence || null,
            context_variables: route.context_variables || {},
            app_id: resolvedAppId,
            user_id: resolvedUserId,
          }),
        }, { auth });

        if (!res.ok) {
          const err = await res.json().catch(() => ({ detail: res.statusText }));
          throw new Error(err.detail || 'Failed to start workflow');
        }

        const data = await res.json();
        if (!cancelled && data.chat_id && data.workflow_id) {
          navigate(buildWorkflowChatPath(data.workflow_id, data.chat_id), { replace: true });
        }
      } catch (err) {
        if (!cancelled) setError(err);
      }
    }

    startWorkflow();
    return () => {
      cancelled = true;
    };
  }, [auth, workflowId, route, navigate, resolvedAppId, resolvedUserId]);

  if (error) {
    return <ComponentNotFound componentName={`Workflow route ${workflowId}: ${error.message}`} />;
  }
  return <DefaultLoadingFallback />;
}

function ShellChromeLayout({ children, route }) {
  const { user, config } = useChatUI();
  const { chrome, mobile } = useNavigation();
  const defaultAppId = config?.chat?.defaultAppId || null;
  const { theme: chatTheme, loading: themeLoading } = useTheme(defaultAppId);
  const chatBackgroundSrc = getChatBackgroundSrc(chatTheme);
  const shellMode = resolveShellMode(route, chrome);
  const modeChrome = chrome?.modes?.[shellMode] || chrome?.modes?.standard || {};
  const desktopChrome = modeChrome.desktop || {};
  const mobileChrome = modeChrome.mobile || {};

  const showHeaderDesktop = isChromeSlotVisible(desktopChrome.header, true);
  const showHeaderMobile = isChromeSlotVisible(mobileChrome.header, true);
  const showFooterDesktop = isChromeSlotVisible(desktopChrome.footer, false);
  const showFooterMobile = isChromeSlotVisible(mobileChrome.footer, false);
  const showBottomBarMobile = isChromeSlotVisible(mobileChrome.bottomBar, false)
    && mobile?.bottomBar?.visible !== false;

  const frameClassName = [
    'relative z-0 flex min-h-screen flex-col',
    showHeaderMobile ? 'pt-14' : 'pt-0',
    showHeaderDesktop ? 'md:pt-16' : 'md:pt-0',
    showBottomBarMobile ? 'pb-20' : 'pb-0',
    'md:pb-0',
  ].join(' ');
  const headerClassName = viewportClassName({ desktop: showHeaderDesktop, mobile: showHeaderMobile });
  const footerClassName = viewportClassName({ desktop: showFooterDesktop, mobile: showFooterMobile });

  return (
    <div className="relative min-h-screen overflow-hidden bg-[var(--color-background)] text-[var(--color-text-primary)]">
      {chatBackgroundSrc && (
        <img src={chatBackgroundSrc} alt="" className="fixed inset-0 -z-10 h-full w-full object-cover" />
      )}
      {(showHeaderDesktop || showHeaderMobile) && (
        <div className={headerClassName}>
          <Header
            user={user}
            chatTheme={chatTheme}
            themeLoading={themeLoading}
            route={route}
            shellMode={shellMode}
            hasMobileBottomBar={showBottomBarMobile}
          />
        </div>
      )}
      <div className={frameClassName}>
        <main id="main-content" tabIndex={-1} className="flex min-h-0 flex-1 flex-col outline-none">{children}</main>
        {(showFooterDesktop || showFooterMobile) && (
          <div className={footerClassName}>
            <Footer />
          </div>
        )}
      </div>
      {showBottomBarMobile && (
        <div className="md:hidden">
          <MobileBottomBar route={route} shellMode={shellMode} />
        </div>
      )}
    </div>
  );
}

/**
 * RouteWrapper - Handles auth checks and meta for individual routes
 */
const RouteWrapper = ({
  route,
  component: Component,
  isAuthenticated,
  onAuthRequired,
  wrapInAppShell = false,
}) => {
  const { meta = {} } = route;
  const routeParams = useParams();
  const location = useLocation();
  const { user, config, loading: authLoading } = useChatUI();
  const { navigation } = useNavigation();
  // A replacement trusted user can represent a new sign-in with identical claims.
  const trustedUser = useRef({ user, revision: 0 });
  if (trustedUser.current.user !== user) {
    trustedUser.current = { user, revision: trustedUser.current.revision + 1 };
  }
  const authBootstrap = navigation?.auth ?? config?.auth;
  const userRoles = useMemo(() => getUserRoles(user), [user]);
  const requiredRoles = meta.requiresRole || meta.requiredRole || meta.roles;
  const hasRequiredRole = roleMatches(requiredRoles, userRoles);
  const routeAuth = meta.routeAuth && typeof meta.routeAuth === 'object' ? meta.routeAuth : null;
  const input = buildRouteAuthInput(routeAuth, {
    routeParams, query: new URLSearchParams(location.search), route, user,
  });
  const routeAuthKey = JSON.stringify({
    path: location.pathname,
    params: routeParams,
    routeAuth,
    input,
    requiresAuth: meta.requiresAuth,
    requiredRoles,
    isAuthenticated,
    authLoading,
    userRevision: trustedUser.current.revision,
    configuredApps: {
      appId: config?.appId, app_id: config?.app_id,
      defaultAppId: config?.chat?.defaultAppId, navigationAppId: navigation?.appId,
    },
    auth: {
      required: authBootstrap?.required,
      runtime: {
        enabled: authBootstrap?.runtime?.enabled,
        provider: authBootstrap?.runtime?.provider,
        local_development: authBootstrap?.runtime?.local_development,
      },
      frontend: {
        authority: authBootstrap?.frontend?.authority,
        discovery_url: authBootstrap?.frontend?.discovery_url,
        client_id: authBootstrap?.frontend?.client_id,
      },
    },
    principal: {
      id: user?.id, user_id: user?.user_id, sub: user?.sub, issuer: user?.iss || user?.issuer,
      email: user?.email, app_id: resolveRouteAppId(config, user),
      tenant_id: user?.tenant_id, workspace_id: user?.workspace_id,
      roles: userRoles, scopes: user?.scopes, is_admin: user?.is_admin === true,
    },
  });
  const [routeAuthState, setRouteAuthState] = useState({ key: '', status: 'idle', message: '' });

  useEffect(() => {
    if (meta.title) {
      const appName = document.title.split(' - ')[0] || 'Mozaiks';
      document.title = `${meta.title} - ${appName}`;
    }
  }, [meta.title]);

  useEffect(() => {
    if (!routeAuth) {
      setRouteAuthState({ key: routeAuthKey, status: 'allowed', message: '' });
      return undefined;
    }
    if (authLoading || (meta.requiresAuth && !isAuthenticated)) {
      setRouteAuthState({ key: routeAuthKey, status: 'idle', message: '' });
      return undefined;
    }
    if (!hasRequiredRole) {
      setRouteAuthState({ key: routeAuthKey, status: 'idle', message: '' });
      return undefined;
    }
    const moduleName = typeof routeAuth.module === 'string' ? routeAuth.module.trim() : '';
    const actionName = typeof routeAuth.action === 'string' ? routeAuth.action.trim() : '';
    if (!moduleName || !actionName) {
      setRouteAuthState({
        key: routeAuthKey,
        status: 'denied',
        message: 'Route authorization is not configured correctly.',
      });
      return undefined;
    }

    const controller = new AbortController();
    setRouteAuthState({ key: routeAuthKey, status: 'loading', message: '' });

    fetch(`/api/modules/${encodeURIComponent(moduleName)}/${encodeURIComponent(actionName)}`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'application/json',
        ...authHeaders(),
      },
      body: JSON.stringify(input || {}),
      signal: controller.signal,
    })
      .then(async (response) => {
        const body = await response.json().catch(() => ({}));
        if (controller.signal.aborted) return;
        if (!response.ok) {
          throw new Error(body?.error || body?.message || 'Route authorization failed.');
        }
        if (body?.allowed !== true) {
          throw new Error(body?.reason || body?.error || 'You do not have access to this page.');
        }
        setRouteAuthState({ key: routeAuthKey, status: 'allowed', message: '' });
      })
      .catch((error) => {
        if (controller.signal.aborted) return;
        setRouteAuthState({
          key: routeAuthKey,
          status: 'denied',
          message: error instanceof Error ? error.message : 'You do not have access to this page.',
        });
      });

    return () => controller.abort();
    // Resolved inputs and principal scope own this request; unrelated URL or object changes do not.
  }, [routeAuthKey]);

  // Check auth requirement
  if (meta.requiresAuth && !isAuthenticated) {
    if (authLoading) return <DefaultLoadingFallback />;
    if (onAuthRequired) {
      onAuthRequired(route.path);
    }
    const loginPath = safeReturnPath(meta.authRedirect || navigation.auth?.contract?.routes?.login, '/login');
    const target = new URL(loginPath, window.location.origin);
    target.searchParams.set('returnTo', location.pathname + location.search + location.hash);
    return <Navigate to={target.pathname + target.search} replace />;
  }

  if (!hasRequiredRole) {
    return <RouteAccessDenied message="You do not have access to this page." />;
  }

  if (routeAuth && routeAuthState.key === routeAuthKey && routeAuthState.status === 'denied') {
    return <RouteAccessDenied message={routeAuthState.message} />;
  }

  if (routeAuth && (routeAuthState.key !== routeAuthKey || routeAuthState.status !== 'allowed')) {
    return <DefaultLoadingFallback />;
  }

  const content = <Component route={route} />;
  if (wrapInAppShell) {
    return <ShellChromeLayout route={route}>{content}</ShellChromeLayout>;
  }
  return content;
};

/**
 * RouteRenderer Component
 *
 * Mounts core chat routes and uses ChatPage when no root page is declared.
 * Module/adapter routes (AdminPortal etc.) come from backend navigation.
 * Extra routes from backend-composed navigation are appended after.
 * All routes require auth by default; opt out with meta.requiresAuth: false.
 * Supports landing_spot from app-shell config for default redirect.
 *
 * @param {Object} props
 * @param {React.ComponentType} props.LoadingFallback - Component to show while loading
 * @param {React.ComponentType} props.NotFound - Component to show for 404
 * @param {boolean} props.isAuthenticated - Current auth state
 * @param {Function} props.onAuthRequired - Callback when auth is required but user is not authenticated
 */
const RouteRenderer = ({
  LoadingFallback = DefaultLoadingFallback,
  NotFound = NotFoundPage,
  isAuthenticated = false,
  onAuthRequired = null
}) => {
  const { pages, loading, landing_spot } = useNavigation();
  const landingSpot = landing_spot || '/';
  const { coreRoutes, pageRoutes } = useMemo(() => getShellRoutes(pages), [pages]);

  // Keep the launcher and router on one declared-route selection policy.
  const coreRouteElements = useMemo(() => {
    return coreRoutes.map((route, index) => {
      const { path, component: componentName } = route;
      if (!hasComponent(componentName)) {
        console.warn(`⚠️ [RouteRenderer] Core component "${componentName}" not found in registry for route "${path}"`);
        return null;
      }
      const Component = getComponent(componentName);
      return (
        <Route
          key={`core-${index}-${path}`}
          path={path}
          element={
            <Suspense fallback={<LoadingFallback />}>
              <RouteWrapper
                route={route}
                component={Component}
                isAuthenticated={isAuthenticated}
                onAuthRequired={onAuthRequired}
              />
            </Suspense>
          }
        />
      );
    }).filter(Boolean);
  }, [coreRoutes, isAuthenticated, onAuthRequired, LoadingFallback]);

  // Build extra route elements from backend-composed navigation (beyond core shell)
  const extraRouteElements = useMemo(() => {
    return pageRoutes.map((route, index) => {
      const { path, component: componentName, transition, workflow } = route;

      // Transition routes — no registered component needed; TransitionScreen handles rendering.
      if (transition) {
        const routeWithAuthDefault = {
          ...route,
          meta: {
            ...route.meta,
            requiresAuth: route.meta?.requiresAuth !== false,
          },
        };
        return (
          <Route
            key={`transition-${index}-${path}`}
            path={path}
            element={
              <Suspense fallback={<LoadingFallback />}>
                <RouteWrapper
                  route={routeWithAuthDefault}
                  component={TransitionRoute}
                  isAuthenticated={isAuthenticated}
                  onAuthRequired={onAuthRequired}
                  wrapInAppShell={route.meta?.appShell !== false}
                />
              </Suspense>
            }
          />
        );
      }

      if (workflow) {
        const routeWithAuthDefault = {
          ...route,
          meta: {
            ...route.meta,
            requiresAuth: route.meta?.requiresAuth !== false,
          },
        };
        return (
          <Route
            key={`workflow-entry-${index}-${path}`}
            path={path}
            element={
              <Suspense fallback={<LoadingFallback />}>
                <RouteWrapper
                  route={routeWithAuthDefault}
                  component={WorkflowEntryRoute}
                  isAuthenticated={isAuthenticated}
                  onAuthRequired={onAuthRequired}
                  wrapInAppShell={route.meta?.appShell !== false}
                />
              </Suspense>
            }
          />
        );
      }

      if (!hasComponent(componentName)) {
        console.warn(`⚠️ [RouteRenderer] Component "${componentName}" not found in registry for route "${path}"`);
        return (
          <Route
            key={`extra-${index}-${path}`}
            path={path}
            element={<ComponentNotFound componentName={componentName} />}
          />
        );
      }

      const Component = getComponent(componentName);

      // Auth is required by default unless explicitly set to false
      const routeWithAuthDefault = {
        ...route,
        meta: {
          ...route.meta,
          requiresAuth: route.meta?.requiresAuth !== false,
        },
      };

      return (
        <Route
          key={`extra-${index}-${path}`}
          path={path}
          element={
            <Suspense fallback={<LoadingFallback />}>
                <RouteWrapper
                  route={routeWithAuthDefault}
                  component={Component}
                  isAuthenticated={isAuthenticated}
                  onAuthRequired={onAuthRequired}
                  wrapInAppShell={route.meta?.appShell !== false}
                />
              </Suspense>
            }
          />
      );
    });
  }, [pageRoutes, isAuthenticated, onAuthRequired, LoadingFallback]);

  // Show loading state while navigation config is loading
  if (loading) {
    return <LoadingFallback />;
  }

  return (
    <Routes>
      {/* When a non-root landing_spot is declared (platform mode), redirect / there */}
      {landingSpot !== '/' && (
        <Route path="/" element={<Navigate to={landingSpot} replace />} />
      )}
      {coreRouteElements}
      {extraRouteElements}
      {/* Catch-all: redirect to landing_spot or show 404 */}
      <Route path="*" element={<Navigate to={landingSpot} replace />} />
    </Routes>
  );
};

export default RouteRenderer;
