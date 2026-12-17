import { useCallback, useEffect, useMemo } from 'react';
import { BrowserRouter as Router } from 'react-router-dom';
import { ChatUIProvider, useChatUI } from '../context/ChatUIContext';
import GlobalChatWidgetWrapper from '../widget/GlobalChatWidgetWrapper';
import ShellUIToolRenderer from '../core/ui/ShellUIToolRenderer';
import NavigationProvider from '../providers/NavigationProvider';
import { installSubscriptionUpgrade } from '../ui/components/SubscriptionUpgrade.jsx';
import RouteRenderer from '../components/RouteRenderer';
import { initializeWorkflows } from '../@chat-workflows/index.js';
import { registerComponent } from '../registry/componentRegistry.js';
import ConfigValidationOverlay from '../config/ConfigValidationOverlay';
import { SkipLink } from '../ui/primitives/SkipLink.jsx';
import ShellConsoleBridge from '../components/debug/ShellConsoleBridge.jsx';

/**
 * Inner shell — must render inside ChatUIProvider to consume its context.
 */
function AppShell({ onAuthRequired }) {
  useEffect(() => { installSubscriptionUpgrade(); }, []);
  const { user } = useChatUI();
  return (
    <RouteRenderer
      isAuthenticated={!!user}
    />
  );
}

/**
 * MozaiksApp — complete application shell.
 *
 * Wraps NavigationProvider → ChatUIProvider → Router.
 * Workflows are auto-registered from the @chat-workflows alias (no manual registry needed).
 *
 * Props:
 *   appName         {string}   App display name
 *   defaultAppId    {string}   App identifier sent to the backend
 *   apiAdapter      {object}   API adapter — use mockApiAdapter for local dev, RestApiAdapter for production
 *   authAdapter     {object}   Host-provided auth adapter, initialized from verified shell auth configuration
 *   shellConfig     {object}   Verified backend shell configuration shared with auth bootstrap
 *   uiConfig        {object}   Full uiConfig override (replaces individual props when supplied)
 *   children        {node}     Override the default page renderer
 */
export default function MozaiksApp({
  appName = 'My App',
  defaultAppId = null,
  apiAdapter,
  authAdapter,
  shellConfig = null,
  uiConfig: uiConfigProp,
  children,
}) {
  const uiConfig = uiConfigProp || {
    appName,
    chat: { defaultAppId },
  };

  const renderUiTool = useCallback(
    (event, onResponse, options = {}) => (
      <ShellUIToolRenderer
        event={event}
        onResponse={onResponse}
        onArtifactAction={options.onArtifactAction}
        actionStatusMap={options.actionStatusMap}
      />
    ),
    []
  );

  // Config validation overlay (dev-mode in-browser error/warning banner)
  // Replaces console-only logging — founders see issues without opening DevTools

  const moduleInitializer = useCallback(() => {
    return initializeWorkflows(registerComponent);
  }, []);

  const consoleBridgeEndpointUrl = useMemo(() => {
    const baseUrl = typeof apiAdapter?.getHttpBaseUrl === 'function'
      ? apiAdapter.getHttpBaseUrl()
      : apiAdapter?.baseUrl || apiAdapter?.api?.baseUrl || null;
    if (typeof baseUrl !== 'string' || !baseUrl.trim()) {
      return null;
    }
    return baseUrl.trim();
  }, [apiAdapter]);

  const consoleBridgeMetadata = useMemo(() => ({
    app_name: appName,
    default_app_id: defaultAppId,
    surface: 'mozaiks_app_shell',
  }), [appName, defaultAppId]);

  return (
    <NavigationProvider config={shellConfig} coreApiUrl={consoleBridgeEndpointUrl}>
      <ChatUIProvider
        workflowInitializer={moduleInitializer}
        uiToolRenderer={renderUiTool}
        apiAdapter={apiAdapter}
        authAdapter={authAdapter}
        uiConfig={uiConfig}
      >
        <Router future={{ v7_startTransition: true, v7_relativeSplatPath: true }}>
          <SkipLink targetId="main-content" />
          <ConfigValidationOverlay />
          <ShellConsoleBridge
            endpointUrl={consoleBridgeEndpointUrl}
            metadata={consoleBridgeMetadata}
          />
          {children || <AppShell />}
          {/* After the shell, so the assistant panel follows the page controls
              and the mobile bottom bar that opens it in keyboard tab order. */}
          <GlobalChatWidgetWrapper />
        </Router>
      </ChatUIProvider>
    </NavigationProvider>
  );
}
