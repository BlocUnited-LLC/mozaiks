import { useEffect, useState, useRef, useCallback, useSyncExternalStore } from "react";
import Header from "../components/layout/Header";
import Footer from "../components/layout/Footer";
import ChatInterface from '../components/chat/ChatInterface';
import { ModelSelect, useWorkflowModelPicker } from '../components/chat/WorkflowModelPicker';
import { shouldReconnectAfterClose } from '../adapters/socketClose.js';
import ArtifactPanel from '../components/chat/ArtifactPanel';
import FluidChatLayout from '../components/chat/FluidChatLayout';
import { TransitionScreen } from '../ui/screens/TransitionScreen';
import { applyArtifactUpdate, applyOptimisticUpdate, buildArtifactAction, deriveArtifactId } from '../core/actions/actionUtils';
import { useNavigate, useLocation } from "react-router-dom";
import { useContext } from "react";
import { useChatUI } from "../context/ChatUIContext";
import { NavigationContext } from "../providers/NavigationProvider";
import workflowConfig from '../config/workflowConfig';
import { getWorkflow } from '../@chat-workflows/index.js';
import resolveWorkflow from '../utils/resolveWorkflow';
import { dynamicUIHandler } from '../core/dynamicUIHandler';
import platform from '../platform/index.js';
import { authFetch } from '../adapters/api';
import { submitToolCallResponse } from '../adapters/uiToolResponse';
import LoadingSpinner from '../utils/AgentChatLoadingSpinner';
import useTheme from "../styles/useTheme";
import {
  applyBrandImageFallback,
  getBrandLogoSrc,
  getChatBackgroundSrc,
} from "../styles/brandAssets";
import { readNavigationCache, writeNavigationCache } from '../navigation/navigationCache';
import ErrorBoundary, { ArtifactErrorFallback, ChatInterfaceErrorFallback } from '../components/ErrorBoundary';
import { useChatArtifactLayoutEffects } from '../hooks/useChatArtifactLayoutEffects';
import { useChatSessionHistory } from '../hooks/useChatSessionHistory';
import { useEmbeddedViewController } from '../hooks/useEmbeddedViewController';
import { useConversationModeController } from '../hooks/useConversationModeController';
import { mapGeneralMessage } from '../session/generalTranscript';
import { useChatStartupEffects } from '../hooks/useChatStartupEffects';
import { useWorkflowStart } from '../hooks/useWorkflowStart';
import { isFailedWorkflowSession, useFailedWorkflowRetry } from '../hooks/useFailedWorkflowRetry';
import useWorkflowSubmission, { withoutWorkflowSubmission } from './hooks/useWorkflowSubmission';
import { applyChatUsageDelta, emptyChatStatusUsage, resetChatStatusRun } from './chatStatusUsage';
import { applyChatProgressEvent, beginChatStatusProgressTurn, clearChatStatusProgress, emptyChatStatusProgress, getChatStatusProgress } from './chatStatusProgress';
import {
  clearStoredArtifactState,
  clearStoredChatCacheSeed,
  clearStoredWorkflowChatId,
  getStoredActiveChatId,
  newSavedAskCarrierId,
  getStoredActiveWorkflowName,
  getStoredArtifactPanelOpen,
  getStoredChatCacheSeed,
  getStoredWorkflowChatId,
  logChatPersistence,
  readStoredCurrentArtifact,
  readStoredLastArtifact,
  readStoredWorkflowTranscriptSnapshot,
  setStoredActiveChatId,
  setStoredActiveWorkflowName,
  setStoredArtifactPanelOpen,
  setStoredChatCacheSeed,
  setStoredWorkflowChatId,
  summarizeWorkflowMessages,
  writeStoredLastArtifact,
  writeStoredCurrentArtifact,
  writeStoredWorkflowTranscriptSnapshot,
} from '../session/chatSessionStorage';
import {
  buildWorkflowResolutionCandidates,
  resolveWorkflowForChat,
} from '../session/workflowChatResolution';
import {
  AskHistorySidebar,
  MobileAskHistoryDrawer,
  WorkflowHistorySidebar,
} from './ChatPageHistoryPanels';
import { ChatPageViewWidget } from './ChatPageViewWidget';
import {
  debugFlag,
  getAccessToken,
  getUserIdFromToken,
} from './chatPageHelpers';
import {
  buildSupportConversationTranscript,
  buildSupportRequestPayload,
  buildUserSupportPath,
  getSupportApiBaseUrl,
  resolveSupportRequestScope,
  shouldOfferHumanSupport,
} from '../utils/supportLinks';
import {
  buildComposerArtifactContext,
  restoreInlineReviews,
  patchToolCallMessage,
  projectSavedArtifact,
  refreshOpenPermissionsBreakdown,
  upsertInlineToolCallMessage,
} from '../components/chat/inlineSurfaces';
import { isArtifactViewDisplay, isCanvasDisplay } from '../state/uiSurfaceReducer';

// Extracted hooks for gradual migration
// Usage: const { messages, addMessage, ... } = useConversation({ chatId, conversationMode, ... });
// import { useConversation, useArtifacts, useChatWebSocket } from './hooks';

const ChatPage = () => {
  const navigate = useNavigate();
  const location = useLocation();
  // Navigation config (null-safe — dev shell may omit NavigationProvider)
  const navContext = useContext(NavigationContext);
  const configuredStartupMode = navContext?.chat_startup_mode || 'ask';  // "ask" or "workflow"
  const configuredEntryWorkflow = navContext?.entry_point || null;
  const navigationLoading = navContext?.loading ?? false;
  // Core state
  const [messages, setMessages] = useState([]);
  const [connectionRetryNonce, setConnectionRetryNonce] = useState(0);
  // Ref mirror to access latest messages inside callbacks without stale closure
  const messagesRef = useRef([]);
  useEffect(() => { messagesRef.current = messages; }, [messages]);
  const [ws, setWs] = useState(null);
  const wsRef = useRef(null);
  const [loading, setLoading] = useState(true);
  const [chatStatusUsage, setChatStatusUsage] = useState(emptyChatStatusUsage);
  const [chatStatusProgress, setChatStatusProgress] = useState(emptyChatStatusProgress);
  const setMessagesWithLogging = useCallback(updater => setMessages(prev => typeof updater==='function'?updater(prev):updater), []);
  const [connectionStatus, setConnectionStatus] = useState('disconnected');
  const [transportType, setTransportType] = useState(null);
  const [modeChangePending, setModeChangePending] = useState(false);
  const [currentChatId, _setCurrentChatId] = useState(null); // set via start/resume flow below
  // Synchronous mirror of currentChatId. Websocket events for two journey steps
  // can land in the same tick, and a state read would still name the chat we
  // just left. Same reason pendingTransitionIdRef exists below.
  const currentChatIdRef = useRef(null);
  // Identity of a saved general transcript, never a workflow resume ID.
  const savedAskRef = useRef(null);
  const [acknowledgedAsk, setAcknowledgedAsk] = useState(null);
  // A server-created review successor can keep the same app preview mounted.
  const reviewContinuationRef = useRef(null);
  // A handed-off review run cannot announce revision success, even if its
  // terminal event arrives after the trigger failed or requested approval.
  const revisionHandoffRef = useRef(null);
  const setCurrentChatId = useCallback((id) => {
    if (reviewContinuationRef.current?.chat_id !== id) reviewContinuationRef.current = null;
    if (revisionHandoffRef.current?.chatId !== id) revisionHandoffRef.current = null;
    if (savedAskRef.current?.carrier !== id) savedAskRef.current = null;
    currentChatIdRef.current = id;
    _setCurrentChatId(id);
  }, []);
  const LOCAL_STORAGE_KEY = 'mozaiks.current_chat_id';
  const [, setConnectionInitialized] = useState(false);
  const workflowConfigLoaded = useSyncExternalStore(workflowConfig.subscribe, workflowConfig.hasWorkflows, workflowConfig.hasWorkflows);
  const [cacheSeed, setCacheSeed] = useState(null); // per-chat cache seed for unified backend/frontend caching
  const [chatExists, setChatExists] = useState(null); // tri-state: null=unknown, true=exists, false=new
  const connectionInProgressRef = useRef(false);
  // Guard to prevent overlapping start logic (used by preflight existence effect)
  const pendingStartRef = useRef(false);
  const conversationBootstrapRef = useRef(false);
  const modeChangeInProgressRef = useRef(false);
  // Track whether we've already injected an EscalationCard in the current ask session
  const escalationCardInjectedRef = useRef(false);
  const pathSegments = location.pathname.split('/').filter(Boolean);
  let pathAppId = null;
  let pathWorkflowName = null;
  const isPrimaryChatRoute = pathSegments.length === 0 || pathSegments[0] === 'chat' || pathSegments[0] === 'app';
  const lastPrimaryRouteRef = useRef(isPrimaryChatRoute);

  if (pathSegments[0] === 'chat') {
    pathAppId = pathSegments[1] || null;
    pathWorkflowName = pathSegments[2] || null;
  } else if (pathSegments[0] === 'app') {
    pathAppId = pathSegments[1] || null;
    pathWorkflowName = pathSegments[2] || null;
  }

  const searchParams = new URLSearchParams(location.search || '');
  const queryAppId = searchParams.get('appId') || searchParams.get('app_id');
  const queryWorkflowName = searchParams.get('workflow');
  const queryChatId = searchParams.get('chat_id');
  const queryGeneralChatId = searchParams.get('general_chat_id') || searchParams.get('generalChatId');
  const queryMode = searchParams.get('mode'); // 'ask' or 'workflow'
  const queryForceAsk = ['1', 'true', 'yes', 'on'].includes(
    String(searchParams.get('force_ask') || '').toLowerCase()
  );
  const queryFreshStart = ['1', 'true', 'yes', 'on'].includes(
    String(searchParams.get('new') || searchParams.get('fresh') || searchParams.get('force_new') || '').toLowerCase()
  );
  const queryDeferStart = ['1', 'true', 'yes', 'on'].includes(
    String(searchParams.get('defer_start') || '').toLowerCase()
  );
  const queryEmbeddedView = searchParams.get('view');
  // Gate / action / refinement context — set by useWorkflowStart
  // e.g. /chat?workflow=<workflow_id>&context={...}&trigger_source=gate
  const queryContextRaw = searchParams.get('context');
  const queryContext = (() => {
    if (!queryContextRaw) return null;
    try { return JSON.parse(queryContextRaw); } catch { return null; }
  })();
  const queryTriggerSource = searchParams.get('trigger_source') || 'chat';
  const queryActionId = searchParams.get('action_id') || null;
  const queryChangeClass = searchParams.get('change_class') || null;
  const queryArtifactVersionId = searchParams.get('artifact_version_id') || null;
  // Page context forwarded by the persistent widget when navigating from a non-chat route
  const queryPageContext = searchParams.get('page_context') || null;

  useEffect(() => {
    if (!queryWorkflowName) {
      return;
    }
    if (queryMode === 'workflow' || queryMode === 'ask') {
      return;
    }
    const nextParams = new URLSearchParams(location.search || '');
    nextParams.set('mode', 'workflow');
    navigate(`${location.pathname}?${nextParams.toString()}`, { replace: true });
  }, [location.pathname, location.search, navigate, queryMode, queryWorkflowName]);

  const appId = pathAppId || queryAppId;
  const urlWorkflowName = pathWorkflowName || queryWorkflowName;
  const linkedAskChat = queryMode === 'ask' && Boolean(queryChatId && urlWorkflowName)
    && !queryFreshStart && !queryDeferStart && !queryForceAsk && !queryGeneralChatId;
  const {
    user,
    api,
    auth,
    config,
    logout,
    activeChatId,
    setActiveChatId,
    activeWorkflowName,
    setActiveWorkflowName,
    setChatMinimized,
    layoutMode,
    setLayoutMode,
    isArtifactOpen,
    setIsArtifactOpen,
    widgetOverlayOpen,
    setWidgetOverlayOpen,
    dispatchSurfaceEvent,
    dispatchSurfaceAction,
    currentArtifactContext,
    setCurrentArtifactContext,
    isInWidgetMode,
    setIsInWidgetMode,
    conversationMode,
    setConversationMode,
    activeGeneralChatId,
    setActiveGeneralChatId,
    generalChatSummary,
    setGeneralChatSummary,
    generalChatSessions,
    setGeneralChatSessions,
    workflowSessions,
    setWorkflowSessions,
    askMessages,
    setAskMessages,
    workflowMessages,
    setWorkflowMessages,
    pendingNavigationTrigger,
    setPendingNavigationTrigger,
    surfaceState,
  } = useChatUI();
  const surfaceStateRef = useRef(surfaceState);
  useEffect(() => {
    surfaceStateRef.current = surfaceState;
  }, [surfaceState]);
  const conversationModeRef = useRef(conversationMode);
  useEffect(() => {
    conversationModeRef.current = conversationMode;
  }, [conversationMode]);
  const activeGeneralChatIdRef = useRef(activeGeneralChatId);
  useEffect(() => {
    activeGeneralChatIdRef.current = activeGeneralChatId;
  }, [activeGeneralChatId]);
  const statusChatId = conversationMode === 'ask' ? activeGeneralChatId : currentChatId;
  const statusScopeKey = statusChatId ? `${conversationMode}:${statusChatId}` : null;
  useEffect(() => {
    setChatStatusUsage(current => current.scopeKey === statusScopeKey ? current : emptyChatStatusUsage());
  }, [statusScopeKey]);
  const isSidePanelOpen = isArtifactOpen;
  const setIsSidePanelOpen = setIsArtifactOpen;
  const [forceOverlay, setForceOverlay] = useState(false);
  const [widgetChatMinimized, setWidgetChatMinimized] = useState(false);
  const [isAskHistoryDrawerOpen, setIsAskHistoryDrawerOpen] = useState(false);
  const [pendingTransitionId, _setPendingTransitionId] = useState(null);
  const pendingTransitionIdRef = useRef(null);
  const setPendingTransitionId = useCallback((id) => {
    pendingTransitionIdRef.current = id;
    _setPendingTransitionId(id);
  }, []);
  const [pendingTransitionContext, setPendingTransitionContext] = useState({});
  
  // Mobile-specific state
  const [isMobileView, setIsMobileView] = useState(false);
  const [mobileDrawerState, setMobileDrawerState] = useState('peek'); // 'hidden' | 'peek' | 'expanded'
  const [hasUnseenChat, setHasUnseenChat] = useState(false);
  const [hasUnseenArtifact, setHasUnseenArtifact] = useState(false);
  const [actionStatusMap, setActionStatusMap] = useState({});
  const [pendingWorkflowReply, setPendingWorkflowReply] = useState(null);
  const [workflowCompleted, setWorkflowCompleted] = useState(false);
  const [, setCompletionData] = useState(null);
  const [pendingHarnessDecision, setPendingHarnessDecision] = useState(null);
  const [pendingHarnessDecisionError, setPendingHarnessDecisionError] = useState(null);
  const optimisticSnapshotsRef = useRef(new Map());
  
  // Current artifact messages rendered inside ArtifactPanel (not in chat messages)
  const [currentArtifactMessages, setCurrentArtifactMessages] = useState([]);
  const currentArtifactMessagesRef = useRef([]);
  useEffect(() => {
    currentArtifactMessagesRef.current = currentArtifactMessages;
  }, [currentArtifactMessages]);
  const [artifactPanelLoading, setArtifactPanelLoading] = useState(false);
  const artifactPanelLoadingTimerRef = useRef(null);
  const startArtifactPanelLoading = useCallback((durationMs = 320) => {
    try {
      if (artifactPanelLoadingTimerRef.current) {
        clearTimeout(artifactPanelLoadingTimerRef.current);
        artifactPanelLoadingTimerRef.current = null;
      }
      setArtifactPanelLoading(true);
      artifactPanelLoadingTimerRef.current = setTimeout(() => {
        artifactPanelLoadingTimerRef.current = null;
        logChatPersistence('artifact_loading_finished', {
          chatId: currentChatId || null,
          workflowName: currentWorkflowNameRef.current || activeWorkflowName || urlWorkflowName || null,
        });
        setArtifactPanelLoading(false);
      }, durationMs);
    } catch (err) {
      console.warn('⚠️ Failed to start artifact loading state', err);
    }
  }, [activeWorkflowName, currentChatId, urlWorkflowName]);
  const stopArtifactPanelLoading = useCallback(() => {
    try {
      if (artifactPanelLoadingTimerRef.current) {
        clearTimeout(artifactPanelLoadingTimerRef.current);
        artifactPanelLoadingTimerRef.current = null;
      }
    } finally {
      setArtifactPanelLoading(false);
    }
  }, []);
  useEffect(() => () => {
    if (artifactPanelLoadingTimerRef.current) {
      clearTimeout(artifactPanelLoadingTimerRef.current);
      artifactPanelLoadingTimerRef.current = null;
    }
  }, []);
  const navTriggerRef = useRef(null);
  const navCacheContextRef = useRef(null);
  const embeddedViewHandledRef = useRef(false);
  const viewArtifactSnapshotRef = useRef(null);
  // Track the most recent artifact-mode UI event id to manage auto-collapse
  const lastArtifactEventRef = useRef(null);
  // The same tool_call_id can receive a new response permission.
  const artifactRevisionRef = useRef(0);
  const artifactAutoClearRef = useRef(true);
  // Prevent duplicate restores per connection
  const artifactRestoredOnceRef = useRef(false);
  const artifactCacheValidRef = useRef(false);
  const lastErrorIdRef = useRef(null); // Track last error to prevent duplicates
  const workflowMessagesCacheRef = useRef([]);
  const workflowReplayPendingRef = useRef(false);
  const workflowConnectReplayPolicyRef = useRef(null);
  const workflowMessagesSharedRef = useRef([]);
  const generalMessagesCacheRef = useRef([]);
  const layoutModeForConversation = conversationMode === 'ask' ? 'full' : layoutMode;
  // Respect explicit layout state in workflow mode; force full in ask mode.
  const effectiveLayoutMode = conversationMode === 'ask' ? 'full' : layoutMode;
  const isViewMode = effectiveLayoutMode === 'view';
  const mainPaddingClass = 'pt-14 md:pt-16';
  const mainContentStyle = isMobileView
    ? { paddingTop: 'calc(env(safe-area-inset-top, 0px) + 3.5rem)' }
    : undefined;
  const chatPageShellStyle = isMobileView
    ? { height: '100vh', minHeight: '100dvh' }
    : undefined;

  const defaultWorkflow = resolveWorkflow(urlWorkflowName) || '';
  const [currentWorkflowName, setCurrentWorkflowName] = useState(defaultWorkflow);
  const [refinementCatalog, setRefinementCatalog] = useState(null);
  const [refinementModelsAttempt, setRefinementModelsAttempt] = useState(0);
  const [refinementChoices, setRefinementChoices] = useState(() => new Map());
  const refinementScope = JSON.stringify([appId, currentChatId]);
  const appCatalog = refinementCatalog?.appId === appId ? refinementCatalog : null;
  const refinementModels = appCatalog?.models;
  const chosenRefinementModel = refinementChoices.get(refinementScope);
  const refinementPickerHidden = appCatalog?.showModelPicker === false;
  const refinementModel = refinementPickerHidden ? appCatalog.defaultModel : chosenRefinementModel
    ? refinementModels?.find(model => model.id === chosenRefinementModel)?.id || ''
    : appCatalog?.defaultModel || '';
  const [boundChatModels, setBoundChatModels] = useState(() => new Map());
  const refinementModelRef = useRef('');
  refinementModelRef.current = refinementModel;
  const submittedRefinementModelRef = useRef(null);
  const showRefinementModelPicker = conversationMode === 'workflow' && currentWorkflowName === 'AppReview';
  useEffect(() => {
    if (!showRefinementModelPicker) return undefined;
    const controller = new AbortController();
    setRefinementCatalog(null);
    authFetch('/api/studio/refinement/models', { signal: controller.signal })
      .then(response => {
        if (!response.ok) throw new Error('Could not load refinement models.');
        return response.json();
      })
      .then(policy => {
        if (controller.signal.aborted) return;
        if (!Array.isArray(policy?.models)) throw new Error('Invalid refinement model catalog.');
        const models = policy.models;
        const defaultModel = models.find(model => model.id === policy?.default)?.id || '';
        setRefinementCatalog({appId, models, defaultModel, showModelPicker: policy?.show_model_picker !== false});
      })
      .catch(() => {
        if (!controller.signal.aborted) {
          setRefinementCatalog({appId, models: [], defaultModel: '', failed: true});
        }
      });
    return () => controller.abort();
  }, [appId, showRefinementModelPicker, refinementModelsAttempt]);

  const activeRunModel = conversationMode === 'workflow'
    ? boundChatModels.get(currentChatId)
    : null;
  // The host configures each Studio model's label. A model it no longer offers
  // falls back to the locked workflow model, which names the provider model.
  const [runModelLabels, setRunModelLabels] = useState(null);
  const loadingRunModelLabels = Boolean(activeRunModel) && runModelLabels === null;
  useEffect(() => {
    if (!loadingRunModelLabels) return undefined;
    const controller = new AbortController();
    authFetch('/api/studio/refinement/models', { signal: controller.signal })
      .then(response => response.ok ? response.json() : null)
      .then(policy => {
        if (controller.signal.aborted) return;
        const models = Array.isArray(policy?.models) ? policy.models : [];
        setRunModelLabels(new Map(models.filter(model => model?.id && model?.label).map(model => [model.id, model.label])));
      })
      .catch(() => {
        if (!controller.signal.aborted) setRunModelLabels(new Map());
      });
    return () => controller.abort();
  }, [loadingRunModelLabels]);
  const activeRunModelLabel = activeRunModel ? runModelLabels?.get(activeRunModel) || null : null;
  const needsRefinementChoice = Boolean(chosenRefinementModel || refinementModels?.length);
  const waitingForRefinementModel = showRefinementModelPicker
    && (!appCatalog || appCatalog.failed || (needsRefinementChoice && !refinementModel));
  const showRefinementChoices = !refinementPickerHidden && (refinementModels?.length > 1
    || (refinementModels?.length === 1 && (!appCatalog.defaultModel || !refinementModel)));
  const refinementModelPicker = showRefinementModelPicker && showRefinementChoices ? (
    <ModelSelect
      value={refinementModel}
      disabled={loading || Boolean(pendingHarnessDecision)}
      onChange={model => setRefinementChoices(previous => new Map(previous).set(refinementScope, model))}
    >
      {!refinementModel && <option value="" disabled>Choose a model</option>}
      {refinementModels.map(model => <option key={model.id} value={model.id}>{model.label}</option>)}
    </ModelSelect>
  ) : showRefinementModelPicker && refinementModels?.length === 0 ? (
    <span role="status" className="text-xs text-muted-foreground">
      {appCatalog.failed ? 'Could not load models.' : 'No models available.'}{' '}
      <button type="button" className="underline" onClick={() => setRefinementModelsAttempt(value => value + 1)}>Reload models</button>
    </span>
  ) : showRefinementModelPicker && refinementPickerHidden && !refinementModel ? (
    <span role="status" className="text-xs text-muted-foreground">
      Configure an available default AI model to continue.{' '}
      <button type="button" className="underline" onClick={() => setRefinementModelsAttempt(value => value + 1)}>Reload models</button>
    </span>
  ) : showRefinementModelPicker && (refinementPickerHidden || refinementModels?.length === 1) ? (
    // No editable choice is needed when the configured default applies.
    null
  ) : loadingRunModelLabels ? (
    <span role="status" className="text-xs text-muted-foreground">Loading model…</span>
  ) : activeRunModelLabel ? (
    <span
      className="rounded-full px-2.5 py-1 text-xs font-medium text-muted-foreground"
      aria-label={`Run model: ${activeRunModelLabel}`}
      title="Model selected for this run"
    >
      {activeRunModelLabel}
    </span>
  ) : null;
  const currentWorkflowNameRef = useRef(defaultWorkflow);

  useEffect(() => {
    currentWorkflowNameRef.current = currentWorkflowName || activeWorkflowName || urlWorkflowName || '';
  }, [activeWorkflowName, currentWorkflowName, urlWorkflowName]);

  const normalizeComparableText = (value) => String(value || '').replace(/\s+/g, ' ').trim();

  const shouldSuppressHiddenWorkflowMessage = useCallback((message) => {
    if (!message || typeof message !== 'object') {
      return false;
    }

    const workflowName = String(
      currentWorkflowNameRef.current || currentWorkflowName || activeWorkflowName || urlWorkflowName || ''
    ).trim();
    if (!workflowName || !workflowConfig?.getWorkflowConfig) {
      return false;
    }

    const wfCfg = workflowConfig.getWorkflowConfig(workflowName);
    const startupMode = String(wfCfg?.startup_mode || '').trim().toLowerCase();
    if (startupMode === 'userdriven') {
      return false;
    }

    const hiddenInitialMessage = normalizeComparableText(wfCfg?.initial_message);
    const content = normalizeComparableText(message.content);
    if (!hiddenInitialMessage || !content || content !== hiddenInitialMessage) {
      return false;
    }

    const metadata = message.metadata && typeof message.metadata === 'object'
      ? message.metadata
      : null;
    const normalizedSender = String(
      message.sender
      || message.agent
      || message.agentName
      || message.agent_name
      || ''
    ).trim().toLowerCase();
    const normalizedRole = String(message.role || '').trim().toLowerCase();
    const source = String(metadata?.source || '').trim().toLowerCase();

    return normalizedSender === 'user'
      || normalizedRole === 'user'
      || source === 'workflow_user'
      || Boolean(metadata?.input_request_id);
  }, [activeWorkflowName, currentWorkflowName, urlWorkflowName, workflowConfig]);

  const sanitizeVisibleWorkflowMessages = useCallback((messageList) => {
    if (!Array.isArray(messageList) || messageList.length === 0) {
      return [];
    }
    const visibleMessages = messageList.filter((message) => !shouldSuppressHiddenWorkflowMessage(message));
    const dedupedMessages = [];
    for (const message of visibleMessages) {
      const previous = dedupedMessages[dedupedMessages.length - 1];
      const previousSender = String(previous?.sender || '').trim().toLowerCase();
      const nextSender = String(message?.sender || '').trim().toLowerCase();
      const previousEventType = previous?.metadata?.event_type || null;
      const nextEventType = message?.metadata?.event_type || null;
      const previousSource = String(previous?.metadata?.source || '').trim().toLowerCase();
      const nextSource = String(message?.metadata?.source || '').trim().toLowerCase();
      const previousToolCallId = previous?.metadata?.type === 'tool_call_agent_message' ? previous.metadata.tool_call_id : null;
      const nextToolCallId = message?.metadata?.type === 'tool_call_agent_message' ? message.metadata.tool_call_id : null;
      if (
        previous
        && previousSender === 'agent'
        && nextSender === 'agent'
        && !previous.toolCall
        && !message.toolCall
        && previousEventType !== 'activity'
        && nextEventType !== 'activity'
        && !previous.isThinking
        && !message.isThinking
        && !previous.__streaming
        && !message.__streaming
        && String(previous?.agentName || previous?.agent_name || '').trim() === String(message?.agentName || message?.agent_name || '').trim()
        && String(previous?.content || '').trim() === String(message?.content || '').trim()
        && previousSource === nextSource
        && !(previousToolCallId && nextToolCallId && previousToolCallId !== nextToolCallId)
      ) {
        continue;
      }
      dedupedMessages.push(message);
    }
    return dedupedMessages;
  }, [shouldSuppressHiddenWorkflowMessage]);

  const isAskModeWorkflowLeak = useCallback((event) => {
    if (conversationMode !== 'ask' || !event || typeof event !== 'object') {
      return false;
    }

    const metadata = event.metadata && typeof event.metadata === 'object'
      ? event.metadata
      : event.data?.metadata && typeof event.data?.metadata === 'object'
        ? event.data.metadata
        : {};
    const source = String(metadata?.source || '').trim().toLowerCase();

    if (source === 'general_agent') {
      return false;
    }

    const normalizedAgentName = String(
      event.agentName
      || event.agent
      || event.agent_name
      || ''
    ).trim().toLowerCase();

    const sender = String(
      event.sender
      || event.agent
      || event.agent_name
      || event.agentName
      || ''
    ).trim().toLowerCase();
    const role = String(event.role || '').trim().toLowerCase();
    if (source === 'workflow_user') {
      return true;
    }

    if (Boolean(metadata?.input_request_id)) {
      return true;
    }

    if (source && source !== 'general_agent' && sender !== 'system' && role !== 'system') {
      return true;
    }

    if (!source && normalizedAgentName.endsWith('agent') && normalizedAgentName !== 'assistant') {
      return true;
    }

    return sender === 'user' || role === 'user';
  }, [conversationMode]);

  const sanitizeVisibleAskMessages = useCallback((messageList) => {
    if (!Array.isArray(messageList) || messageList.length === 0) {
      return [];
    }
    return messageList.filter((message) => !isAskModeWorkflowLeak(message));
  }, [isAskModeWorkflowLeak]);

  const resolveKnownWorkflowName = useCallback((preferredWorkflow = null) => {
    const explicitKnownWorkflow = workflowConfig.resolveKnownWorkflowName(preferredWorkflow);
    if (explicitKnownWorkflow) {
      return explicitKnownWorkflow;
    }
    return resolveWorkflow() || workflowConfig.getDefaultWorkflow() || null;
  }, []);

  const mergeWorkflowTranscriptMessages = useCallback((...messageLists) => {
    const merged = [];
    const indexByKey = new Map();

    const stableNumber = (value) => {
      const number = Number(value);
      return Number.isFinite(number) ? number : null;
    };

    const isClientGeneratedMessageId = (id) => {
      const value = String(id || '');
      return /^(text|activity|tool-call|tool-call-msg|tool-call-artifact|ui-restored|nav-cache)-/.test(value);
    };

    const contentSignature = (content) => {
      if (typeof content === 'string') {
        return content.trim().slice(0, 1000);
      }
      try {
        return JSON.stringify(content).slice(0, 1000);
      } catch {
        return String(content || '').slice(0, 1000);
      }
    };

    const messageKey = (message) => {
      const metadata = message?.metadata && typeof message.metadata === 'object' ? message.metadata : {};
      const toolCall = message?.toolCall && typeof message.toolCall === 'object' ? message.toolCall : {};
      if (metadata.type === 'tool_call_agent_message' && typeof metadata.tool_call_id === 'string' && metadata.tool_call_id) {
        return ['message_id', `${metadata.tool_call_id}-agent-message`].join(':');
      }
      const replayIndex = stableNumber(message?.replayIndex ?? metadata.replayIndex ?? metadata.index);
      const serverSequence = stableNumber(message?.serverSequence ?? metadata.serverSequence ?? metadata.sequence);
      if (replayIndex !== null) {
        return [
          'replay_index',
          metadata.workflow_name || toolCall.workflow_name || '',
          replayIndex,
        ].join(':');
      }
      if (serverSequence !== null) {
        return [
          'server_sequence',
          metadata.workflow_name || toolCall.workflow_name || '',
          serverSequence,
        ].join(':');
      }
      const toolCallId = metadata.toolCallId || metadata.tool_call_id || toolCall.tool_call_id || message?.tool_call_id || null;
      if (toolCallId) {
        return [
          'tool_call',
          metadata.workflow_name || toolCall.workflow_name || '',
          toolCallId,
          metadata.type || toolCall.display || '',
        ].join(':');
      }
      if (message?.id && !isClientGeneratedMessageId(message.id)) {
        return ['message_id', message.id].join(':');
      }
      return [
        'message',
        message?.sender || '',
        message?.agentName || message?.agent_name || '',
        metadata.source || '',
        contentSignature(message?.content),
      ].join(':');
    };

    for (const list of messageLists) {
      const messagesList = Array.isArray(list) ? list : [];
      for (const message of messagesList) {
        if (!message || typeof message !== 'object' || message.isThinking || message.awaitingWorkflowAdmission) {
          continue;
        }
        const key = messageKey(message);
        const existingIndex = indexByKey.get(key);
        if (existingIndex === undefined) {
          indexByKey.set(key, merged.length);
          merged.push(message);
        } else {
          if (merged[existingIndex].tool_call_completed && !message.tool_call_completed
            && message.toolCall?.tool_call_id
            && message.toolCall.tool_call_id === merged[existingIndex].toolCall?.tool_call_id) continue;
          merged[existingIndex] = {
            ...merged[existingIndex],
            ...message,
            id: merged[existingIndex]?.id || message.id,
            metadata: {
              ...(merged[existingIndex]?.metadata || {}),
              ...(message.metadata || {}),
            },
          };
        }
      }
    }

    return sanitizeVisibleWorkflowMessages(merged);
  }, [sanitizeVisibleWorkflowMessages]);

  const persistWorkflowTranscriptSnapshot = useCallback((messageList, options = {}) => {
    const targetChatId = options.chatId || currentChatId;
    if (!targetChatId) {
      return false;
    }

    const targetWorkflowName = options.workflowName || currentWorkflowName || currentWorkflowNameRef.current || null;
    const existingSnapshot = readStoredWorkflowTranscriptSnapshot(targetChatId);
    const existingMatches = Boolean(
      existingSnapshot
      && (
        !existingSnapshot.workflowName
        || !targetWorkflowName
        || existingSnapshot.workflowName === targetWorkflowName
      )
    );
    const messagesToPersist = mergeWorkflowTranscriptMessages(
      existingMatches ? existingSnapshot.messages : [],
      messageList,
    );
    if (messagesToPersist.length === 0) {
      return false;
    }

    return writeStoredWorkflowTranscriptSnapshot(targetChatId, {
      chatId: targetChatId,
      workflowName: targetWorkflowName,
      messages: messagesToPersist,
      ts: Date.now(),
    });
  }, [
    currentChatId,
    currentWorkflowName,
    currentWorkflowNameRef,
    mergeWorkflowTranscriptMessages,
  ]);

  const cacheWorkflowTranscriptMessage = useCallback((message, options = {}) => {
    if (!message || typeof message !== 'object') {
      return [];
    }

    const targetChatId = options.chatId || currentChatId;
    const targetWorkflowName = options.workflowName || currentWorkflowName || currentWorkflowNameRef.current || null;
    const applyMessage = (messageList) => {
      const messagesList = Array.isArray(messageList)
        ? messageList.filter((item) => !item?.isThinking)
        : [];
      const nextMessage = { ...message };
      const lastIndex = messagesList.length - 1;
      const last = lastIndex >= 0 ? messagesList[lastIndex] : null;

      if (
        last
        && !last.toolCall && !nextMessage.toolCall
        && last.sender === nextMessage.sender
        && last.agentName === nextMessage.agentName
        && String(last.content || '').trim() === String(nextMessage.content || '').trim()
        && (last.metadata?.source || null) === (nextMessage.metadata?.source || null)
      ) {
        messagesList[lastIndex] = {
          ...last,
          ...nextMessage,
          id: last.id || nextMessage.id,
        };
        return messagesList;
      }

      return [...messagesList, nextMessage];
    };

    const nextCache = mergeWorkflowTranscriptMessages(
      workflowMessagesSharedRef.current,
      workflowMessagesCacheRef.current,
      applyMessage(workflowMessagesCacheRef.current),
    );
    workflowMessagesCacheRef.current = nextCache;
    workflowMessagesSharedRef.current = nextCache;
    setWorkflowMessages((prev) => mergeWorkflowTranscriptMessages(prev, nextCache));
    persistWorkflowTranscriptSnapshot(nextCache, {
      chatId: targetChatId,
      workflowName: targetWorkflowName,
    });
    return nextCache;
  }, [
    currentChatId,
    currentWorkflowName,
    currentWorkflowNameRef,
    mergeWorkflowTranscriptMessages,
    persistWorkflowTranscriptSnapshot,
    setWorkflowMessages,
    workflowMessagesCacheRef,
    workflowMessagesSharedRef,
  ]);

  const restoreStoredArtifactForChat = useCallback((chatId, fallbackWorkflowName = null) => {
    if (!chatId) {
      return false;
    }

    try {
      const cachedCurrent = readStoredCurrentArtifact(chatId);
      const cachedLast = readStoredLastArtifact(chatId);
      const cached = (
        cachedCurrent?.tool_name || cachedCurrent?.toolCall?.tool_name
          ? cachedCurrent
          : cachedLast
      );
      const cachedToolCall = cached?.toolCall && typeof cached.toolCall === 'object'
        ? cached.toolCall
        : {};
      const cachedToolName = cached?.tool_name || cachedToolCall.tool_name;
      if (!cachedToolName) {
        return false;
      }
      // Workflow-match guard: reject ONLY when the stored artifact belongs to a
      // workflow that the caller explicitly ruled out.
      //
      // We do NOT reject when a user navigates from one workflow to the next
      // via "Continue Build" on the same chat session.
      // In that case the artifact from the previous workflow is valid to show until
      // the new workflow emits its own — so we only block cross-CHAT mismatches
      // (different chatId AND different workflow), not same-chat workflow transitions.
      const cachedWorkflow = cached?.workflow_name || cachedToolCall?.workflow_name;
      if (cachedWorkflow && fallbackWorkflowName && cachedWorkflow !== fallbackWorkflowName) {
        // Allow if this chatId was the last active chat (same session, different workflow step)
        const lastActiveChatId = (() => { try { return getStoredActiveChatId?.(); } catch { return null; } })();
        const isContinuationOfSameSession = chatId && (chatId === currentChatId || chatId === lastActiveChatId);
        if (!isContinuationOfSameSession) {
          return false;
        }
      }
      const cachedPayload = cached?.payload || cachedToolCall.payload || {};
      // A cached decision cannot prove a live waiter. Even passive surfaces
      // must retain an explicit server denial across a delayed restore.
      const passive = cachedPayload.interaction_type === 'ui_surface'
        && cached.response_available !== false && cachedToolCall.response_available !== false;
      const cachedDisplay = cached?.display || cachedToolCall.display || cachedPayload.display || cachedPayload.mode || 'artifact';

      // Never restore an inline component into the artifact panel.
      // This guards against stale localStorage data written before the
      // display-mode guard was added to cacheServerLastArtifact.
      // Also clear the stale entry so it never resurfaces.
      if (!isCanvasDisplay(cachedDisplay)) {
        try { clearStoredArtifactState(chatId); } catch (_) {}
        return false;
      }

      const shouldOpen = getStoredArtifactPanelOpen(chatId);
        const restoredMsg = {
          id: `ui-restored-${Date.now()}`,
          sender: 'agent',
          agentName: cachedPayload.agentName || cachedPayload.agent_name || cached.agentName || cached.agent_name || 'Agent',
          content: cachedPayload.structured_output || cachedPayload || {},
          isStreaming: false,
          toolCall: {
            tool_name: cachedToolName,
            payload: cachedPayload,
            tool_call_id: cached.tool_call_id || cachedToolCall.tool_call_id || null,
            workflow_name: cached.workflow_name || cachedToolCall.workflow_name || fallbackWorkflowName || currentWorkflowName,
            onResponse: null,
            display: cachedDisplay,
            component_type: cached.component_type || cachedToolCall.component_type || cachedPayload.component_type || cachedToolName,
            response_available: passive ? undefined : false,
            restored: true,
          },
        };

      setCurrentArtifactMessages([restoredMsg]);
      lastArtifactEventRef.current = cached.tool_call_id || restoredMsg.id;
      artifactAutoClearRef.current = false;
      artifactCacheValidRef.current = true;
      artifactRestoredOnceRef.current = true;

      if (shouldOpen !== false) {
        setIsSidePanelOpen(true);
        if (setLayoutMode) {
          setLayoutMode('split');
        }
        // Sync the surface reducer so panelOpen state is consistent with direct open
        if (dispatchSurfaceEvent) {
          dispatchSurfaceEvent({
            type: 'ui.render',
            tool_name: cachedToolName,
            tool_call_id: cached.tool_call_id || cachedToolCall.tool_call_id || null,
            component_type: cached.component_type || cachedToolCall.component_type || cachedToolName,
            // Resume alongside the conversation. Only a fresh view request takes over the screen.
            display: 'artifact',
          });
        }
      }

      return true;
    } catch (e) {
      console.warn('💾 [RESTORE] Failed to restore artifact from stored session:', e);
      return false;
    }
  }, [currentWorkflowName, dispatchSurfaceEvent, setIsSidePanelOpen, setLayoutMode]);

  useEffect(() => {
    if (typeof setCurrentArtifactContext !== 'function') {
      return;
    }
    if (!currentArtifactMessages || currentArtifactMessages.length === 0) {
      setCurrentArtifactContext(null);
      return;
    }
    const artifactMsg = currentArtifactMessages.find(m => m?.toolCall?.tool_name) || currentArtifactMessages[0];
    const toolCall = artifactMsg?.toolCall;
    if (!toolCall) {
      setCurrentArtifactContext(null);
      return;
    }
    setCurrentArtifactContext({
      id: toolCall.tool_call_id || artifactMsg.id || null,
      type: toolCall.tool_name,
      payload: toolCall.payload || null,
      artifact_id: deriveArtifactId(toolCall.payload, toolCall.tool_call_id || artifactMsg.id || null),
      chat_id: currentChatId,
      workflow_name: currentWorkflowName,
    });
  }, [currentArtifactMessages, currentChatId, currentWorkflowName, setCurrentArtifactContext]);

  useEffect(() => {
    if (!currentChatId || conversationMode !== 'workflow') {
      return;
    }
    if (!Array.isArray(currentArtifactMessages) || currentArtifactMessages.length === 0) {
      return;
    }
    setStoredArtifactPanelOpen(currentChatId, isSidePanelOpen);
  }, [currentArtifactMessages, currentChatId, conversationMode, isSidePanelOpen]);

  useEffect(() => {
    if (!currentChatId) return;
    if (!Array.isArray(currentArtifactMessages) || currentArtifactMessages.length === 0) return;
    const artifactMsg = currentArtifactMessages.find(m => m?.toolCall?.payload) || currentArtifactMessages[0];
    const toolCall = artifactMsg?.toolCall;
    if (!toolCall) return;

    const payload = toolCall.payload || {};
    const displayMode = toolCall.display || payload.display || payload.mode || 'artifact';
    if (!isCanvasDisplay(displayMode)) return;

    const artifactPayload = {
      ...payload,
      artifact_id: deriveArtifactId(payload, toolCall.tool_call_id || artifactMsg?.id || null),
    };

    try {
      const serializableArtifact = {
        ...artifactMsg,
        toolCall: {
          ...toolCall,
          payload: artifactPayload,
          onResponse: null,
        },
      };
      writeStoredCurrentArtifact(currentChatId, serializableArtifact);

      writeStoredLastArtifact(currentChatId, {
        tool_name: toolCall.tool_name || 'core.state',
        tool_call_id: toolCall.tool_call_id || null,
        response_available: toolCall.response_available,
        workflow_name: toolCall.workflow_name || currentWorkflowName,
        payload: artifactPayload,
        display: displayMode || 'artifact',
        ts: Date.now(),
      });
      artifactCacheValidRef.current = true;
    } catch (e) {
      console.warn('⚠️ Failed to persist artifact cache', e);
    }

    try {
      const navCache = navCacheContextRef.current;
      if (navCache?.cache_ttl && artifactPayload) {
        const artifactWorkflow = toolCall.workflow_name || currentWorkflowName;
        if (!navCache.workflow || navCache.workflow === artifactWorkflow) {
          const cacheWorkflow = navCache.workflow || artifactWorkflow;
          if (cacheWorkflow) {
            writeNavigationCache(
              cacheWorkflow,
              navCache?.input ?? null,
              {
                tool_name: toolCall.tool_name || 'core.state',
                tool_call_id: toolCall.tool_call_id || null,
                workflow_name: cacheWorkflow,
                payload: artifactPayload,
                display: displayMode || 'artifact',
              },
              navCache.cache_ttl,
            );
          }
        }
      }
    } catch (e) {
      console.warn('⚠️ Failed to update nav-trigger cache', e);
    }
  }, [currentArtifactMessages, currentChatId, currentWorkflowName]);
  const generalHydrationPendingRef = useRef(false);
  const askModeSyncedChatRef = useRef(null);
  const artifactWorkspaceSnapshotRef = useRef({ isOpen: false, messages: [], layoutMode: 'split' });
  const queryResumeHandledRef = useRef(null);
  const validatedChatIdRef = useRef(null);
  const navigationChatIdRef = useRef(queryChatId);
  const chatNavigationPending = Boolean(
    queryChatId && queryChatId !== currentChatId && queryChatId !== navigationChatIdRef.current
  );
  const validatingChatIdRef = useRef(false);

  useEffect(() => {
    const sanitizedWorkflowMessages = sanitizeVisibleWorkflowMessages(workflowMessages);
    const mergedWorkflowMessages = mergeWorkflowTranscriptMessages(
      workflowMessagesSharedRef.current,
      workflowMessagesCacheRef.current,
      sanitizedWorkflowMessages,
    );
    workflowMessagesSharedRef.current = mergedWorkflowMessages;
    const sanitizedSummary = summarizeWorkflowMessages(sanitizedWorkflowMessages);
    const mergedSummary = summarizeWorkflowMessages(mergedWorkflowMessages);
    if (
      Array.isArray(workflowMessages)
      && (
        sanitizedWorkflowMessages.length !== workflowMessages.length
        || mergedWorkflowMessages.length !== sanitizedWorkflowMessages.length
        || mergedSummary.uiMessageCount !== sanitizedSummary.uiMessageCount
      )
    ) {
      setWorkflowMessages(mergedWorkflowMessages);
    }
  }, [mergeWorkflowTranscriptMessages, sanitizeVisibleWorkflowMessages, setWorkflowMessages, workflowMessages]);

  // Keep the generic artifact workspace snapshot current while the panel is open
  // so mode-switch restoration does not fall back to the initial closed state.
  useEffect(() => {
    if (conversationMode !== 'workflow') return;
    if (isSidePanelOpen && currentArtifactMessages?.length > 0) {
      artifactWorkspaceSnapshotRef.current = {
        isOpen: true,
        layoutMode: layoutMode || 'split',
        messages: [...currentArtifactMessages],
      };
    }
  }, [conversationMode, currentArtifactMessages, isSidePanelOpen, layoutMode]);

  useEffect(() => {
    if (conversationMode === 'workflow') {
      // Resume clears the visible transcript briefly while the backend replays.
      // Keep the last shared workflow snapshot intact during that window.
      if (!(workflowReplayPendingRef.current && messages.length === 0)) {
        const sanitizedMessages = sanitizeVisibleWorkflowMessages(messages);
        const storedWorkflowTranscript = currentChatId ? readStoredWorkflowTranscriptSnapshot(currentChatId) : null;
        const storedWorkflowTranscriptMatches = Boolean(
          storedWorkflowTranscript
          && (
            !storedWorkflowTranscript.workflowName
            || !currentWorkflowName
            || storedWorkflowTranscript.workflowName === currentWorkflowName
          )
        );
        const storedWorkflowMessages = storedWorkflowTranscriptMatches
          ? sanitizeVisibleWorkflowMessages(storedWorkflowTranscript.messages)
          : [];
        const mergedMessages = mergeWorkflowTranscriptMessages(
          storedWorkflowMessages,
          workflowMessagesSharedRef.current,
          workflowMessagesCacheRef.current,
          sanitizedMessages,
        );
        logChatPersistence('workflow_messages_cache_sync', {
          currentChatId: currentChatId || null,
          currentWorkflowName: currentWorkflowName || null,
          conversationMode,
          workflowReplayPending: Boolean(workflowReplayPendingRef.current),
          rawMessages: summarizeWorkflowMessages(messages),
          sanitizedMessages: summarizeWorkflowMessages(sanitizedMessages),
          storedWorkflowTranscriptMatches,
          storedWorkflowMessages: summarizeWorkflowMessages(storedWorkflowMessages),
          mergedMessages: summarizeWorkflowMessages(mergedMessages),
          cacheBefore: summarizeWorkflowMessages(workflowMessagesCacheRef.current),
          sharedBefore: summarizeWorkflowMessages(workflowMessagesSharedRef.current),
        });
        workflowMessagesCacheRef.current = mergedMessages;
        workflowMessagesSharedRef.current = mergedMessages;
        setWorkflowMessages(mergedMessages);
        persistWorkflowTranscriptSnapshot(mergedMessages);
        const mergedSummary = summarizeWorkflowMessages(mergedMessages);
        const sanitizedSummary = summarizeWorkflowMessages(sanitizedMessages);
        // Only merge back when the stored/shared transcript adds UI surface
        // messages that the current list is missing. Never merge back plain agent text
        // that would create duplicate content (same text under a different key) for one
        // render frame before sanitizeVisibleWorkflowMessages dedupes it next tick.
        if (mergedSummary.uiMessageCount > sanitizedSummary.uiMessageCount) {
          setMessagesWithLogging(mergedMessages);
        }
      }
    } else {
      const sanitizedMessages = sanitizeVisibleAskMessages(messages);
      logChatPersistence('ask_messages_cache_sync', {
        currentChatId: currentChatId || null,
        currentWorkflowName: currentWorkflowName || null,
        conversationMode,
        rawMessages: summarizeWorkflowMessages(messages),
        sanitizedMessages: summarizeWorkflowMessages(sanitizedMessages),
        cacheBefore: summarizeWorkflowMessages(generalMessagesCacheRef.current),
      });
      generalMessagesCacheRef.current = sanitizedMessages;
    }
    if (conversationMode === 'ask') {
      setAskMessages(sanitizeVisibleAskMessages(messages));
    }
  }, [messages, conversationMode, currentChatId, currentWorkflowName, mergeWorkflowTranscriptMessages, persistWorkflowTranscriptSnapshot, sanitizeVisibleAskMessages, sanitizeVisibleWorkflowMessages, setAskMessages, setMessagesWithLogging, setWorkflowMessages]);

  useEffect(() => {
    if (conversationMode !== 'ask') {
      return;
    }
    if (!Array.isArray(messages) || messages.length === 0) {
      return;
    }

    const sanitizedMessages = sanitizeVisibleAskMessages(messages);
    if (sanitizedMessages.length === messages.length) {
      return;
    }

    generalMessagesCacheRef.current = sanitizedMessages;
    setAskMessages(sanitizedMessages);
    setMessagesWithLogging(sanitizedMessages);
  }, [conversationMode, messages, sanitizeVisibleAskMessages, setAskMessages, setMessagesWithLogging]);

  useEffect(() => {
    if (conversationMode !== 'workflow') {
      return;
    }
    if (!Array.isArray(messages) || messages.length === 0) {
      return;
    }

    const sanitizedMessages = sanitizeVisibleWorkflowMessages(messages);
    const messageSummary = summarizeWorkflowMessages(messages);
    if (messageSummary.uiMessageCount > 0) {
      logChatPersistence('workflow_transcript_sync', {
        currentChatId: currentChatId || null,
        currentWorkflowName: currentWorkflowName || null,
        conversationMode,
        messages: messageSummary,
        sanitizedMessages: summarizeWorkflowMessages(sanitizedMessages),
      });
    }
    if (sanitizedMessages.length === messages.length) {
      return;
    }

    workflowMessagesCacheRef.current = sanitizedMessages;
    workflowMessagesSharedRef.current = sanitizedMessages;
    setWorkflowMessages(sanitizedMessages);
    setMessagesWithLogging(sanitizedMessages);
  }, [conversationMode, messages, sanitizeVisibleWorkflowMessages, setMessagesWithLogging, setWorkflowMessages]);
  
  // Seed a page-context system message when navigating from the widget on a known page
  useEffect(() => {
    if (!queryPageContext || queryMode !== 'ask') return;
    const seenKey = `mozaiks.page_ctx_seeded:${queryPageContext.slice(0, 40)}`;
    try { if (sessionStorage.getItem(seenKey)) return; } catch {}
    setMessagesWithLogging((prev) => {
      if (prev.length > 0) return prev; // already has messages; don't prepend
      return [{
        id: `page-ctx-${Date.now()}`,
        sender: 'system',
        agentName: 'System',
        content: `📍 **Page context:** ${queryPageContext}`,
        isStreaming: false,
        metadata: { hideInTranscript: false, source: 'page_context' },
      }];
    });
    try { sessionStorage.setItem(seenKey, '1'); } catch {}
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [queryPageContext, queryMode]);

  // Note: Artifact panel restoration is handled directly in ensureWorkflowMode with setTimeout
  const implicitDevAppId =
    process.env.NODE_ENV !== 'production' &&
    process.env.REACT_APP_ALLOW_IMPLICIT_APP_ID === 'true'
      ? 'local-dev'
      : null;

  const currentAppId =
    appId ||
    config?.chat?.defaultAppId ||
    navContext?.appId ||
    config?.appId ||
    config?.app_id ||
    process.env.REACT_APP_DEFAULT_APP_ID ||
    process.env.REACT_APP_DEFAULT_app_id ||
    implicitDevAppId ||
    null;
  const { theme: chatTheme, loading: themeLoading } = useTheme(currentAppId);
  const brandLogoSrc = getBrandLogoSrc(chatTheme);
  const chatBackgroundSrc = getChatBackgroundSrc(chatTheme);
  const resolvedAppDisplayName = String(
    navContext?.appName ||
    config?.appName ||
    config?.app_name ||
    chatTheme?.branding?.name ||
    'MozaiksAI'
  ).trim() || 'MozaiksAI';
  const currentUserId = user?.id || user?.user_id || user?.sub || getUserIdFromToken() || 'anonymous';
  const reviewOwnerRef = useRef(null);
  reviewOwnerRef.current = { app_id: currentAppId, user_id: currentUserId };
  const openingSavedAsk = queryMode === 'ask' && (searchParams.has('general_chat_id') || searchParams.has('generalChatId'));
  if (openingSavedAsk && !conversationBootstrapRef.current && !savedAskRef.current) {
    const ids = [...searchParams.getAll('general_chat_id'), ...searchParams.getAll('generalChatId')];
    const valid = ids.length === 1 && searchParams.getAll('mode').length === 1
      && queryGeneralChatId && !queryChatId && !urlWorkflowName && queryTriggerSource === 'chat'
      && !queryFreshStart && !queryContextRaw && !queryActionId && !queryChangeClass && !queryArtifactVersionId
      && [...searchParams.getAll('appId'), ...searchParams.getAll('app_id')].every(id => id === currentAppId);
    savedAskRef.current = { appId: currentAppId, userId: currentUserId, id: valid ? queryGeneralChatId : null };
  }
  const composerScope = JSON.stringify([conversationMode, currentAppId, currentUserId,
    conversationMode === 'ask' && savedAskRef.current ? null : currentWorkflowName,
    conversationMode === 'ask' ? savedAskRef.current?.draftScope || savedAskRef.current?.id || activeGeneralChatId : currentChatId]);
  const removeRefusedMessage = useCallback((id, chatId) => {
    const omit = rows => withoutWorkflowSubmission(rows, id);
    setMessagesWithLogging(omit);
    workflowMessagesCacheRef.current = omit(workflowMessagesCacheRef.current);
    workflowMessagesSharedRef.current = omit(workflowMessagesSharedRef.current);
    setWorkflowMessages(omit);
    const snapshot = readStoredWorkflowTranscriptSnapshot(chatId);
    if (snapshot?.messages?.some(row => row.id === id)) {
      writeStoredWorkflowTranscriptSnapshot(chatId, { ...snapshot, messages: omit(snapshot.messages) });
    }
  }, [setMessagesWithLogging, setWorkflowMessages]);
  const confirmWorkflowMessage = useCallback(id => {
    setMessagesWithLogging(rows => rows.map(row => row.id === id && row.awaitingWorkflowAdmission
      ? { ...row, awaitingWorkflowAdmission: false } : row));
  }, [setMessagesWithLogging]);
  const { text: composerDraft, changeDraft, refused: recoveredWorkflowDraft, sending: sendingWorkflowInput,
    remember: rememberWorkflowSubmission, bindCreatedChat, finish: finishWorkflowSubmission, restore: restoreRefusedDraft, handleAdmission, settleFailure,
    isCurrent: isCurrentSubmission } =
    useWorkflowSubmission(composerScope, removeRefusedMessage);
  const workflowSocket = wsRef.current?.socket;
  const waitingForWorkflowSocket = conversationMode === 'workflow' && Boolean(currentChatId) && (!transportType || transportType === 'websocket')
    && (connectionStatus !== 'connected' || wsRef.current?.chatId !== currentChatId || (workflowSocket && workflowSocket.readyState !== WebSocket.OPEN));
  const workflowModel = useWorkflowModelPicker({
    api, appId: currentAppId, userId: currentUserId, chatId: currentChatId,
    workflow: conversationMode === 'workflow' && !showRefinementModelPicker && !refinementModelPicker
      ? currentWorkflowName : null,
    disabled: workflowCompleted || Boolean(pendingHarnessDecision),
  });
  const failedWorkflowRetry = useFailedWorkflowRetry({
    appId: currentAppId, userId: currentUserId, chatId: currentChatId,
    workflowName: currentWorkflowName, surface: navContext?.surface, mode: conversationMode,
    blocked: Boolean(pendingTransitionId || pendingHarnessDecision || pendingWorkflowReply),
  });
  const { observeSessionMeta } = failedWorkflowRetry;
  const rememberWorkflowChatSession = useCallback((chatId, workflowName = null) => {
    const resolvedWorkflowName =
      workflowConfig.resolveKnownWorkflowName(workflowName)
      || workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
      || resolveKnownWorkflowName(workflowName);
    if (!chatId || !currentAppId || !currentUserId || !resolvedWorkflowName) {
      return false;
    }
    setStoredActiveChatId(chatId);
    setStoredActiveWorkflowName(resolvedWorkflowName);
    return setStoredWorkflowChatId({
      appId: currentAppId,
      userId: currentUserId,
      workflowName: resolvedWorkflowName,
      chatId,
    });
  }, [activeWorkflowName, currentAppId, currentUserId, currentWorkflowName, resolveKnownWorkflowName, workflowConfig]);
  const {
    startWorkflow: startPendingHarnessWorkflow,
    starting: pendingHarnessDecisionBusy,
    error: pendingHarnessWorkflowStartError,
  } = useWorkflowStart();
  const buildPendingHarnessDecision = useCallback((decision, fallback = null) => {
    const source = decision && typeof decision === 'object' ? decision : null;
    const base = fallback && typeof fallback === 'object' ? fallback : {};
    const decisionId = String(
      source?.decision_id
      || base.decision_id
      || base.change_request_id
      || base.revision_id
      || ''
    ).trim();
    const decisionType = String(source?.decision_type || base.decision_type || '').trim();
    const message = String(source?.message || base.message || '').trim();
    const rationale = String(source?.rationale || base.rationale || '').trim();
    if (!decisionId || !decisionType || !message || !rationale) {
      return null;
    }

    const normalizeAction = (action) => {
      if (!action || typeof action !== 'object') {
        return null;
      }
      const actionId = String(action.action_id || '').trim();
      const label = String(action.label || '').trim();
      if (!actionId || !label) {
        return null;
      }
      return {
        action_id: actionId,
        label,
        action_type: String(action.action_type || 'run_workflow').trim() || 'run_workflow',
        workflow_id: String(action.workflow_id || '').trim() || null,
        metadata: action.metadata && typeof action.metadata === 'object' ? { ...action.metadata } : {},
      };
    };

    const actions = (
      Array.isArray(source?.actions)
        ? source.actions
        : Array.isArray(base.actions)
          ? base.actions
          : []
    )
      .map(normalizeAction)
      .filter(Boolean);

    const selectedPaths = (
      Array.isArray(source?.selected_paths)
        ? source.selected_paths
        : Array.isArray(base.selected_paths)
          ? base.selected_paths
          : []
    )
      .map((path) => String(path || '').trim())
      .filter(Boolean);

    return {
      decision_id: decisionId,
      decision_type: decisionType,
      message,
      rationale,
      confidence: Number(source?.confidence ?? base.confidence ?? 0) || 0,
      recommended_workflow_id: String(
        source?.recommended_workflow_id
        || base.recommended_workflow_id
        || ''
      ).trim() || null,
      selected_paths: selectedPaths,
      clarification_question: String(
        source?.clarification_question
        || base.clarification_question
        || ''
      ).trim() || null,
      change_request_id: String(
        source?.change_request_id
        || base.change_request_id
        || ''
      ).trim() || null,
      revision_id: String(source?.revision_id || base.revision_id || '').trim() || null,
      build_registry_id: String(
        source?.build_registry_id || source?.metadata?.build_registry_id || base.build_registry_id || ''
      ).trim() || null,
      requires_confirmation: Boolean(
        source?.requires_confirmation ?? base.requires_confirmation ?? false
      ),
      trigger_source: String(source?.trigger_source || base.trigger_source || 'refinement').trim() || 'refinement',
      requested_workflow_id: String(
        (source && Object.hasOwn(source, 'requested_workflow_id')
          ? source.requested_workflow_id : base.requested_workflow_id) || ''
      ).trim() || null,
      journey_id: String(source?.journey_id || base.journey_id || '').trim() || null,
      context_variables: source?.context_variables && typeof source.context_variables === 'object'
        ? { ...source.context_variables }
        : base.context_variables && typeof base.context_variables === 'object'
          ? { ...base.context_variables }
          : {},
      trigger_payload: source?.trigger_payload && typeof source.trigger_payload === 'object'
        ? { ...source.trigger_payload }
        : base.trigger_payload && typeof base.trigger_payload === 'object'
          ? { ...base.trigger_payload }
          : {},
      actions,
      metadata: {
        ...(base.metadata && typeof base.metadata === 'object' ? base.metadata : {}),
        ...(source?.metadata && typeof source.metadata === 'object' ? source.metadata : {}),
      },
    };
  }, []);
  const applySessionStatePendingHarnessDecision = useCallback((sessionState) => {
    const nextDecision = buildPendingHarnessDecision(sessionState?.pending_harness_decision);
    setPendingHarnessDecision(nextDecision);
    if (!nextDecision) {
      setPendingHarnessDecisionError(null);
    }
  }, [buildPendingHarnessDecision]);
  const applySessionStatePendingTransition = useCallback((sessionState) => {
    const transitionId = String(sessionState?.pending_transition_id || '').trim();
    if (!transitionId) {
      if (pendingTransitionIdRef.current && pendingTransitionIdRef.current !== 'workflow_complete') {
        setPendingTransitionId(null);
        setPendingTransitionContext({});
      }
      return false;
    }

    setPendingTransitionId(transitionId);
    setPendingTransitionContext({});
    return true;
  }, []);
  const applySessionRouterState = useCallback((sessionState) => {
    if (!sessionState || typeof sessionState !== 'object') {
      return false;
    }

    applySessionStatePendingHarnessDecision(sessionState);
    const restoredTransition = applySessionStatePendingTransition(sessionState);
    const stateChatId = String(sessionState.current_chat_id || '').trim();
    const rawWorkflowName = String(
      sessionState.current_workflow_id
      || sessionState.last_requested_workflow_id
      || currentWorkflowName
      || activeWorkflowName
      || ''
    ).trim();
    const stateWorkflowName = rawWorkflowName
      ? (resolveKnownWorkflowName(rawWorkflowName) || rawWorkflowName)
      : null;

    if (stateChatId) {
      setCurrentChatId(stateChatId);
      setActiveChatId(stateChatId);
    }
    if (stateWorkflowName) {
      currentWorkflowNameRef.current = stateWorkflowName;
      setCurrentWorkflowName(stateWorkflowName);
      setActiveWorkflowName(stateWorkflowName);
    }
    if (stateChatId && stateWorkflowName) {
      rememberWorkflowChatSession(stateChatId, stateWorkflowName);
    }

    return restoredTransition || Boolean(stateChatId && stateWorkflowName);
  }, [
    activeWorkflowName,
    applySessionStatePendingHarnessDecision,
    applySessionStatePendingTransition,
    currentWorkflowName,
    currentWorkflowNameRef,
    rememberWorkflowChatSession,
    resolveKnownWorkflowName,
    setActiveChatId,
    setActiveWorkflowName,
    setCurrentChatId,
    setCurrentWorkflowName,
  ]);
  const findRevisionArtifact = useCallback((buildRegistryId, artifactKind, artifactVersionId) => (
    currentArtifactMessagesRef.current.find(message => {
      const payload = message?.toolCall?.payload;
      return payload?.build_registry_id === buildRegistryId
        && (payload.artifact_kind || payload.build_family) === artifactKind
        && payload.artifact_version_id === artifactVersionId;
    })?.toolCall
  ), []);
  const adoptInlineRefinement = useCallback(async (triggerData, operation) => {
    const { artifactVersionId, artifactKind, artifactKey, buildRegistryId,
      sourceChatId, resolvedAppId, sourceArtifact } = operation;
    const sourceToolCallId = sourceArtifact?.tool_call_id;
    const isCurrentRevision = () => currentChatIdRef.current === sourceChatId;
    if (!isCurrentRevision()) return;
    const result = triggerData.execution_mode === 'coding_worker'
      ? triggerData.coding_worker : triggerData.surface_result;
    if (!result || !artifactVersionId || !buildRegistryId) {
      throw new Error('The revision response was incomplete. Reopen the app review to inspect its current state.');
    }
    const bundleResponse = await authFetch(
      `/api/studio/build/artifacts/${encodeURIComponent(artifactVersionId)}/bundle?build_registry_id=${encodeURIComponent(buildRegistryId)}`,
      {}, { auth },
    );
    if (!bundleResponse.ok) {
      throw new Error('The revision result could not be opened. Reopen the app review to inspect it.');
    }
    const bundle = await bundleResponse.json();
    if (!isCurrentRevision()) return;
    if (bundle?.artifact_version_id !== artifactVersionId
        || bundle?.build_family !== artifactKind
        || bundle?.workbench?.artifact_version_id !== artifactVersionId
        || bundle?.workbench?.build_registry_id !== buildRegistryId
        || bundle?.workbench?.target_app_id !== bundle?.app_id
        || (sourceArtifact?.payload?.target_app_id
          && bundle.app_id !== sourceArtifact.payload.target_app_id)) {
      throw new Error('The revision result does not match the selected app and version.');
    }
    const workbenchUI = bundle.workbench_ui;
    if (typeof workbenchUI?.component !== 'string' || !workbenchUI.component.trim()
        || typeof workbenchUI?.workflow_name !== 'string' || !workbenchUI.workflow_name.trim()) {
      throw new Error('The revision result has no registered review surface. Reopen the app review.');
    }
    const continuation = triggerData.review_continuation;
    if (continuation && (
      typeof continuation.chat_id !== 'string' || !continuation.chat_id.trim()
      || continuation.chat_id === sourceChatId || continuation.workflow_id !== 'AppReview'
      || continuation.source_chat_id !== sourceChatId || continuation.app_id !== resolvedAppId
      || continuation.target_app_id !== bundle.app_id
      || continuation.build_registry_id !== buildRegistryId
      || continuation.artifact_kind !== artifactKind
      || continuation.artifact_version_id !== (result.metadata?.build_record_id || artifactVersionId)
    )) {
      throw new Error('The next review does not match this app and revision. Reopen the app review.');
    }
    const patch = {
      ...bundle.workbench,
      artifact_version_id: artifactVersionId, artifact_kind: artifactKind, artifact_key: artifactKey,
      build_registry_id: buildRegistryId, refinement_result: triggerData, refinement_pending: false,
      refinement_error: triggerData.review_continuation_error || null,
    };
    const stillShowingSource = sourceToolCallId && currentArtifactMessagesRef.current.some(
      message => message?.toolCall?.tool_call_id === sourceToolCallId,
    );
    await dynamicUIHandler.processUIEvent(stillShowingSource ? {
      type: 'ui.update', tool_call_id: sourceToolCallId, patch,
    } : {
      type: 'ui.render', component: workbenchUI.component, workflow_name: workbenchUI.workflow_name,
      tool_call_id: `refinement-${triggerData.refinement_session_id || artifactVersionId}`,
      display: 'artifact', awaiting_response: false, interaction_type: 'ui_surface',
      payload: patch,
    });
    if (!isCurrentRevision()) return;
    setPendingHarnessDecision(null);
    setPendingHarnessDecisionError(null);
    setLoading(false);
    setPendingWorkflowReply(null);
    if (triggerData.review_continuation_error) {
      throw new Error(triggerData.review_continuation_error);
    }
    if (continuation) {
      // Adopt state and route together so the previous URL cannot resume the
      // superseded source, and the successor cannot clear the conversation.
      const params = new URLSearchParams(location.search || '');
      params.set('workflow', continuation.workflow_id);
      params.set('chat_id', continuation.chat_id);
      params.set('mode', 'workflow');
      queryResumeHandledRef.current = `${continuation.chat_id}:${continuation.workflow_id}`;
      reviewContinuationRef.current = continuation;
      setConnectionStatus('disconnected');
      navigate(`${location.pathname}?${params.toString()}`, { replace: true });
      setCurrentChatId(continuation.chat_id);
      setActiveChatId(continuation.chat_id);
      setCurrentWorkflowName(continuation.workflow_id);
      setActiveWorkflowName(continuation.workflow_id);
      rememberWorkflowChatSession(continuation.chat_id, continuation.workflow_id);
      setConversationMode('workflow');
      setWorkflowCompleted(false);
      setCompletionData(null);
      setPendingTransitionId(null);
      setPendingTransitionContext({});
    }
  }, [auth, location.pathname, location.search, navigate, rememberWorkflowChatSession, setActiveChatId, setActiveWorkflowName,
    setConversationMode, setCurrentChatId, setCurrentWorkflowName]);
  const handlePendingHarnessDecisionAction = useCallback(async (action) => {
    if (!pendingHarnessDecision || !action) {
      return;
    }

    const sourceChatId = pendingHarnessDecision.metadata?.source_chat_id || null;
    const submissionChatId = currentChatIdRef.current;
    if ((sourceChatId && sourceChatId !== submissionChatId)
      || !pendingHarnessDecision.actions.some(candidate => candidate.action_id === action.action_id)) {
      setPendingHarnessDecisionError('This decision no longer belongs to the active review. Reopen the app review.');
      return;
    }
    const request = pendingHarnessDecision.trigger_payload?.refinement_request;
    const sourceArtifact = findRevisionArtifact(pendingHarnessDecision.build_registry_id,
      request?.artifact_kind, request?.artifact_version_id);
    const sourceToolCallId = sourceArtifact?.tool_call_id;
    if (sourceToolCallId) dynamicUIHandler.processUIEvent({type:'ui.update', tool_call_id:sourceToolCallId,
      patch:{refinement_pending:true, refinement_error:null}});
    setPendingHarnessDecisionError(null);
    // Approval repeats the bound request; the server owns the chosen re-entry.
    const workflowId = pendingHarnessDecision.requested_workflow_id || null;
    const contextVariables = {
      ...(pendingHarnessDecision.context_variables || {}),
    };
    const triggerPayload = {
      ...(pendingHarnessDecision.trigger_payload || {}),
      harness_action: {
        action_id: action.action_id,
      },
    };
    if (pendingHarnessDecision.change_request_id) {
      triggerPayload.change_request_id = pendingHarnessDecision.change_request_id;
    }
    if (pendingHarnessDecision.revision_id) {
      triggerPayload.revision_id = pendingHarnessDecision.revision_id;
    }

    revisionHandoffRef.current = { chatId: submissionChatId };
    if (pendingTransitionIdRef.current === 'workflow_complete') {
      setPendingTransitionId(null);
      setPendingTransitionContext({});
    }
    try {
      const result = await startPendingHarnessWorkflow(workflowId, contextVariables, {
        trigger_source: pendingHarnessDecision.trigger_source || 'refinement',
        journey_id: pendingHarnessDecision.journey_id || null,
        build_registry_id: pendingHarnessDecision.build_registry_id || null,
        app_id: currentAppId || null,
        user_id: currentUserId || null,
        source_chat_id: sourceChatId,
        trigger_payload: triggerPayload,
      });
      if (currentChatIdRef.current !== submissionChatId) return;

      if (!result) {
        throw new Error(pendingHarnessWorkflowStartError || 'Failed to continue this harness decision.');
      }

      if (result.execution_mode === 'harness_decision') {
        const nextDecision = buildPendingHarnessDecision(
          result.harness_decision,
          {
            ...pendingHarnessDecision,
            trigger_source: pendingHarnessDecision.trigger_source || 'refinement',
            requested_workflow_id: workflowId,
            recommended_workflow_id: result.workflow_id || workflowId || pendingHarnessDecision.recommended_workflow_id,
            journey_id: pendingHarnessDecision.journey_id || null,
            context_variables: contextVariables,
            trigger_payload: triggerPayload,
            change_request_id: result.change_request_id || pendingHarnessDecision.change_request_id,
            revision_id: result.revision_id || pendingHarnessDecision.revision_id,
          },
        );
        setPendingHarnessDecision(nextDecision);
        setPendingHarnessDecisionError(null);
        return;
      }

      if (['coding_worker', 'surface_regeneration'].includes(result.execution_mode)) {
        await adoptInlineRefinement(result, {
          artifactVersionId: request?.artifact_version_id,
          artifactKind: request?.artifact_kind, artifactKey: request?.artifact_key || request?.artifact_kind,
          buildRegistryId: pendingHarnessDecision.build_registry_id,
          sourceChatId: submissionChatId, resolvedAppId: currentAppId, sourceArtifact,
        });
      }

      setPendingHarnessDecision(null);
      setPendingHarnessDecisionError(null);
    } catch (error) {
      if (currentChatIdRef.current !== submissionChatId) return;
      setPendingHarnessDecisionError(error.message || 'The revision could not be opened.');
      if (sourceToolCallId) dynamicUIHandler.processUIEvent({type:'ui.update', tool_call_id:sourceToolCallId,
        patch:{refinement_error:error.message || 'The revision could not be opened.'}});
    } finally {
      if (currentChatIdRef.current === submissionChatId && sourceToolCallId) {
        dynamicUIHandler.processUIEvent({type:'ui.update', tool_call_id:sourceToolCallId,
          patch:{refinement_pending:false}});
      }
    }
  }, [
    adoptInlineRefinement,
    findRevisionArtifact,
    buildPendingHarnessDecision,
    currentAppId,
    currentUserId,
    pendingHarnessDecision,
    pendingHarnessWorkflowStartError,
    startPendingHarnessWorkflow,
  ]);
  useEffect(() => {
    if (pendingHarnessWorkflowStartError) {
      setPendingHarnessDecisionError(pendingHarnessWorkflowStartError);
    }
  }, [pendingHarnessWorkflowStartError]);
  // A routed refinement can change the chat while this page remains mounted.
  useEffect(() => {
    if (openingSavedAsk || queryChatId === navigationChatIdRef.current) return;
    navigationChatIdRef.current = queryChatId;
    if (!queryChatId || queryFreshStart || queryChatId === currentChatId) return;
    wsRef.current?.close?.();
    wsRef.current = null;
    setWs(null);
    connectionInProgressRef.current = false;
    validatedChatIdRef.current = null;
    setConnectionInitialized(false);
    setConnectionStatus('disconnected');
    setChatExists(null);
    setCurrentChatId(queryChatId);
    setActiveChatId(queryChatId);
    if (urlWorkflowName) {
      setCurrentWorkflowName(urlWorkflowName);
      setActiveWorkflowName(urlWorkflowName);
    }
    setWorkflowCompleted(false);
    setCompletionData(null);
    setPendingWorkflowReply(null);
    setMessagesWithLogging([]);
  }, [queryChatId, queryFreshStart, currentChatId, urlWorkflowName, setActiveChatId, setActiveWorkflowName, setMessagesWithLogging]);

  const consumeNavigationQueryParams = useCallback((keys = []) => {
    if (!Array.isArray(keys) || keys.length === 0) {
      return;
    }

    const params = new URLSearchParams(location.search || '');
    let changed = false;
    for (const key of keys) {
      if (params.has(key)) {
        params.delete(key);
        changed = true;
      }
    }

    if (!changed) {
      return;
    }

    const nextSearch = params.toString();
    navigate(`${location.pathname}${nextSearch ? `?${nextSearch}` : ''}`, { replace: true });
  }, [location.pathname, location.search, navigate]);
  const resolveNavMode = (mode) => {
    const normalized = typeof mode === 'string' ? mode.toLowerCase() : 'workflow';
    if (normalized === 'view' || normalized === 'ask' || normalized === 'workflow') {
      return normalized;
    }
    return 'workflow';
  };
  const resolveNavLayoutMode = (mode) => {
    if (mode === 'view') return 'view';
    if (mode === 'ask') return 'full';
    return 'split';
  };
  // CRITICAL: Clear widget mode immediately when ChatPage mounts on a primary chat route.
  // This must happen regardless of connection status so the UI doesn't show stale widget state.
  useEffect(() => {
    if (isPrimaryChatRoute && isInWidgetMode) {
      setIsInWidgetMode(false);
    }
  }, [isPrimaryChatRoute, isInWidgetMode, setIsInWidgetMode]);

  useEffect(() => {
    if (urlWorkflowName && urlWorkflowName !== currentWorkflowName && !currentChatId) {
      setCurrentWorkflowName(urlWorkflowName);
    }
  }, [urlWorkflowName, currentWorkflowName, currentChatId]);

  useEffect(() => {
    if (!workflowConfigLoaded) {
      return;
    }

    const urlResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
    // Storage hydrates the provider once. Re-reading it here races the provider's
    // persistence effect and can undo a live workflow handoff on every render.
    const activeResolvedWorkflow =
      workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
    const nextWorkflowName = (
      currentChatId
        ? activeResolvedWorkflow || urlResolvedWorkflow
        : urlResolvedWorkflow || activeResolvedWorkflow
    )
      || resolveWorkflow()
      || workflowConfig.getDefaultWorkflow()
      || null;

    if (!nextWorkflowName) {
      return;
    }

    if (nextWorkflowName !== currentWorkflowName) {
      setCurrentWorkflowName(nextWorkflowName);
    }
    if (nextWorkflowName !== activeWorkflowName) {
      setActiveWorkflowName(nextWorkflowName);
    }
  }, [workflowConfigLoaded, urlWorkflowName, currentWorkflowName, activeWorkflowName, currentChatId, setActiveWorkflowName]);

  useEffect(() => {
    if (!pendingNavigationTrigger) return;
    const trigger = pendingNavigationTrigger;
    const triggerId = trigger?.id || `${trigger?.workflow || 'nav'}-${trigger?.requested_at || Date.now()}`;
    if (navTriggerRef.current === triggerId) return;
    navTriggerRef.current = triggerId;

    const resolvedMode = resolveNavMode(trigger?.mode);
    const nextLayoutMode = resolveNavLayoutMode(resolvedMode);
    if (layoutMode !== nextLayoutMode) {
      setLayoutMode(nextLayoutMode);
    }
    if (resolvedMode === 'ask' && conversationMode !== 'ask') {
      setConversationMode('ask');
    }
    if (resolvedMode !== 'ask' && conversationMode !== 'workflow') {
      setConversationMode('workflow');
    }

    const nextWorkflow = trigger?.workflow || resolveWorkflow() || currentWorkflowName;
    if (nextWorkflow && nextWorkflow !== currentWorkflowName) {
      setCurrentWorkflowName(nextWorkflow);
    }
    if (nextWorkflow) {
      setActiveWorkflowName(nextWorkflow);
    }

    try {
      localStorage.removeItem(LOCAL_STORAGE_KEY);
    } catch {}
    pendingStartRef.current = false;
    connectionInProgressRef.current = false;
    setConnectionInitialized(false);
    setConnectionStatus('disconnected');
    setLoading(true);
    if (wsRef.current && typeof wsRef.current.close === 'function') {
      wsRef.current.close();
    }
    wsRef.current = null;
    setWs(null);
    setCurrentChatId(null);
    setActiveChatId(null);

    setMessagesWithLogging([]);
    setCurrentArtifactMessages([]);
    setWorkflowCompleted(false);
    setCompletionData(null);
    lastArtifactEventRef.current = null;
    artifactRestoredOnceRef.current = false;
    artifactCacheValidRef.current = false;
    // Reset artifact reducer state so mode-toggle logic knows no artifact exists yet.
    if (dispatchSurfaceAction) {
      dispatchSurfaceAction({ type: 'ARTIFACT_CLEARED' });
    }

    navCacheContextRef.current = null;
    if (trigger?.cache_ttl && nextWorkflow) {
      navCacheContextRef.current = {
        workflow: nextWorkflow,
        input: trigger?.input ?? null,
        cache_ttl: trigger.cache_ttl,
      };
      const cached = readNavigationCache(nextWorkflow, trigger?.input ?? null);
      if (cached?.artifact) {
        const cachedEvent = cached.artifact;
        const cachedPayload = {
          ...(cachedEvent?.payload || {}),
          artifact_id: deriveArtifactId(cachedEvent?.payload || {}, cachedEvent?.tool_call_id || null),
        };
        const artifactMsg = {
          id: `nav-cache-${Date.now()}`,
          sender: 'agent',
          agentName: cachedEvent?.agentName || cachedEvent?.agent_name || 'Agent',
          content: cachedPayload.structured_output || cachedPayload.content || cachedPayload || {},
          isStreaming: false,
          toolCall: {
            tool_name: cachedEvent?.tool_name || cachedEvent?.tool || 'core.cached',
            payload: cachedPayload,
            tool_call_id: cachedEvent?.tool_call_id || null,
            workflow_name: cachedEvent?.workflow_name || nextWorkflow,
            onResponse: null,
            display: cachedEvent?.display || 'artifact',
          }
        };
        setCurrentArtifactMessages([artifactMsg]);
        setIsSidePanelOpen(true);
        artifactCacheValidRef.current = true;
      }
    }

    if (typeof setPendingNavigationTrigger === 'function') {
      setPendingNavigationTrigger(null);
    }
  }, [
    pendingNavigationTrigger,
    currentWorkflowName,
    layoutMode,
    conversationMode,
    setLayoutMode,
    setConversationMode,
    setCurrentWorkflowName,
    setActiveWorkflowName,
    setConnectionInitialized,
    setConnectionStatus,
    setLoading,
    setWs,
    setCurrentChatId,
    setActiveChatId,
    setMessagesWithLogging,
    setCurrentArtifactMessages,
    setWorkflowCompleted,
    setCompletionData,
    setIsSidePanelOpen,
    setPendingNavigationTrigger,
    dispatchSurfaceAction,
  ]);

  // One-time initial spinner: show after websocket connects, hide after first agent chat.text message
  const [showInitSpinner, setShowInitSpinner] = useState(false);
  // Refs for race-free spinner control
  const initSpinnerShownRef = useRef(false);
  const initSpinnerHiddenOnceRef = useRef(false);
  // Removed dynamic UI accumulation & dedupe refs (no longer needed with chat.* events)


  // Helper function to extract agent name from nested message structure
  const extractAgentName = useCallback((data) => {
    const asStr = (v) => (v && typeof v === 'string' && v.trim() && v !== 'Unknown') ? v.trim() : null;
    try {
      return (
        asStr(data.agent) ||
        asStr(data.agentName) ||
        asStr(data.agent_name) ||
        (() => {
          if (data.content && typeof data.content === 'string') {
            const parsed = JSON.parse(data.content);
            return asStr(parsed?.data?.content?.sender) || asStr(parsed?.data?.agent);
          }
          return null;
        })() ||
        'Agent'
      );
    } catch {
      return asStr(data.agent) || asStr(data.agent_name) || 'Agent';
    }
  }, []);

  const shouldSuppressConsecutiveAssistantDuplicate = useCallback((messageList, { agentName, content, source } = {}) => {
    const normalizedContent = String(content || '').trim();
    if (!normalizedContent || !Array.isArray(messageList) || messageList.length === 0) {
      return false;
    }

    for (let i = messageList.length - 1; i >= 0; i -= 1) {
      const candidate = messageList[i];
      if (!candidate || candidate.isThinking) {
        continue;
      }
      if (candidate.sender === 'system') {
        continue;
      }
      if (candidate.sender === 'user') {
        return false;
      }
      if (candidate.__streaming) {
        return false;
      }

      const candidateContent = String(candidate.content || '').trim();
      const candidateSource = candidate.metadata?.source || null;
      if (source !== candidateSource) {
        continue;
      }
      return candidate.sender === 'agent'
        && candidate.agentName === agentName
        && candidateContent === normalizedContent
        && candidateSource === source;
    }

    return false;
  }, []);

  const normalizeSeedComparableText = useCallback((value) => {
    return normalizeComparableText(value);
  }, []);

  const shouldSuppressHiddenSeedEvent = useCallback((eventData) => {
    if (!eventData || typeof eventData !== 'object') {
      return false;
    }

    if (!(eventData.replay || eventData.data?.replay)) {
      return false;
    }

    const workflowName = String(
      currentWorkflowNameRef.current || currentWorkflowName || activeWorkflowName || urlWorkflowName || ''
    ).trim();
    if (!workflowName || !workflowConfig?.getWorkflowConfig) {
      return false;
    }

    const wfCfg = workflowConfig.getWorkflowConfig(workflowName);
    const startupMode = String(wfCfg?.startup_mode || '').trim().toLowerCase();
    if (startupMode === 'userdriven') {
      return false;
    }

    const hiddenInitialMessage = normalizeSeedComparableText(wfCfg?.initial_message);
    if (!hiddenInitialMessage) {
      return false;
    }

    const content = normalizeSeedComparableText(eventData.content || eventData.data?.content);
    if (!content || content !== hiddenInitialMessage) {
      return false;
    }

    const metadata = eventData.metadata && typeof eventData.metadata === 'object'
      ? eventData.metadata
      : eventData.data?.metadata && typeof eventData.data.metadata === 'object'
        ? eventData.data.metadata
        : null;
    const normalizedAgent = String(
      eventData.agent
      || eventData.agent_name
      || eventData.sender
      || eventData.data?.agent
      || eventData.data?.agent_name
      || eventData.data?.sender
      || ''
    ).trim().toLowerCase();
    const normalizedRole = String(eventData.role || eventData.data?.role || '').trim().toLowerCase();
    const source = String(metadata?.source || '').trim().toLowerCase();

    return normalizedAgent === 'user'
      || normalizedRole === 'user'
      || source === 'workflow_user'
      || Boolean(metadata?.input_request_id);
  }, [activeWorkflowName, currentWorkflowName, normalizeSeedComparableText, urlWorkflowName, workflowConfig]);

  const {
    generalSessionsLoading,
    workflowSessionsLoading,
    refreshGeneralSessions,
    refreshWorkflowSessions,
    handleRefreshGeneralSessions,
    handleClearGeneralSessions,
    handleDeleteGeneralSession,
    handleRefreshWorkflowSessions,
    handleClearWorkflowSessions,
  } = useChatSessionHistory({
    api,
    currentAppId,
    currentUserId,
    conversationMode,
    workflowSessions,
    generalMessagesCacheRef,
    setGeneralChatSessions,
    setWorkflowSessions,
    setActiveGeneralChatId,
    setGeneralChatSummary,
    setMessagesWithLogging,
    setCurrentArtifactMessages,
  });

  const hydrateGeneralTranscript = useCallback(async (chatId, options = {}) => {
    if (!api || !chatId) {
      return;
    }
    const saved = savedAskRef.current;
    if (saved && (!saved.id || saved.id !== chatId || saved.userId !== currentUserId || saved.appId !== currentAppId)) {
      setConnectionStatus('error');
      setLoading(false);
      return;
    }
    try {
      const transcript = await api.fetchGeneralChatTranscript(currentAppId, chatId, options);
      if (reviewOwnerRef.current.app_id !== currentAppId || reviewOwnerRef.current.user_id !== currentUserId
        || saved !== savedAskRef.current) return;
      if (saved && (saved.id !== chatId || conversationModeRef.current !== 'ask')) return;
      if (saved && !saved.carrier) {
        if (!transcript?.found || transcript.chat_id !== chatId || !Array.isArray(transcript.messages)
          || transcript.app_id !== currentAppId || transcript.user_id !== currentUserId) {
          setConnectionStatus('error');
          setLoading(false);
          return;
        }
        // Only a socket address. The server rechecks ownership on entry.
        saved.carrier = newSavedAskCarrierId();
        setCurrentChatId(saved.carrier);
      }
      if (!transcript || transcript.chat_id !== chatId || transcript.found === false) {
        return;
      }
      const normalized = (transcript.messages || [])
        .map(mapGeneralMessage)
        .filter(Boolean);
      generalMessagesCacheRef.current = normalized;
      if (conversationModeRef.current === 'ask') {
        setMessagesWithLogging(normalized);
      }
      setActiveGeneralChatId(transcript.chat_id);
      setGeneralChatSummary({
        chatId: transcript.chat_id,
        label: transcript.label || transcript.chat_id,
        lastUpdatedAt: transcript.last_updated_at,
        lastSequence: transcript.last_sequence,
      });
      setGeneralChatSessions((prev) => {
        if (!Array.isArray(prev) || !transcript.chat_id) {
          return prev;
        }
        const next = [...prev];
        const idx = next.findIndex((session) => session?.chat_id === transcript.chat_id);
        if (idx === -1) {
          return prev;
        }
        next[idx] = {
          ...next[idx],
          label: transcript.label || next[idx]?.label,
          last_updated_at: transcript.last_updated_at,
          lastSequence: transcript.last_sequence,
          sequence: transcript.sequence ?? next[idx]?.sequence,
        };
        return next;
      });
    } catch (err) {
      if (saved && saved === savedAskRef.current) {
        setConnectionStatus('error');
        setLoading(false);
      }
      console.error('❌ Failed to hydrate general chat transcript:', err);
    }
  }, [api, conversationMode, currentAppId, currentUserId, setCurrentChatId, mapGeneralMessage, setActiveGeneralChatId, setGeneralChatSummary, setGeneralChatSessions, setMessagesWithLogging]);

  const updateArtifactPayload = useCallback((artifactId, updateFn) => {
    if (!updateFn) return;
    setCurrentArtifactMessages((prev) => {
      if (!Array.isArray(prev) || prev.length === 0) return prev;
      let updated = false;
      const next = prev.map((msg) => {
        const payload = msg?.toolCall?.payload;
        if (!msg?.toolCall) return msg;
        const resolvedId = deriveArtifactId(payload, msg?.toolCall?.tool_call_id || msg?.id);
        if (artifactId && resolvedId !== artifactId) return msg;
        updated = true;
        const nextPayload = updateFn(payload || {});
        return {
          ...msg,
          toolCall: {
            ...msg.toolCall,
            payload: nextPayload,
          },
        };
      });
      if (updated) return next;
      // Fallback: apply to most recent artifact if id mismatch
      const lastIdx = prev.length - 1;
      const last = prev[lastIdx];
      if (last?.toolCall) {
        const nextPayload = updateFn(last.toolCall.payload || {});
        const fallback = [...prev];
        fallback[lastIdx] = {
          ...last,
          toolCall: {
            ...last.toolCall,
            payload: nextPayload,
          },
        };
        return fallback;
      }
      return prev;
    });
  }, [setCurrentArtifactMessages]);

  const applyOptimisticForAction = useCallback((actionId, artifactId, optimistic) => {
    if (!optimistic) return;
    updateArtifactPayload(artifactId, (payload) => {
      if (!optimisticSnapshotsRef.current.has(actionId)) {
        let snapshotPayload = payload;
        try {
          if (payload && typeof payload === 'object') {
            snapshotPayload = JSON.parse(JSON.stringify(payload));
          }
        } catch {}
        optimisticSnapshotsRef.current.set(actionId, { artifactId, payload: snapshotPayload });
      }
      return applyOptimisticUpdate(payload, optimistic);
    });
  }, [updateArtifactPayload]);

  const applyArtifactUpdateForAction = useCallback((artifactId, update) => {
    if (!update) return;
    updateArtifactPayload(artifactId, (payload) => applyArtifactUpdate(payload, update));
  }, [updateArtifactPayload]);

  const cacheServerLastArtifact = useCallback((lastArtifact, options = {}) => {
    const targetChatId = options?.chatId || currentChatId;
    const targetWorkflowName = options?.workflowName || lastArtifact?.workflow_name || currentWorkflowName;
    if (!targetChatId || !lastArtifact?.tool_name || !isCanvasDisplay(lastArtifact.display || 'artifact')) {
      return false;
    }
    if (targetChatId !== currentChatIdRef.current
        || (lastArtifact.chat_id && lastArtifact.chat_id !== targetChatId)
        || (lastArtifact.app_id && lastArtifact.app_id !== currentAppId)
        || (lastArtifact.user_id && lastArtifact.user_id !== currentUserId)) return false;
    // Don't restore an artifact that was emitted by a different workflow — unless
    // this is a same-session workflow continuation (e.g. via "Continue Build").
    // In that case the previous workflow's artifact is valid to show until the
    // new workflow emits its own.
    const lastArtifactWorkflow = lastArtifact?.workflow_name;
    if (lastArtifactWorkflow && options?.workflowName && lastArtifactWorkflow !== options.workflowName) {
      const lastActiveChatId = (() => { try { return getStoredActiveChatId?.(); } catch { return null; } })();
      const isContinuation = targetChatId && (targetChatId === currentChatId || targetChatId === lastActiveChatId);
      if (!isContinuation) {
        return false;
      }
    }

    const { cachedArtifact, restoredArtifactMessage } = projectSavedArtifact(lastArtifact, targetWorkflowName);
    const tool = restoredArtifactMessage.toolCall;
    const artifactPayload = tool.payload;
    const continuation = reviewContinuationRef.current;
    const isContinuation = continuation?.chat_id === targetChatId
      && continuation.target_app_id === artifactPayload.target_app_id
      && continuation.build_registry_id === artifactPayload.build_registry_id
      && continuation.artifact_version_id === artifactPayload.artifact_version_id;
    // Metadata for another review cannot replace a newer live event or its saved copy.
    if (!isContinuation && currentArtifactMessagesRef.current.some(message =>
      !message.toolCall?.restored && message.toolCall?.tool_call_id !== tool.tool_call_id
    )) return false;

    artifactRevisionRef.current += 1;
    if (tool.response_available === true) {
      // A previous step may remain visible, but cannot accept this step's decision.
      if (!tool.tool_call_id || (lastArtifactWorkflow && lastArtifactWorkflow !== targetWorkflowName)) {
        tool.response_available = false;
        cachedArtifact.response_available = false;
      } else if (artifactPayload.awaiting_response !== false) {
        const revision = artifactRevisionRef.current;
        tool.onResponse = response => {
          const active = currentArtifactMessagesRef.current.some(message =>
            message.toolCall?.tool_call_id === tool.tool_call_id && message.toolCall.response_available === true);
          if (!active || currentChatIdRef.current !== targetChatId || artifactRevisionRef.current !== revision) {
            throw new Error('This saved review is not active.');
          }
          return submitToolCallResponse(tool.tool_call_id, response, {
            baseUrl: api?.getHttpBaseUrl?.(), token: getAccessToken(),
          });
        };
      }
    }

    let storedPanelOpen = null;
    let hadStoredArtifact = false;
    try {
      storedPanelOpen = getStoredArtifactPanelOpen(targetChatId);
      hadStoredArtifact = Boolean(
        readStoredCurrentArtifact(targetChatId)
        || readStoredLastArtifact(targetChatId)
      );
    } catch (_) {
      storedPanelOpen = null;
      hadStoredArtifact = false;
    }

    try {
      writeStoredLastArtifact(targetChatId, cachedArtifact);
      writeStoredCurrentArtifact(targetChatId, restoredArtifactMessage);
      artifactCacheValidRef.current = true;
    } catch (e) {
      console.warn('⚠️ Failed to cache server last_artifact', e);
    }

    setCurrentArtifactMessages((prev) => {
      // Server metadata supersedes a cached snapshot, including a replaced
      // review ID. Preserve newer live events and their in-session edits.
      if (!isContinuation && prev?.some(message => !message.toolCall?.restored)) {
        return prev.map(message => cachedArtifact.response_available === false
          && message?.toolCall?.tool_call_id === cachedArtifact.tool_call_id
          ? {...message, toolCall: {...message.toolCall, response_available: false}}
          : message);
      }
      return [restoredArtifactMessage];
    });
    lastArtifactEventRef.current = cachedArtifact.tool_call_id || restoredArtifactMessage.id;
    artifactAutoClearRef.current = false;
    artifactRestoredOnceRef.current = true;

    if (!(storedPanelOpen === false && hadStoredArtifact)) {
      setIsSidePanelOpen(true);
      if (setLayoutMode) {
        setLayoutMode('split');
      }
    }

    return true;
  }, [api, currentAppId, currentUserId, currentChatId, currentWorkflowName, setIsSidePanelOpen, setLayoutMode]);

  const handleMissingBackendArtifact = useCallback((chatId, workflowName = null) => {
    // Transport reconnects in Ask must not dispatch ui.render for a cached workflow.
    if (!chatId || conversationModeRef.current === 'ask') {
      return false;
    }
    // A socket metadata frame can omit last_artifact even after the HTTP
    // lookup confirmed this review. Never replace a displayed decision with
    // its serialized copy merely because that optional field is absent.
    if (currentChatIdRef.current === chatId && currentArtifactMessagesRef.current?.length) {
      return true;
    }
    const restored = restoreStoredArtifactForChat(chatId, workflowName || currentWorkflowName);
    if (restored) {
      return true;
    }

    // If there is already an artifact in view from a previous workflow session
    // (e.g. an overview card from a discovery workflow switching to a build workflow
    // via "continue build"), preserve it until the new workflow emits its own.
    // Clearing here would leave the panel empty for the entire handoff window.
    if (Array.isArray(currentArtifactMessagesRef.current) && currentArtifactMessagesRef.current.length > 0) {
      return false;
    }

    clearStoredArtifactState(chatId);
    setCurrentArtifactMessages([]);
    lastArtifactEventRef.current = null;
    artifactRestoredOnceRef.current = false;
    artifactCacheValidRef.current = false;
    return false;
  }, [
    currentWorkflowName,
    restoreStoredArtifactForChat,
    setCurrentArtifactMessages,
  ]);

  const chatMetaHydratedRef = useRef(new Set());
  const chatMetaHydrationInFlightRef = useRef(new Map());
  const chatMetaHydrationMissedAtRef = useRef(new Map());
  const withdrawArtifactReview = useCallback((eventId, dismiss) => {
    const chatId = currentChatIdRef.current;
    const visibleId = lastArtifactEventRef.current;
    if (eventId && visibleId && eventId !== visibleId) {
      // A pending read can still refer to the withdrawn decision. Keep
      // the unrelated visible review and its response permission intact.
      for (const read of chatMetaHydrationInFlightRef.current.values()) {
        if (read.chatId === chatId) read.withdrawn.add(eventId);
      }
      return;
    }
    // Withdrawal can beat both the first render and the delayed cache read.
    artifactRevisionRef.current += 1;
    if (!visibleId) return;
    if (!dismiss) {
      setCurrentArtifactMessages(previous => previous.map(message => {
        const tool = message.toolCall;
        if (tool?.tool_call_id !== eventId || tool.payload?.interaction_type === 'ui_surface'
            || tool.payload?.awaiting_response === false) return message;
        return {...message, toolCall: {...tool, response_available: false, onResponse: null}};
      }));
      return;
    }
    setIsSidePanelOpen(false);
    lastArtifactEventRef.current = null;
    artifactAutoClearRef.current = true;
    artifactCacheValidRef.current = false;
    setCurrentArtifactMessages([]);
    if (chatId) clearStoredArtifactState(chatId);
  }, [setIsSidePanelOpen]);

  const dismissToolCall = useCallback(eventId => {
    if (eventId) {
      setMessagesWithLogging(previous => previous.filter(message =>
        message?.metadata?.toolCallId !== eventId || !(
          message.metadata.type === 'tool_call_agent_message'
          || message.metadata.type === 'composer_tool_call'
          || message.metadata.hideInTranscript
        )
      ));
    }
    withdrawArtifactReview(eventId, true);
  }, [setMessagesWithLogging, withdrawArtifactReview]);

  const hydrateServerArtifactForChat = useCallback(async (options = {}) => {
    if (!api || typeof api.get !== 'function') {
      return false;
    }

    const targetChatId = options?.chatId || currentChatId;
    const targetWorkflowName = (
      resolveKnownWorkflowName(options?.workflowName)
      || options?.workflowName
      || currentWorkflowName
    );
    if (!currentAppId || !targetWorkflowName || !targetChatId) {
      return false;
    }

    const metaKey = JSON.stringify([currentAppId, currentUserId, targetWorkflowName, targetChatId]);
    if (!options?.force && chatMetaHydratedRef.current.has(metaKey)) {
      return false;
    }
    if (!options?.force) {
      const missedAt = chatMetaHydrationMissedAtRef.current.get(metaKey);
      if (missedAt && Date.now() - missedAt < 5000) {
        return false;
      }
    }
    if (!options?.force && chatMetaHydrationInFlightRef.current.has(metaKey)) {
      return false;
    }

    const encodedAppId = encodeURIComponent(currentAppId);
    const encodedWorkflow = encodeURIComponent(targetWorkflowName);
    const encodedChatId = encodeURIComponent(targetChatId);

    const requestId = {chatId: targetChatId, withdrawn: new Set()};
    const requestedRevision = artifactRevisionRef.current;
    chatMetaHydrationInFlightRef.current.set(metaKey, requestId);
    logChatPersistence('server_artifact_hydrate_requested', {
      reason: options?.reason || null,
      chatId: targetChatId,
      workflowName: targetWorkflowName,
      force: Boolean(options?.force),
    });

    try {
      const meta = await api.get(`/api/chats/meta/${encodedAppId}/${encodedWorkflow}/${encodedChatId}`);
      // A forced terminal-status refresh supersedes older metadata, including its cleanup.
      if (chatMetaHydrationInFlightRef.current.get(metaKey) !== requestId
          || currentChatIdRef.current !== targetChatId) return false;
      if (!meta) {
        return false;
      }
      // The server returns only valid Studio model ids.
      const model = meta.refinement_model;
      const knownModel = typeof model === 'string' && model ? model : undefined;
      setBoundChatModels(previous => {
        if (previous.get(targetChatId) === knownModel) return previous;
        const next = new Map(previous);
        if (knownModel) next.set(targetChatId, knownModel);
        else next.delete(targetChatId);
        return next;
      });
      observeSessionMeta(meta);
      if (isFailedWorkflowSession(meta.status)) setLoading(false);

      if (meta.cache_seed !== undefined && meta.cache_seed !== null) {
        setCacheSeed(meta.cache_seed);
        setStoredChatCacheSeed(targetChatId, meta.cache_seed);
      }
      if (meta.exists === false) {
        setChatExists(false);
        logChatPersistence('server_artifact_hydrate_missing_chat', {
          reason: options?.reason || null,
          chatId: targetChatId,
          workflowName: targetWorkflowName,
        });
        return false;
      }
      if (meta.exists === true) {
        setChatExists(true);
      }

      // A socket decision (including a denial) can arrive while metadata is in flight.
      if (requestedRevision !== artifactRevisionRef.current) return false;
      if (meta.last_artifact?.tool_name) {
        if (requestId.withdrawn.has(meta.last_artifact.tool_call_id)
            || (meta.chat_id && meta.chat_id !== targetChatId)
            || (meta.app_id && meta.app_id !== currentAppId)
            || (meta.user_id && meta.user_id !== currentUserId)) return false;
        const cached = cacheServerLastArtifact(meta.last_artifact, {
          chatId: targetChatId,
          workflowName: targetWorkflowName,
        });
        if (cached) {
          chatMetaHydratedRef.current.add(metaKey);
          chatMetaHydrationMissedAtRef.current.delete(metaKey);
        }
        logChatPersistence('server_artifact_hydrate_result', {
          reason: options?.reason || null,
          chatId: targetChatId,
          workflowName: targetWorkflowName,
          cached,
          toolName: meta.last_artifact.tool_name,
          display: meta.last_artifact.display || null,
        });
        return cached;
      }

      logChatPersistence('server_artifact_hydrate_result', {
        reason: options?.reason || null,
        chatId: targetChatId,
        workflowName: targetWorkflowName,
        cached: false,
        toolName: null,
      });
      chatMetaHydrationMissedAtRef.current.set(metaKey, Date.now());
      return false;
    } catch (err) {
      console.warn('⚠️ Failed to hydrate chat metadata', err);
      logChatPersistence('server_artifact_hydrate_error', {
        reason: options?.reason || null,
        chatId: targetChatId,
        workflowName: targetWorkflowName,
        error: err?.message || String(err),
      });
      return false;
    } finally {
      if (chatMetaHydrationInFlightRef.current.get(metaKey) === requestId) {
        chatMetaHydrationInFlightRef.current.delete(metaKey);
      }
    }
  }, [api, cacheServerLastArtifact, currentAppId, currentUserId, currentChatId, currentWorkflowName, resolveKnownWorkflowName, observeSessionMeta]);

  useEffect(() => {
    if (conversationMode !== 'workflow' || !currentAppId || !currentWorkflowName || !currentChatId) {
      return undefined;
    }

    hydrateServerArtifactForChat({
      chatId: currentChatId,
      workflowName: currentWorkflowName,
      reason: 'workflow_chat_meta_effect',
    });
    return undefined;
  }, [
    conversationMode,
    currentAppId,
    currentWorkflowName,
    currentChatId,
    hydrateServerArtifactForChat,
  ]);

  const handleIncomingRef = useRef(null);

  // Connection checks can finish before Router commits a journey advance.
  // Always update the path and query together, even from the previous render.
  const replaceSavedAskRoute = useCallback(chatId => {
    const params = new URLSearchParams(location.search);
    params.delete('generalChatId');
    params.set('general_chat_id', chatId);
    navigate({ pathname: location.pathname, search: params.toString(), hash: location.hash }, { replace: true });
  }, [location, navigate]);

  const replaceWorkflowRoute = useCallback((chatId, workflow) => {
    const params = new URLSearchParams(location.search);
    if (params.get('chat_id') === String(chatId)
      && params.get('mode') === 'workflow'
      && params.get('workflow') === workflow
      && (!pathWorkflowName || pathWorkflowName === encodeURIComponent(workflow))) return false;
    params.delete('general_chat_id');
    params.delete('generalChatId');
    params.delete('force_ask');
    params.set('chat_id', String(chatId));
    params.set('workflow', workflow);
    params.set('mode', 'workflow');
    const path = location.pathname.split('/');
    if (pathWorkflowName) path[3] = encodeURIComponent(workflow);
    navigate({ pathname: path.join('/'), search: params.toString(), hash: location.hash }, { replace: true });
    return true;
  }, [location.hash, location.pathname, location.search, pathWorkflowName, navigate]);

  // A journey advances on the server. Its new socket replays the run on
  // connect, so resuming the route again would race the next automatic step.
  const pendingJourneyRouteRef = useRef(null);
  const adoptJourneyChat = useCallback((chatId, workflow) => {
    queryResumeHandledRef.current = `${chatId}:${workflow}`;
    setConnectionStatus('disconnected');
    rememberWorkflowChatSession(chatId, workflow);
    pendingJourneyRouteRef.current = replaceWorkflowRoute(chatId, workflow)
      ? { origin: location, chatId, workflow, appId: currentAppId, userId: currentUserId }
      : null;

    // Leave the previous chat's saved history intact. Its in-memory review
    // and pending input must never be persisted under the next chat's ID.
    workflowConnectReplayPolicyRef.current = null;
    workflowReplayPendingRef.current = false;
    workflowMessagesCacheRef.current = [];
    workflowMessagesSharedRef.current = [];
    messagesRef.current = [];
    setWorkflowMessages([]);
    setMessagesWithLogging([]);
    setPendingWorkflowReply(null);
    setPendingHarnessDecision(null);
    setPendingHarnessDecisionError(null);
    viewArtifactSnapshotRef.current = null;
    artifactWorkspaceSnapshotRef.current = { isOpen: false, messages: [], layoutMode: 'split' };
    currentArtifactMessagesRef.current = [];
    setCurrentArtifactMessages([]);
    lastArtifactEventRef.current = null;
    artifactRestoredOnceRef.current = false;
    artifactCacheValidRef.current = false;
    dispatchSurfaceAction?.({ type: 'ARTIFACT_CLEARED' });
  }, [currentAppId, currentUserId, location, dispatchSurfaceAction, replaceWorkflowRoute, rememberWorkflowChatSession,
    setMessagesWithLogging, setWorkflowMessages]);

  // Simplified incoming handler (namespaced chat.* only)
  const handleIncoming = useCallback((data) => {
    if (!data?.type) return;
    if (dispatchSurfaceEvent) {
      dispatchSurfaceEvent(data);
    }
    const showSystemMessages = debugFlag('mozaiks.show_system_messages') || debugFlag('mozaiks.debug_pipeline');
    const applyWorkflowSessionMeta = (metaData = {}) => {
      observeSessionMeta(metaData);
      const metaChatId = String(metaData.chat_id || '').trim() || currentChatId || null;
      const rawWorkflowName = String(
        metaData.workflow_name
        || currentWorkflowName
        || activeWorkflowName
        || urlWorkflowName
        || ''
      ).trim();
      const metaWorkflowName = rawWorkflowName
        ? (resolveKnownWorkflowName(rawWorkflowName) || rawWorkflowName)
        : null;

      if (conversationModeRef.current === 'workflow') {
        if (metaChatId && metaChatId !== currentChatId) {
          setCurrentChatId(metaChatId);
        }
        if (metaChatId) {
          setActiveChatId(metaChatId);
        }
        if (metaWorkflowName) {
          setCurrentWorkflowName(metaWorkflowName);
          setActiveWorkflowName(metaWorkflowName);
        }
        if (metaChatId && metaWorkflowName) {
          rememberWorkflowChatSession(metaChatId, metaWorkflowName);
        }
      }

      return { chatId: metaChatId, workflowName: metaWorkflowName };
    };
    // Robust spinner hide: only once
    try {
      if (initSpinnerShownRef.current && !initSpinnerHiddenOnceRef.current) {
        const outerType = data.type || '';
        const isText = outerType === 'chat.text';
        const isMeta = outerType === 'chat_meta' || outerType === 'chat.chat_meta';
        const isStreamChunk = outerType === 'chat.stream_chunk';
        const serializedText = !isText && typeof data.content === 'string' && data.content.includes('"type":"chat.text"');
        if (isText || isMeta || isStreamChunk || serializedText) {
          initSpinnerHiddenOnceRef.current = true;
          setShowInitSpinner(false);
        }
      }
    } catch {}
    if (debugFlag('mozaiks.debug_pipeline')) {
      const agentDbg = data.agent || data.agent_name;
      if ((data.type === 'chat.print' || data.type === 'chat.text') && data.is_visual === false) {
        console.warn('💬 [PIPELINE] Non-visual agent message received (unexpected?)', agentDbg);
      }
    }

    // Handle chat_meta events (which may not have chat. prefix)
    if (data.type === 'chat_meta' || data.type === 'chat.chat_meta') {
      // Initial metadata handshake from backend
      const metaData = data.data && typeof data.data === 'object' ? data.data : data;
      if ((metaData.app_id && metaData.app_id !== currentAppId)
          || (metaData.user_id && metaData.user_id !== currentUserId)) return;
      const { chatId: metaChatId, workflowName: metaWorkflowName } = applyWorkflowSessionMeta(metaData);
      applySessionStatePendingHarnessDecision(metaData.session_state);
      applySessionStatePendingTransition(metaData.session_state);
      if (metaData.cache_seed !== undefined && metaData.cache_seed !== null) {
        setCacheSeed(metaData.cache_seed);
        if (metaChatId) {
          setStoredChatCacheSeed(metaChatId, metaData.cache_seed);
        }
      }
      if (metaData.chat_exists === false && reviewContinuationRef.current?.chat_id !== metaChatId) {
        // Backend indicates this chat_id had no persisted session (fresh after client-side reuse)
        artifactRevisionRef.current += 1;
        setChatExists(false);
        clearStoredArtifactState(metaChatId);
        // Reset any prior artifact state
        setCurrentArtifactMessages([]);
        lastArtifactEventRef.current = null;
        artifactCacheValidRef.current = false;
        artifactRestoredOnceRef.current = true; // prevent later restore effect
      } else if (metaData.chat_exists === true) {
        setChatExists(true);
        if (!metaData.last_artifact || !metaData.last_artifact.tool_name) {
          handleMissingBackendArtifact(metaChatId, metaWorkflowName);
        }

        if (metaData.last_artifact && metaData.last_artifact.tool_name) {
          cacheServerLastArtifact(metaData.last_artifact, {
            chatId: metaChatId,
            workflowName: metaWorkflowName,
          });
        }
      }
      return;
    }
    
    // Some backends double-serialize the envelope: outer {type, content: JSON-stringified {type:"chat.text", data:{...}}}
    // Detect and unwrap once so downstream logic always works with a flat object.
    // Do this BEFORE checking for chat. prefix so we can unwrap "unknown" events that contain chat events.
    try {
      if (data.type === 'unknown' && typeof data.content === 'string' && data.content.startsWith('{') && data.content.includes('"type":"')) {
        const inner = JSON.parse(data.content);
        // Nested text can supply display content only. Control events must arrive
        // as typed frames, even when a message quotes a recognized event name.
        if (['chat.text', 'chat.print', 'chat.stream_chunk', 'chat.stream_end'].includes(inner?.type)) {
          const innerData = inner.data || {};
          data.type = inner.type;
          if (typeof innerData.content === 'string') data.content = innerData.content;
          if (innerData.agent) data.agent = innerData.agent;
          if (innerData.agent_name) data.agent_name = innerData.agent_name;
          if (innerData.sender && !innerData.agent && !innerData.agent_name) data.agent = innerData.sender;
          // Capability flags
          data.is_structured_capable = !!innerData.is_structured_capable;
          if (innerData.is_visual !== undefined) data.is_visual = innerData.is_visual;
          if (innerData.is_tool_agent !== undefined) data.is_tool_agent = innerData.is_tool_agent;
          if (innerData.ui_visibility !== undefined) data.ui_visibility = innerData.ui_visibility;
          if (innerData.trace_reason !== undefined) data.trace_reason = innerData.trace_reason;
          if (innerData.trace_agent !== undefined) data.trace_agent = innerData.trace_agent;
          if (innerData.sequence !== undefined) data.sequence = innerData.sequence;
          if (innerData.stream_id !== undefined) data.stream_id = innerData.stream_id;
          if (innerData.full_content !== undefined) data.full_content = innerData.full_content;
          if (innerData.metadata !== undefined) data.metadata = innerData.metadata;
          // Preserve structured output payloads if present
          if (innerData.structured_output !== undefined) data.structured_output = innerData.structured_output;
          if (innerData.structured_schema !== undefined) data.structured_schema = innerData.structured_schema;
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
        }
      }
    } catch (e) {
      if (debugFlag('mozaiks.debug_pipeline')) console.warn('⚠️ [PIPELINE] failed to unwrap nested envelope', e);
    }
    
    if (!data.type.startsWith('chat.') && !data.type.startsWith('ui.') && !['unknown', 'error'].includes(data.type)) return;

    // Some events may arrive already as { type:'chat.text', data:{ ...actualFields... } } (no double-serialization)
    // or after the above unwrap we can still retain an inner data object we need to promote.
    try {
      if (data.data && typeof data.data === 'object') {
        const inner = data.data;
        // Promote only if target field missing or clearly placeholder
        const promote = (k, aliasArr=[]) => {
          if (inner[k] === undefined) return;
          if (data[k] === undefined || data[k] === 'Unknown' || data[k] === null) data[k] = inner[k];
          // Apply aliases (e.g. sender -> agent) if primary absent
          aliasArr.forEach(alias => {
            if (data[alias] === undefined && inner[k] !== undefined) data[alias] = inner[k];
          });
        };
        promote('agent');
        promote('agent_name');
        // sender can act as agent fallback
        if (!data.agent && !data.agent_name && inner.sender) data.agent = inner.sender;
        // Core textual content (avoid overwriting if we already have a non-empty string)
        if (inner.content && (!data.content || !String(data.content).trim())) data.content = inner.content;
        // Capability / classification flags
        ['is_visual','is_structured_capable','is_tool_agent'].forEach(f => { if (inner[f] !== undefined && data[f] === undefined) data[f] = inner[f]; });
        // Structured output payload + schema
        if (inner.structured_output !== undefined && data.structured_output === undefined) data.structured_output = inner.structured_output;
        if (inner.structured_schema !== undefined && data.structured_schema === undefined) data.structured_schema = inner.structured_schema;
        // UI tool / component hints (input_request etc.) + error messages
        ['component_type','tool_name','tool_call_id','request_id','prompt','success','interaction_type','activity_type','status','status_message','workflow_name','corr','call_id','payload','message','error_code','ui_visibility','trace_reason','trace_agent','sequence','stream_id','full_content','metadata','role','replay','index','timestamp'].forEach(f => {
          if (inner[f] !== undefined && data[f] === undefined) data[f] = inner[f];
        });
      }
    } catch (e) {
      if (debugFlag('mozaiks.debug_pipeline')) console.warn('⚠️ [PIPELINE] failed to promote data.data fields', e);
    }

    // Final resolution / fallback normalization before dispatch
    try {
      if (typeof data.content === 'object' && data.content !== null) {
        // Some backends might leave content object like { content: 'text' }
        if (data.content.content && typeof data.content.content === 'string') {
          data.content = data.content.content;
        } else if (data.content.text && typeof data.content.text === 'string') {
          data.content = data.content.text;
        } else if (data.content.message && typeof data.content.message === 'string') {
          data.content = data.content.message;
        }
      }
      if (!data.agent && !data.agent_name && data.sender) data.agent = data.sender;
      if (debugFlag('mozaiks.debug_pipeline')) {
      }
    } catch {}

    const evt = data.type.startsWith('chat.') ? data.type.slice(5) : data.type;
    if (evt !== 'error') setChatStatusProgress(current => applyChatProgressEvent(current, {
      mode: conversationModeRef.current,
      chatId: currentChatIdRef.current,
      workflowName: currentWorkflowNameRef.current,
    }, data));
    switch (evt) {
      case 'mode_changed': {
        const payload = data.data || {};
        const nextMode = payload.mode || payload.status;
        if (nextMode === 'general') {
          setConversationMode('ask');
          const generalId = payload.general_chat_id || payload.chat_id;
          if (wsRef.current?.generalChatId) {
            if (savedAskRef.current?.pendingNew || wsRef.current.generalChatId !== generalId
              || savedAskRef.current?.id !== generalId) return;
            if (savedAskRef.current.draftScope?.[1] === generalId) savedAskRef.current.draftScope = null;
            setAcknowledgedAsk(wsRef.current);
          }
          if (generalId) {
            setActiveGeneralChatId(generalId);
            setGeneralChatSummary({
              chatId: generalId,
              label: payload.general_chat_label || payload.label || 'Ask',
              lastUpdatedAt: payload.last_updated_at || payload.timestamp || null,
              lastSequence: payload.general_chat_sequence,
            });
            if (!wsRef.current?.generalChatId && !generalHydrationPendingRef.current) {
              generalHydrationPendingRef.current = true;
              Promise.resolve(hydrateGeneralTranscript(generalId)).finally(() => {
                generalHydrationPendingRef.current = false;
              });
            }
          }
          refreshGeneralSessions();
        } else if (nextMode === 'workflow') {
          setConversationMode('workflow');
        }
        if (payload.message && showSystemMessages) {
          setMessagesWithLogging((prev) => ([
            ...prev,
            {
              id: `mode-msg-${Date.now()}`,
              sender: 'system',
              agentName: 'System',
              content: payload.message,
              isStreaming: false,
            }
          ]));
        }
        return;
      }
      case 'general_session_created': {
        const payload = data.data || {};
        const generalId = payload.general_chat_id || payload.chat_id;
        const saved = savedAskRef.current;
        if (saved && (!saved.pendingNew || saved.pendingNew !== wsRef.current
          || saved.carrier !== currentChatId || saved.id === generalId || typeof generalId !== 'string')) return;
        if (generalId) {
          generalMessagesCacheRef.current = [];
          escalationCardInjectedRef.current = false; // reset per new ask session
          const connection = wsRef.current;
          if (saved) {
            saved.pendingNew = null;
            saved.id = generalId;
            connection.generalChatId = generalId;
            replaceSavedAskRoute(generalId);
          }
          setActiveGeneralChatId(generalId);
          setGeneralChatSummary({
            chatId: generalId,
            label: payload.general_chat_label || payload.label || 'Ask',
            lastUpdatedAt: payload.last_updated_at || payload.timestamp || null,
            lastSequence: payload.general_chat_sequence,
          });
          setConversationMode('ask');
          generalHydrationPendingRef.current = true;
          Promise.resolve(hydrateGeneralTranscript(generalId)).finally(() => {
            generalHydrationPendingRef.current = false;
            if (saved && saved === savedAskRef.current && !saved.pendingNew
              && connection === wsRef.current && saved.id === generalId) {
              setAcknowledgedAsk(connection);
            }
          });
        }
        refreshGeneralSessions();
        return;
      }
      case 'transition_requested': {
        const payload = data.data || {};
        if (payload.transition_id) {
          setPendingTransitionId(payload.transition_id);
          setPendingTransitionContext(payload.context_variables || {});
        }
        return;
      }
      case 'context_switched': {
        const payload = data.data || {};
        const targetChatId = payload.to_chat_id || payload.chat_id;
        if (targetChatId && targetChatId !== currentChatIdRef.current && payload.workflow_name) {
          if (payload.from_chat_id && payload.from_chat_id !== currentChatIdRef.current) return;
          adoptJourneyChat(targetChatId, payload.workflow_name);
        }
        if (targetChatId) {
          setCurrentChatId(targetChatId);
          setActiveChatId(targetChatId);
          try { localStorage.setItem(LOCAL_STORAGE_KEY, targetChatId); } catch {}
        }
        if (payload.workflow_name) {
          currentWorkflowNameRef.current = payload.workflow_name;
          setCurrentWorkflowName(payload.workflow_name);
          setActiveWorkflowName(payload.workflow_name);
        }
        setConversationMode('workflow');
        setWorkflowCompleted(false);
        setCompletionData(null);
        // The journey has moved on. A workflow_complete overlay raised by the
        // step we just left would otherwise render on top of the step that just
        // started — a full-screen wall naming an internal workflow, whose only
        // button dismisses itself. Clear it and let the new step show through.
        if (pendingTransitionIdRef.current === 'workflow_complete') {
          setPendingTransitionId(null);
          setPendingTransitionContext({});
        }
        if (payload.message && showSystemMessages) {
          setMessagesWithLogging((prev) => ([
            ...prev,
            {
              id: `ctx-msg-${Date.now()}`,
              sender: 'system',
              agentName: 'System',
              content: payload.message,
              isStreaming: false,
            }
          ]));
        }
        return;
      }
      case 'stream_chunk': {
        // Real-time token streaming from AG2/transport chunk pipeline.
        // Each chunk is one word (or small slice) of the agent response.
        const agentNameChunk = extractAgentName(data);
        const chunkContent = data.content || '';
        const streamId = data.stream_id || null;
        const streamChunkMetadata = data.metadata || data.data?.metadata || null;
        if (!chunkContent) return;
        // Hide init spinner on first streaming token
        if (showInitSpinner) setShowInitSpinner(false);
        initSpinnerHiddenOnceRef.current = true;
        setMessagesWithLogging(prev => {
          // Clear thinking bubbles when the first chunk of a new message arrives
          const withoutThinking = prev.filter(m => !m.isThinking);
          const updated = [...withoutThinking];
          // Append to an existing in-progress streaming message for this agent
          for (let i = updated.length - 1; i >= 0; i--) {
            const m = updated[i];
            const sameStream = streamId && m.__streamId && m.__streamId === streamId;
            const sameAgentFallback = !streamId && !m.__streamId && m.agentName === agentNameChunk;
            if (m.__streaming && (sameStream || sameAgentFallback)) {
              updated[i] = {
                ...m,
                content: `${m.content || ''}${chunkContent}`,
                metadata: streamChunkMetadata || m.metadata || null,
              };
              return updated;
            }
          }
          // No existing streaming message — create one using event metadata
          updated.push({
            id: `stream-chunk-${Date.now()}`,
            sender: 'agent',
            agentName: agentNameChunk,
            content: chunkContent,
            isStreaming: true,
            __streaming: true,
            __streamId: streamId,
            isStructuredCapable: !!(data.is_structured_capable),
            isVisual: data.is_visual !== undefined ? !!data.is_visual : true,
            isToolAgent: !!(data.is_tool_agent),
            metadata: streamChunkMetadata,
          });
          return updated;
        });
        return;
      }
      case 'stream_end': {
        // End of a streaming turn — finalize the streamed message.
        // stream_end carries the authoritative full_content plus any capability
        // metadata (is_visual, structured_output, etc.) that were on chat.text.
        const agentNameEnd = extractAgentName(data);
        const finalContent = data.full_content || data.content || '';
        const streamEndMetadata = data.metadata || data.data?.metadata || {};
        const streamId = data.stream_id || data.data?.stream_id || null;
        if (conversationModeRef.current === 'ask' && streamEndMetadata?.source !== 'general_agent') {
          if (finalContent) {
            cacheWorkflowTranscriptMessage({
              id: `stream-end-${Date.now()}`,
              sender: 'agent',
              agentName: agentNameEnd,
              content: finalContent,
              isStreaming: false,
              isStructuredCapable: !!(data.is_structured_capable),
              isVisual: data.is_visual !== undefined ? !!data.is_visual : true,
              isToolAgent: !!(data.is_tool_agent),
              structuredOutput: data.structured_output || null,
              structuredSchema: data.structured_schema || null,
              metadata: streamEndMetadata || null,
            }, {
              chatId: data.chat_id || data.chatId || currentChatId || activeChatId || null,
              workflowName: streamEndMetadata?.workflow_name || currentWorkflowName || activeWorkflowName || null,
            });
          }
          if (showInitSpinner) {
            setShowInitSpinner(false);
          }
          return;
        }
        setMessagesWithLogging(prev => {
          const updated = [...prev];
          for (let i = updated.length - 1; i >= 0; i--) {
            const m = updated[i];
            const sameStream = streamId && m.__streamId && m.__streamId === streamId;
            const sameAgentFallback = !streamId && !m.__streamId && m.agentName === agentNameEnd;
            if (m.__streaming && (sameStream || sameAgentFallback)) {
              const finalized = {
                ...m,
                content: finalContent || m.content,
                isStreaming: false,
                metadata: streamEndMetadata || m.metadata || null,
              };
              delete finalized.__streaming;
              delete finalized.__streamId;
              // Apply capability flags forwarded from the original chat.text data
              if (data.is_structured_capable !== undefined) finalized.isStructuredCapable = !!data.is_structured_capable;
              if (data.is_visual !== undefined) finalized.isVisual = !!data.is_visual;
              if (data.is_tool_agent !== undefined) finalized.isToolAgent = !!data.is_tool_agent;
              if (data.structured_output) finalized.structuredOutput = data.structured_output;
              if (data.structured_schema) finalized.structuredSchema = data.structured_schema;
              updated[i] = finalized;
              return updated;
            }
          }
          // No in-progress streaming message found — add a finished message directly
          if (finalContent) {
            if (shouldSuppressConsecutiveAssistantDuplicate(updated, {
              agentName: agentNameEnd,
              content: finalContent,
              source: streamEndMetadata?.source || null,
            })) {
              return updated;
            }
            updated.push({
              id: `stream-end-${Date.now()}`,
              sender: 'agent',
              agentName: agentNameEnd,
              content: finalContent,
              isStreaming: false,
              isStructuredCapable: !!(data.is_structured_capable),
              isVisual: data.is_visual !== undefined ? !!data.is_visual : true,
              isToolAgent: !!(data.is_tool_agent),
              structuredOutput: data.structured_output || null,
              structuredSchema: data.structured_schema || null,
              metadata: streamEndMetadata || null,
            });
          }
          return updated;
        });
        // Mobile badge: notify if the artifact drawer is covering the chat feed
        if (isMobileView && mobileDrawerState === 'expanded') {
          setHasUnseenChat(true);
        }
        // Escalation card: inject inline when the AI response mentions the ? / operator support path
        if (
          conversationMode === 'ask' &&
          finalContent &&
          !escalationCardInjectedRef.current
        ) {
          const ESCALATION_CUE = /\?.*button|\btap\s+the\s+\?|click\s+the\s+\?|reach\s+an?\s+operator|operator\s+directly|connect\s+with\s+an?\s+operator/i;
          if (ESCALATION_CUE.test(finalContent)) {
            escalationCardInjectedRef.current = true;
            setMessagesWithLogging(prev => [
              ...prev,
              {
                id: `escalation-${Date.now()}`,
                sender: 'agent',
                agentName: agentNameEnd,
                content: '',
                toolCall: { tool_name: 'EscalationCard', payload: {} },
                isStreaming: false,
              },
            ]);
          }
        }
        return;
      }
      case 'print': {
        const printVisibility = data.ui_visibility || data.data?.ui_visibility || data.metadata?.ui_visibility || null;
        const showTraceMessages = debugFlag('mozaiks.show_trace_messages') || debugFlag('mozaiks.debug_pipeline');
        if (printVisibility === 'hidden') {
          return;
        }
        if (printVisibility === 'trace' && !showTraceMessages) {
          return;
        }
        if (shouldSuppressHiddenSeedEvent(data)) {
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          if (showInitSpinner) setShowInitSpinner(false);
          return;
        }
        const printMetadata = data.metadata || data.data?.metadata || {};
        if (conversationMode === 'ask' && printMetadata?.source !== 'general_agent') {
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          return;
        }
        const agentName = extractAgentName(data);
        const chunk = data.content || '';
        if (!chunk) return;
        setMessagesWithLogging(prev => {
          const updated = [...prev];
            for (let i = updated.length -1; i>=0; i--) {
              const m = updated[i];
              if (m.__streaming && m.agentName === agentName) {
                m.content += chunk;
                if (debugFlag('mozaiks.debug_pipeline')) {
                }
                return updated;
              }
            }
          // Capability flags (new schema) from backend event data
          const isStructuredCapable = !!data.is_structured_capable;
          const isVisual = !!data.is_visual;
          const isToolAgent = !!data.is_tool_agent;
          updated.push({
            id:`stream-${Date.now()}`,
            sender:'agent',
            agentName,
            content:chunk,
            isStreaming:true,
            __streaming:true,
            isStructuredCapable,
            isVisual,
            isToolAgent
          });
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          return updated;
        });
        return;
      }
      case 'text': {
        const textVisibility = data.ui_visibility || data.data?.ui_visibility || data.metadata?.ui_visibility || null;
        const showTraceMessages = debugFlag('mozaiks.show_trace_messages') || debugFlag('mozaiks.debug_pipeline');
        if (textVisibility === 'hidden') {
          return;
        }
        if (textVisibility === 'trace' && !showTraceMessages) {
          return;
        }
        if (shouldSuppressHiddenSeedEvent(data)) {
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          if (showInitSpinner) {
            setShowInitSpinner(false);
          }
          return;
        }
        const content = data.content || '';
        const metadataSource = data.metadata || data.data?.metadata || {};
        const isReplayEvent = Boolean(data.replay);
        const replayIndexRaw = data.index;
        const replayIndex = Number.isFinite(replayIndexRaw)
          ? Number(replayIndexRaw)
          : Number.isFinite(Number(replayIndexRaw))
            ? Number(replayIndexRaw)
            : null;
        const serverSequenceRaw = data.sequence;
        const serverSequence = Number.isFinite(serverSequenceRaw)
          ? Number(serverSequenceRaw)
          : Number.isFinite(Number(serverSequenceRaw))
            ? Number(serverSequenceRaw)
            : null;
        const normalizedAgent = (data.agent || data.agent_name || data.sender || '').toLowerCase();
        const isGeneralUserEcho = metadataSource?.source === 'general_agent' && normalizedAgent === 'user';
        const isWorkflowUserMessage = !isGeneralUserEcho && (
          normalizedAgent === 'user' ||
          (data.role && String(data.role).toLowerCase() === 'user') ||
          metadataSource?.source === 'workflow_user' ||
          Boolean(metadataSource?.input_request_id)
        );
        const toolMessageId = !isGeneralUserEcho && !isWorkflowUserMessage
          && metadataSource?.type === 'tool_call_agent_message'
          && typeof metadataSource.tool_call_id === 'string' && metadataSource.tool_call_id
          ? `${metadataSource.tool_call_id}-agent-message` : null;
        if (conversationMode === 'ask' && metadataSource?.source !== 'general_agent') {
          if (content.trim()) {
            const displayAsWorkflowUser = isWorkflowUserMessage;
            cacheWorkflowTranscriptMessage({
              id: toolMessageId || `text-${Date.now()}`,
              sender: displayAsWorkflowUser ? 'user' : 'agent',
              agentName: displayAsWorkflowUser ? 'You' : extractAgentName(data),
              content,
              isStreaming: false,
              isStructuredCapable: !!data.is_structured_capable,
              structuredOutput: data.structured_output || null,
              structuredSchema: data.structured_schema || null,
              isVisual: !!data.is_visual,
              isToolAgent: !!data.is_tool_agent,
              metadata: metadataSource,
              replayIndex,
              serverSequence,
            }, {
              chatId: data.chat_id || data.chatId || currentChatId || activeChatId || null,
              workflowName: metadataSource?.workflow_name || currentWorkflowName || activeWorkflowName || null,
            });
          }
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          return;
        }
        try {
          const wfCfg = workflowConfig?.getWorkflowConfig(currentWorkflowName);
          const startupMode = String(wfCfg?.startup_mode || '').trim().toLowerCase();
          const isSyntheticUserDrivenReplay = (
            isReplayEvent &&
            isWorkflowUserMessage &&
            startupMode === 'userdriven' &&
            String(content).trim() === '.' &&
            replayIndex === 0
          );
          if (isSyntheticUserDrivenReplay) {
            if (debugFlag('mozaiks.debug_pipeline')) {
            }
            return;
          }
        } catch {}
        if (isReplayEvent && conversationMode !== 'workflow' && metadataSource?.source !== 'general_agent') {
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          return;
        }
        if (isGeneralUserEcho) {
          const recent = [...messagesRef.current]
            .reverse()
            .find(message => message && !message.isThinking);
          if (recent && recent.sender === 'user') {
            const recentText = String(recent.content || '').trim();
            if (recentText && recentText === String(content).trim()) {
              return;
            }
          }
        }
        // Enhanced suppression for assistant parroting user input (including minor variation)
        try {
          if (content && !toolMessageId) {
            const msgs = messagesRef.current;
            if (msgs.length) {
              const lastUserIdx = [...msgs].reverse().findIndex(m => m && m.sender === 'user');
              if (lastUserIdx !== -1) {
                const actualIndex = msgs.length - 1 - lastUserIdx;
                const lastUser = msgs[actualIndex];
                if (lastUser) {
                  const normUser = String(lastUser.content||'').trim();
                  const normContent = String(content).trim();
                  // Simple fuzzy: treat as echo if one contains the other and length difference small
                  const shorter = normUser.length <= normContent.length ? normUser : normContent;
                  const longer = normUser.length > normContent.length ? normUser : normContent;
                  const lengthDiff = Math.abs(normUser.length - normContent.length);
                  const containsRel = longer.includes(shorter);
                  const smallDiff = lengthDiff <= 3; // allow small typos / spacing differences
                  const identical = normUser === normContent;
                  if (normUser && (identical || (containsRel && smallDiff))) {
                    return; // skip echo-like repetition
                  }
                }
              }
            }
          }
        } catch {}
        if (!content.trim()) return;
        if (workflowReplayPendingRef.current && conversationMode === 'workflow' && metadataSource?.source !== 'general_agent') {
          workflowReplayPendingRef.current = false;
        }
        const displayAsUser = isGeneralUserEcho || isWorkflowUserMessage;
        const agentName = displayAsUser ? 'You' : extractAgentName(data);
        const computedSender = displayAsUser ? 'user' : 'agent';
        if (!displayAsUser && !toolMessageId) {
          const normalizedContent = String(content || '').trim();
          const recent = messagesRef.current[messagesRef.current.length - 1];
          const recentContent = String(recent?.content || '').trim();
          const recentSource = recent?.metadata?.source || null;
          const currentSource = metadataSource?.source || null;
          if (
            normalizedContent
            && recent
            && recent.sender === 'agent'
            && recent.agentName === agentName
            && !recent.isThinking
            && !recent.__streaming
            && recentContent === normalizedContent
            && recentSource === currentSource
          ) {
            return;
          }
        }
        setMessagesWithLogging(prev => {
          // Remove any thinking messages when agent actually speaks
          const thinkingMessages = prev.filter(m => m.isThinking);
          if (thinkingMessages.length > 0) {
          }
          const filtered = prev.filter(m => !m.isThinking);
          const updated = [...filtered];
          if (toolMessageId) {
            const existingIndex = updated.findIndex(message => message.id === toolMessageId);
            if (existingIndex !== -1) {
              const existing = updated[existingIndex];
              updated[existingIndex] = {
                ...existing,
                content,
                metadata: { ...existing.metadata, ...metadataSource },
                replayIndex: replayIndex ?? existing.replayIndex ?? null,
                serverSequence: serverSequence ?? existing.serverSequence ?? null,
              };
              return updated;
            }
          }
          
          if (updated.length && !toolMessageId) {
            const last = updated[updated.length-1];
            if (last.__streaming && last.agentName === agentName) {
              last.isStreaming = false; delete last.__streaming; if(!last.content.endsWith(content)) last.content+=content; return updated;
            }
          }

          if (isReplayEvent && !toolMessageId) {
            const normalizedContent = String(content).trim();
            for (let i = updated.length - 1; i >= 0; i -= 1) {
              const candidate = updated[i];
              if (!candidate || candidate.sender !== computedSender || candidate.agentName !== agentName) {
                continue;
              }
              const candidateContent = String(candidate.content || '').trim();
              if (!candidateContent || candidateContent !== normalizedContent) {
                continue;
              }
              const candidateReplayIndex = Number.isFinite(candidate.replayIndex)
                ? Number(candidate.replayIndex)
                : null;
              if (replayIndex !== null && candidateReplayIndex !== null && candidateReplayIndex !== replayIndex) {
                continue;
              }
              updated[i] = {
                ...candidate,
                metadata: metadataSource,
                replayIndex: replayIndex ?? candidateReplayIndex,
                serverSequence: serverSequence ?? candidate.serverSequence ?? null,
              };
              return updated;
            }
          }
          
          // Capability + structured output payload (if any) from new unified dispatcher
          const isStructuredCapable = !!data.is_structured_capable;
          const structuredOutput = data.structured_output || null; // actual structured content (if produced)
          const structuredSchema = data.structured_schema || null; // schema describing structuredOutput
          const isVisual = !!data.is_visual;
          const isToolAgent = !!data.is_tool_agent;
          if (computedSender === 'agent' && !toolMessageId && shouldSuppressConsecutiveAssistantDuplicate(updated, {
            agentName,
            content,
            source: metadataSource?.source || null,
          })) {
            return updated;
          }
          updated.push({
            id: toolMessageId || `text-${Date.now()}`,
            sender: computedSender,
            agentName,
            content,
            isStreaming:false,
            isStructuredCapable,
            structuredOutput,
            structuredSchema,
            isVisual,
            isToolAgent,
            metadata: metadataSource,
            replayIndex,
            serverSequence,
          });
          if (debugFlag('mozaiks.debug_pipeline')) {
          }
          return updated;
        });
        if (metadataSource?.general_chat_id) {
          setGeneralChatSummary((prev) => ({
            chatId: metadataSource.general_chat_id,
            label: metadataSource.general_chat_label || prev?.label || 'Ask',
            lastUpdatedAt: Date.now(),
            lastSequence: metadataSource.general_chat_sequence || metadataSource.sequence || prev?.lastSequence,
          }));
        }
        
        // Badge notification: Set unseen chat badge if artifact drawer is covering chat
        if (isMobileView && mobileDrawerState === 'expanded') {
          setHasUnseenChat(true);
        }
        
        // Hide the one-time initialization spinner after the first successfully rendered chat.text
        if (showInitSpinner) {
          setShowInitSpinner(false);
        }
        // Auto-open artifact panel for visual outputs with display === 'artifact'
        try {
          const hasStructuredOutput = data.structured_output && Object.keys(data.structured_output).length > 0;
          const displayMode = data.display || data.display_type || data.mode || 
                              (data.structured_output && data.structured_output.display);
          
          // Only auto-open if explicitly marked as artifact display (not inline)
          if ((hasStructuredOutput || data.is_visual) && displayMode === 'artifact') {
            setLayoutMode && setLayoutMode('split');
            setIsSidePanelOpen && setIsSidePanelOpen(true);
          }
        } catch (e) {}
        return;
      }
      case 'tool_call': {
        if (data.component_type || (data.data && data.data.component_type)) {
          const envelope = data || {};
          const detail = envelope.data || {};
          const toolName = envelope.tool_name || detail.tool_name || detail.tool || 'UnknownTool';
          const componentType = envelope.component_type || detail.component_type || detail.component || toolName;
          const basePayload = detail.payload || envelope.payload || {};
          const payloadKeys = Object.keys(basePayload);
          const derivedDisplay = envelope.display || envelope.display_type || envelope.mode || detail.display || detail.display_type || detail.mode || basePayload.display || basePayload.mode || null;
          const toolCallId = envelope.tool_call_id || envelope.corr || detail.tool_call_id || detail.corr || null;
          const awaiting = envelope.awaiting_response !== undefined ? envelope.awaiting_response : detail.awaiting_response;
          const resolvedWorkflowName = envelope.workflow_name || detail.workflow_name || basePayload.workflow_name || currentWorkflowName;
          const interactionType = envelope.interaction_type || detail.interaction_type || basePayload.interaction_type || (awaiting ? 'ui_tool' : 'ui_surface');
          const sendResponse = (responseData) => {
            return submitToolCallResponse(responseData.tool_call_id, responseData.response, {
              baseUrl: api?.getHttpBaseUrl?.(), token: getAccessToken(),
            });
          };
          dynamicUIHandler.processUIEvent({
            type: 'tool_call',
            tool_name: toolName,
            tool_call_id: toolCallId || undefined,
            component_type: componentType,
            workflow_name: resolvedWorkflowName,
            display: derivedDisplay,
            response_available: envelope.response_available ?? detail.response_available,
            agent: envelope.agent || detail.agent || envelope.agent_name || detail.agent_name,
            agentName: envelope.agent || detail.agent || envelope.agent_name || detail.agent_name,
            payload: {
              ...basePayload,
              tool_name: toolName,
              component_type: componentType,
              workflow_name: resolvedWorkflowName,
              awaiting_response: awaiting,
              interaction_type: interactionType,
              ...(derivedDisplay ? { display: derivedDisplay } : {})
            }
          }, sendResponse);
          // Auto-open artifact panel ONLY for display === 'artifact'
          try {
            if (derivedDisplay === 'artifact') {
              setLayoutMode && setLayoutMode('split');
              setIsSidePanelOpen && setIsSidePanelOpen(true);
            }
          } catch (e) {}
        } else {
          const detail = data.data || {};
          const payload = detail.payload || data.payload || {};
          const interactionType = data.interaction_type || detail.interaction_type || payload.interaction_type;
          const agentMessage = typeof payload.agent_message === 'string' ? payload.agent_message.trim() : '';
          if (interactionType === 'auto_tool' && agentMessage) {
            const toolCallId = data.tool_call_id || data.corr || detail.tool_call_id || detail.corr;
            const agentName = data.agent || detail.agent || data.agent_name || detail.agent_name || payload.agent_name;
            const messageId = toolCallId ? `${toolCallId}-agent-message` : `tool-message-${Date.now()}`;
            setMessagesWithLogging(prev => prev.some(message => message.id === messageId) ? prev : [...prev, {
              id: messageId,
              sender: 'agent',
              agentName,
              content: agentMessage,
              isStreaming: false,
              metadata: { type: 'tool_call_agent_message', tool_call_id: toolCallId },
            }]);
          } else if (showSystemMessages) {
            setMessagesWithLogging(prev => [...prev, { id: data.tool_call_id || `tool-call-${Date.now()}`, sender:'system', agentName:'System', content:`🔧 Tool Call: ${data.tool_name}`, isStreaming:false }]);
          }
        }
        return;
      }
      // ── ui.* typed event contract (L2) ──────────────────────────────────
      case 'ui.render': {
        // Typed contract fields mirror UIRenderData from ui_events.py.
        const inner = data.data || {};
        const component  = inner.component || inner.component_type || '';
        const displayMode = inner.display_mode || inner.display || 'inline';
        const toolCallId  = inner.tool_call_id || null;
        const workflow    = inner.workflow || inner.workflow_name || currentWorkflowName;
        const agent       = inner.agent || inner.agent_name || null;
        const awaiting    = inner.awaiting_response !== false;
        const basePayload = inner.payload || {};
        const toolName    = inner.tool_name || component;
        const interactionType = inner.interaction_type || (awaiting ? 'ui_tool' : 'ui_surface');


        const sendResponse = (responseData) => {
          return submitToolCallResponse(responseData.tool_call_id, responseData.response, {
            baseUrl: api?.getHttpBaseUrl?.(), token: getAccessToken(),
          });
        };

        dynamicUIHandler.processUIEvent({
          type: 'ui.render',
          tool_name: toolName,
          component: component,
          component_type: component,
          tool_call_id: toolCallId || undefined,
          workflow: workflow,
          workflow_name: workflow,
          display: displayMode,
          display_mode: displayMode,
          awaiting_response: awaiting,
          response_available: inner.response_available,
          agent,
          agentName: agent,
          interaction_type: interactionType,
          payload: {
            ...basePayload,
            component_type: component,
            workflow_name: workflow,
            awaiting_response: awaiting,
            interaction_type: interactionType,
            display: displayMode,
          },
        }, sendResponse);

        try {
          if (displayMode === 'artifact') {
            setLayoutMode && setLayoutMode('split');
            setIsSidePanelOpen && setIsSidePanelOpen(true);
          }
        } catch (e) {}
        return;
      }

      case 'ui.update': {
        // Patch a live component's payload without re-mounting.
        const inner = data.data || {};
        const patchId = inner.tool_call_id || null;
        const patch   = inner.patch || {};
        if (patchId) {
          const applyPatch = msg => patchToolCallMessage(msg, patchId, patch);
          setMessagesWithLogging(prev => prev.map(applyPatch));
          setCurrentArtifactMessages(prev => prev.map(applyPatch));
        }
        return;
      }

      case 'tool_call_complete':
      case 'chat.tool_call_complete': {
        const envelope = data || {};
        const detail = envelope.data || {};
        const completedId = detail.tool_call_id || envelope.tool_call_id || null;
        const completedTool = detail.tool_name || envelope.tool_name || null;
        const status = detail.status || envelope.status || 'completed';
        

        if (completedId) {
          withdrawArtifactReview(completedId, false);
          // Mark matching tool-call messages complete so composer requests do not
          // remain pending after the user has already answered them.
          setMessagesWithLogging((prev) =>
            prev.map((msg) => {
              if (msg?.metadata?.toolCallId !== completedId) {
                return msg;
              }
              const displayMode =
                msg?.metadata?.display
                || msg?.toolCall?.display
                || msg?.toolCall?.payload?.display
                || msg?.toolCall?.payload?.mode
                || null;
              if (displayMode === 'inline') {
                return {
                  ...msg,
                  tool_call_completed: true,
                  tool_call_status: status,
                  tool_call_summary: `${completedTool || 'Tool'} completed`
                };
              }
              if (displayMode === 'composer' || msg?.metadata?.hideInTranscript) {
                return {
                  ...msg,
                  tool_call_completed: true,
                  tool_call_status: status,
                };
              }
              return msg;
            })
          );
        }
        return;
      }
      case 'ui.dismiss':
      case 'tool_call_dismiss':
      case 'chat.tool_call_dismiss': {
        dismissToolCall(data.data?.tool_call_id || data.tool_call_id || null);
        return;
      }
      case 'artifact.action.started': {
        const detail = data.data || {};
        const actionId = detail.action_id || data.action_id;
        const artifactId = detail.artifact_id || data.artifact_id;
        if (actionId) {
          setActionStatusMap((prev) => ({
            ...prev,
            [actionId]: {
              ...(prev[actionId] || {}),
              status: 'started',
              artifact_id: artifactId,
              tool: detail.tool || data.tool,
            }
          }));
        }
        return;
      }
      case 'artifact.action.completed': {
        const detail = data.data || {};
        const actionId = detail.action_id || data.action_id;
        const artifactId = detail.artifact_id || data.artifact_id;
        const result = detail.result || data.result || {};
        const artifactUpdate = detail.artifact_update || data.artifact_update || result?.artifact_update;
        if (actionId) {
          setActionStatusMap((prev) => ({
            ...prev,
            [actionId]: {
              ...(prev[actionId] || {}),
              status: 'completed',
              result,
            }
          }));
          optimisticSnapshotsRef.current.delete(actionId);
        }
        if (artifactUpdate) {
          applyArtifactUpdateForAction(artifactId, artifactUpdate);
        }
        return;
      }
      case 'artifact.action.failed': {
        const detail = data.data || {};
        const actionId = detail.action_id || data.action_id;
        const artifactId = detail.artifact_id || data.artifact_id;
        const error = detail.error || data.error || 'Action failed';
        const rollback = detail.rollback || data.rollback;
        if (actionId) {
          setActionStatusMap((prev) => ({
            ...prev,
            [actionId]: {
              ...(prev[actionId] || {}),
              status: 'failed',
              error,
            }
          }));
        }
        if (rollback && actionId) {
          const snapshot = optimisticSnapshotsRef.current.get(actionId);
          if (snapshot?.payload) {
            updateArtifactPayload(snapshot.artifactId || artifactId, () => snapshot.payload);
          }
          optimisticSnapshotsRef.current.delete(actionId);
        }
        return;
      }
      case 'tool_response': {
        if (data.interaction_type === 'auto_tool') {
          // Results may contain exception details or secrets. Show only a fixed
          // failure notice; run state and retry eligibility stay server-owned.
          if (data.success === false) {
            const invocationId = data.call_id || data.tool_call_id || data.corr || Date.now();
            const messageId = `auto-tool-failure-${data.tool_name || 'tool'}-${invocationId}`;
            setMessagesWithLogging(prev => prev.some(message => message.id === messageId) ? prev : [...prev, {
              id: messageId,
              sender: 'system', agentName: 'System', isStreaming: false,
              content: '⚠️ An automatic step couldn’t finish.',
            }]);
            return;
          }
          if (data.success) return;
        }
        if (showSystemMessages) {
          const responseContent = data.success ? `✅ Tool Response: ${data.content || 'Success'}` : `❌ Tool Failed: ${data.content || 'Error'}`;
          setMessagesWithLogging(prev => [...prev, { id: data.tool_call_id || `tool-response-${Date.now()}`, sender:'system', agentName:'System', content: responseContent, isStreaming:false }]);
        }
        return;
      }
      case 'usage_delta': {
        const usage = data.data && typeof data.data === 'object' ? data.data : data;
        const mode = conversationModeRef.current;
        const chatId = mode === 'ask' ? activeGeneralChatIdRef.current : currentChatIdRef.current;
        setChatStatusUsage(current => applyChatUsageDelta(current, { mode, chatId }, usage));
        return;
      }
      case 'workflow_batch_started': {
        const payload = data.data || {};
        const count = Number(data.count ?? payload.count ?? 0);
        const label = count > 0 ? `Running ${count} parallel workflow task${count === 1 ? '' : 's'}...` : 'Running parallel workflow tasks...';
        setMessagesWithLogging(prev => [...prev, {
          id: `system-batch-${Date.now()}`,
          sender: 'system',
          agentName: 'System',
          content: `⚙️ ${label}`,
          isStreaming: false,
          metadata: {
            event_type: 'workflow_batch_started',
            trigger_id: data.trigger_id || payload.trigger_id || null,
            count: count || null,
          },
        }]);
        return;
      }
      case 'workflow_child_completed': {
        if (!showSystemMessages) {
          return;
        }
        const payload = data.data || {};
        const idx = Number(data.child_index ?? payload.child_index ?? 0);
        const total = Number(data.child_total ?? payload.child_total ?? 0);
        const ok = data.success ?? payload.success;
        const status = String(data.status || payload.status || (ok ? 'completed' : 'failed'));
        const progressText = idx > 0 && total > 0 ? ` (${idx}/${total})` : '';
        const icon = ok ? '✅' : '⚠️';
        setMessagesWithLogging(prev => [...prev, {
          id: `system-child-${Date.now()}`,
          sender: 'system',
          agentName: 'System',
          content: `${icon} Parallel child${progressText}: ${status}`,
          isStreaming: false,
          metadata: {
            event_type: 'workflow_child_completed',
            child_chat_id: data.child_chat_id || payload.child_chat_id || null,
            trigger_id: data.trigger_id || payload.trigger_id || null,
          },
        }]);
        return;
      }
      case 'select_speaker': {
        // Speaker selection marks a new agent taking over - inject thinking state
        const nextAgentName = data.agent || data.agent_name || data.selected_speaker || 'Agent';
        
        
        // Add a temporary "thinking" message that will be removed when next agent speaks
        setMessagesWithLogging(prev => {
          // Remove any existing thinking messages first
          const existingThinking = prev.filter(m => m.isThinking);
          if (existingThinking.length > 0) {
          }
          
          const filtered = prev.filter(m => !m.isThinking);
          return [
            ...filtered,
            {
              id: `thinking-${Date.now()}`,
              sender: 'agent',
              agentName: nextAgentName,
              content: '', // Empty content - will show thinking indicator
              isThinking: true,
              timestamp: Date.now()
            }
          ];
        });
        
        return;
      }
      case 'tool_progress':
        // Transient stages are rendered only by the shared status bar.
        return;
      case 'deployment_started': {
        const payload = data.data || {};
        const message = payload.message || 'Starting deployment to GitHub...';
        if (showSystemMessages) {
          setMessagesWithLogging(prev => [...prev, {
            id: `deploy-start-${Date.now()}`,
            sender: 'system',
            agentName: 'System',
            content: `🚀 ${message}`,
            isStreaming: false,
            metadata: { event_type: 'deployment', status: 'started', job_id: payload.job_id || payload.jobId || null }
          }]);
        }
        return;
      }
      case 'deployment_progress': {
        const payload = data.data || {};
        const jobId = payload.job_id || payload.jobId || null;
        const statusText = payload.status || payload.message || 'Deployment in progress...';
        if (!showSystemMessages) {
          return;
        }
        setMessagesWithLogging(prev => {
          const updated = [...prev];
          if (jobId) {
            for (let i = updated.length - 1; i >= 0; i--) {
              const m = updated[i];
              if (m.metadata && m.metadata.event_type === 'deployment' && m.metadata.job_id === jobId) {
                m.content = `⏳ ${statusText}`;
                m.metadata.status = 'progress';
                return updated;
              }
            }
          }
          updated.push({
            id: `deploy-progress-${Date.now()}`,
            sender: 'system',
            agentName: 'System',
            content: `⏳ ${statusText}`,
            isStreaming: false,
            metadata: { event_type: 'deployment', status: 'progress', job_id: jobId }
          });
          return updated;
        });
        return;
      }
      case 'deployment_completed': {
        const payload = data.data || {};
        const repoUrl = payload.repo_url || payload.repoUrl;
        const message = payload.message || 'Deployment completed.';
        if (showSystemMessages) {
          setMessagesWithLogging(prev => [...prev, {
            id: `deploy-done-${Date.now()}`,
            sender: 'system',
            agentName: 'System',
            content: repoUrl ? `✅ ${message} Repo: ${repoUrl}` : `✅ ${message}`,
            isStreaming: false,
            metadata: { event_type: 'deployment', status: 'completed', job_id: payload.job_id || payload.jobId || null, repo_url: repoUrl || null }
          }]);
        }
        return;
      }
      case 'deployment_failed': {
        const payload = data.data || {};
        const message = payload.message || payload.error || 'Deployment failed.';
        if (showSystemMessages) {
          setMessagesWithLogging(prev => [...prev, {
            id: `deploy-fail-${Date.now()}`,
            sender: 'system',
            agentName: 'System',
            content: `❌ ${message}`,
            isStreaming: false,
            metadata: { event_type: 'deployment', status: 'failed', job_id: payload.job_id || payload.jobId || null }
          }]);
        }
        return;
      }
      case 'input_timeout': {
        setMessagesWithLogging(prev => [...prev, { id:`timeout-${Date.now()}`, sender:'system', agentName:'System', content:`⏱️ Input request timed out.`, isStreaming:false }]);
        return;
      }
      case 'awaiting_reply': {
        const payload = data.data || {};
        setLoading(false);
        setMessagesWithLogging(prev => (
          prev.some(m => m?.isThinking) ? prev.filter(m => !m?.isThinking) : prev
        ));
        setPendingWorkflowReply({
          agent: payload.source_agent || payload.agent || 'Agent',
          prompt: payload.prompt || '',
          reason: payload.reason || 'awaiting_user_reply',
        });
        return;
      }
      case 'run_complete': {
        
        // Extract completion metadata
        const reason = data.reason || data.data?.reason || 'finished';
        const status = data.status ?? data.data?.status ?? 1;
        const normalizedStatus = String(status).trim().toLowerCase();
        const isFailureCompletion = isFailedWorkflowSession(status) || ['failed', 'failure', 'error', 'errored'].includes(normalizedStatus);
        if (isFailureCompletion) {
          const errorMessage = data.error || data.data?.error || data.message || data.data?.message || `Workflow failed (${reason})`;
          setLoading(false);
          setPendingWorkflowReply(null);
          // Reuse persisted metadata; a run event alone is not session authority.
          void hydrateServerArtifactForChat({
            chatId: data.chat_id || data.data?.chat_id || currentChatId,
            workflowName: data.workflow || data.data?.workflow || currentWorkflowName,
            force: true, reason: 'workflow_failed',
          });
          setMessagesWithLogging(prev => [...prev.filter(m => !m?.isThinking), {
            id:`run-failed-${Date.now()}`,
            sender:'system',
            agentName:'System',
            content:`⚠️ ${errorMessage}`,
            isStreaming:false,
            metadata: { event_type: 'workflow_failure' }
          }]);
          return;
        }
        const isTerminalCompletion = (
          status === 1 ||
          normalizedStatus === '1' ||
          ['completed', 'complete', 'success', 'succeeded', 'done', 'ok'].includes(normalizedStatus)
        );
        if (!isTerminalCompletion) {
          setLoading(false);
          setMessagesWithLogging(prev => (
            prev.some(m => m?.isThinking) ? prev.filter(m => !m?.isThinking) : prev
          ));
          setPendingWorkflowReply(prev => prev || {
            agent: data.agent || data.data?.agent || 'Agent',
            prompt: data.prompt || data.data?.prompt || '',
            reason,
          });
          return;
        }
        setLoading(false);
        setPendingWorkflowReply(null);
        setMessagesWithLogging(prev => (
          prev.some(m => m?.isThinking) ? prev.filter(m => !m?.isThinking) : prev
        ));
        // Only show completion overlay when no server-fired transition is already pending.
        // pendingTransitionIdRef gives synchronous access to avoid the race where
        // transition_requested and run_complete arrive in quick succession.
        //
        // human_in_the_loop workflows must NOT auto-complete from run_complete:
        // each user message starts a new AG2 network run which terminates cleanly
        // after the agent speaks and routes back to the user (RevertToUserTarget).
        // That run terminating with status "completed" does not mean the workflow is
        // done — the user must still continue the conversation. These workflows use
        // explicit transition_requested events (or a server-emitted workflow_complete
        // transition) when they are truly finished.
        const activeWorkflow = currentWorkflowNameRef.current || currentWorkflowName;
        const isHumanInTheLoop = workflowConfig?.getWorkflowConfig
          ? Boolean(workflowConfig.getWorkflowConfig(activeWorkflow)?.human_in_the_loop)
          : false;
        // run_complete and context_switched race. When the switch wins, this
        // completion describes the previous journey step, and announcing it
        // would block the step already running underneath.
        const completedChatId = String(data.chat_id || data.data?.chat_id || '').trim();
        const activeChatIdNow = String(currentChatIdRef.current || '').trim();
        const isCompletionForAbandonedChat = Boolean(
          completedChatId && activeChatIdNow && completedChatId !== activeChatIdNow,
        );
        const isRevisionHandoff = Boolean(revisionHandoffRef.current
          && revisionHandoffRef.current.chatId === (completedChatId || activeChatIdNow));
        if (!pendingTransitionIdRef.current && !isHumanInTheLoop && !isCompletionForAbandonedChat && !isRevisionHandoff) {
          const duration = data.duration_sec || data.data?.duration_sec;
          const tokensUsed = data.total_tokens || data.data?.total_tokens;
          // Only carry a summary when a field actually has a value. An object
          // of nulls is still truthy and renders an empty "Run Summary" panel.
          const summary = {};
          if (duration) summary.duration = `${Math.round(duration)}s`;
          if (tokensUsed) summary.tokensUsed = tokensUsed.toLocaleString();
          setPendingTransitionContext({
            workflowName: activeWorkflow,
            ...(Object.keys(summary).length ? { summary } : {}),
          });
          setPendingTransitionId('workflow_complete');
        }
        return;
      }
      case 'revision_requested': {
        // Emitted by AppReview's submit_revision_request tool when the user
        // requests changes. Route into the refinement control plane and switch
        // the active chat session to the new workflow in-place.
        const detail = data.data || data;
        const revisionText = detail.refinement_request || '';
        const artifactKind = detail.artifact_kind || 'app_bundle';
        const artifactKey = detail.artifact_key || artifactKind;
        const artifactVersionId = detail.artifact_version_id || null;
        const sourceSurface = detail.source_surface || 'app_review';
        const requestExtra = (
          detail.extra && typeof detail.extra === 'object' && !Array.isArray(detail.extra)
        ) ? detail.extra : {};
        const buildRegistryId = detail.build_registry_id || requestExtra.build_registry_id || null;
        if (!revisionText) return;
        const resolvedAppId = (
          appId ||
          user?.app_id ||
          config?.chat?.defaultAppId ||
          config?.appId ||
          config?.app_id ||
          'default'
        );
        const resolvedUserId = user?.id || user?.user_id || user?.email || null;
        const submittedModel = submittedRefinementModelRef.current;
        const selectedModel = submittedModel?.chatId === currentChatId
          ? submittedModel.model
          : refinementModelRef.current;
        submittedRefinementModelRef.current = null;
        const refinementRequest = {
          raw_user_request: revisionText,
          artifact_kind: artifactKind,
          artifact_key: artifactKey,
          source_surface: sourceSurface,
          ...(selectedModel ? { refinement_model: selectedModel } : {}),
        };
        if (artifactVersionId) {
          refinementRequest.artifact_version_id = artifactVersionId;
        }
        if (Object.keys(requestExtra).length > 0) {
          refinementRequest.extra = requestExtra;
        }
        const triggerPayload = {
          refinement_request: refinementRequest,
          coding_request: {},
        };
        const sourceChatId = currentChatId;
        const sourceArtifact = findRevisionArtifact(buildRegistryId, artifactKind, artifactVersionId);
        const sourceToolCallId = sourceArtifact?.tool_call_id;
        const isCurrentRevision = () => currentChatIdRef.current === sourceChatId;
        revisionHandoffRef.current = { chatId: sourceChatId };
        if (pendingTransitionIdRef.current === 'workflow_complete') {
          setPendingTransitionId(null);
          setPendingTransitionContext({});
        }
        if (sourceToolCallId) {
          dynamicUIHandler.processUIEvent({
            type: 'ui.update', tool_call_id: sourceToolCallId,
            patch: { refinement_pending: true, refinement_error: null },
          });
        }
        return authFetch('/api/workflows/trigger', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            trigger_source: 'refinement',
            app_id: resolvedAppId,
            user_id: resolvedUserId,
            source_chat_id: currentChatId,
            ...(buildRegistryId ? { build_registry_id: buildRegistryId } : {}),
            trigger_payload: triggerPayload,
          }),
        }, { auth })
          .then(async (res) => {
            if (!res.ok) {
              const errorBody = await res.json().catch(() => null);
              const detail = typeof errorBody?.detail === 'string' ? errorBody.detail.trim() : '';
              throw new Error(detail || 'The revision could not be started. Please retry from the app review.');
            }
            const triggerData = await res.json();
            if (!isCurrentRevision()) return;
            if (['coding_worker', 'surface_regeneration'].includes(triggerData.execution_mode)) {
              await adoptInlineRefinement(triggerData, { artifactVersionId, artifactKind, artifactKey,
                buildRegistryId, sourceChatId, resolvedAppId, sourceArtifact });
              return;
            }
            if (triggerData.execution_mode === 'workflow' && triggerData.chat_id && triggerData.workflow_id) {
              setCurrentChatId(triggerData.chat_id);
              setActiveChatId(triggerData.chat_id);
              setCurrentWorkflowName(triggerData.workflow_id);
              setActiveWorkflowName(triggerData.workflow_id);
              rememberWorkflowChatSession(triggerData.chat_id, triggerData.workflow_id);
              setConversationMode('workflow');
              setWorkflowCompleted(false);
              setPendingHarnessDecision(null);
              setPendingHarnessDecisionError(null);
              return;
            }
            if (triggerData.execution_mode === 'harness_decision') {
              const nextDecision = buildPendingHarnessDecision(
                triggerData.harness_decision,
                {
                  trigger_source: triggerData.trigger_source || 'refinement',
                  requested_workflow_id: null,
                  recommended_workflow_id: triggerData.workflow_id || null,
                  build_registry_id: buildRegistryId,
                  change_request_id: triggerData.change_request_id,
                  revision_id: triggerData.revision_id,
                  journey_id: triggerData.journey_id || null,
                  context_variables: {},
                  trigger_payload: triggerPayload,
                  metadata: { source_chat_id: sourceChatId },
                },
              );
              setPendingHarnessDecision(nextDecision);
              setPendingHarnessDecisionError(
                nextDecision ? null : 'Refinement requires a decision, but the decision payload was incomplete.'
              );
              setLoading(false);
              setPendingWorkflowReply(null);
            }
          })
          .catch((err) => {
            if (!isCurrentRevision()) return;
            console.error('❌ [ChatPage] revision trigger error:', err);
            if (sourceToolCallId) dynamicUIHandler.processUIEvent({
              type: 'ui.update', tool_call_id: sourceToolCallId,
              patch: { refinement_pending: false, refinement_error: err.message || 'The revision could not be started.' },
            });
            setLoading(false);
            setPendingWorkflowReply(null);
            setMessagesWithLogging(prev => [...prev, {
              id: `revision-error-${Date.now()}`, sender: 'system', agentName: 'System', isStreaming: false,
              content: err.message || 'The revision could not be started. Please retry from the app review.',
            }]);
          })
          .finally(() => {
            if (isCurrentRevision() && sourceToolCallId) {
              dynamicUIHandler.processUIEvent({
                type: 'ui.update', tool_call_id: sourceToolCallId,
                patch: { refinement_pending: false },
              });
            }
          });
      }
      case 'error': {
        const errorMsg = data.message || data.data?.message || 'Unknown error';
        const errorCode = data.error_code || data.data?.error_code;
        const errorChatId = data.data?.chat_id || data.chat_id;
        if (errorChatId && currentChatId && errorChatId !== currentChatId) return;
        if (errorCode === 'GENERAL_CHAT_CREATE_FAILED' && savedAskRef.current?.pendingNew) {
          savedAskRef.current.pendingNew = null;
          setConnectionStatus('error');
          wsRef.current?.close();
        }
        const messageId = data.data?.client_message_id || data.client_message_id;
        const state = data.data?.delivery_state || data.delivery_state;
        if (['CHAT_BUSY', 'CHAT_LOCK_BUSY', 'CHAT_LOCK_UNAVAILABLE'].includes(errorCode)) {
          if (messageId && (!state || state === 'refused')) {
            // A different worker's eventual pause may never reach this socket.
            if (handleAdmission(false, data)) setLoading(errorCode === 'CHAT_BUSY');
            return;
          }
        }
        if (['refused', 'accepted', 'unknown'].includes(state) || (messageId && errorCode === 'WORKFLOW_MODEL_UNAVAILABLE')) {
          if (!settleFailure(state || 'refused', data)) return;
          if (state === 'accepted') confirmWorkflowMessage(messageId);
          setLoading(false);
          setPendingWorkflowReply(null);
          setMessagesWithLogging(rows => rows.filter(row => !row.isThinking));
          setChatStatusProgress(current => applyChatProgressEvent(current, {
            mode: 'workflow', chatId: currentChatId, workflowName: currentWorkflowName,
          }, data));
        }
        // Create a stable ID based on error content to prevent duplicates
        const errorId = `${errorCode || 'error'}-${errorMsg.slice(0, 50)}`;
        
        // Prevent duplicate errors (React StrictMode or event replay)
        if (lastErrorIdRef.current === errorId) {
          return;
        }
        lastErrorIdRef.current = errorId;
        
        setMessagesWithLogging(prev => [...prev, { id:`err-${Date.now()}`, sender:'system', agentName:'System', content:`❌ Error: ${errorMsg}`, isStreaming:false }]);
        return;
      }
      case 'input_ack': {
        const messageId = data.data?.client_message_id || data.client_message_id;
        if (messageId) {
          if (!handleAdmission(true, data)) return;
          confirmWorkflowMessage(messageId);
        }
        setPendingWorkflowReply(null);
        return;
      }
      case 'resume_boundary':
        if (workflowReplayPendingRef.current) {
          workflowReplayPendingRef.current = false;
          const payload = data.data || {};
          const replayedCount = Number(payload.replayed_messages ?? payload.replayed_events ?? 0);
          if (replayedCount <= 0 && messagesRef.current.length === 0) {
            const cachedWorkflow = sanitizeVisibleWorkflowMessages(workflowMessagesSharedRef.current || []);
            if (cachedWorkflow.length > 0) {
              setMessagesWithLogging(cachedWorkflow);
            }
          }
        }
        if (showSystemMessages) {
          // Replay boundary marker for debug visibility
          setMessagesWithLogging(prev => [...prev, { id:`resume-${Date.now()}`, sender:'system', agentName:'System', content:`🔄 Session replay complete. Live events resumed.`, isStreaming:false }]);
        }
        return;
      default:
        return;
    }
  }, [dismissToolCall, withdrawArtifactReview, confirmWorkflowMessage, handleAdmission, settleFailure, adoptJourneyChat, adoptInlineRefinement, findRevisionArtifact, activeChatId, activeWorkflowName, appId, auth, config, user, currentChatId, currentWorkflowName, rememberWorkflowChatSession, resolveKnownWorkflowName, sanitizeVisibleWorkflowMessages, setMessagesWithLogging, setWorkflowMessages, persistWorkflowTranscriptSnapshot, cacheWorkflowTranscriptMessage, extractAgentName, isSidePanelOpen, showInitSpinner, setLayoutMode, isMobileView, mobileDrawerState, setConversationMode, setActiveGeneralChatId, setGeneralChatSummary, hydrateGeneralTranscript, refreshGeneralSessions, setActiveChatId, setActiveWorkflowName, setCurrentChatId, setCurrentWorkflowName, applyArtifactUpdateForAction, updateArtifactPayload, applySessionStatePendingHarnessDecision, applySessionStatePendingTransition, buildPendingHarnessDecision, cacheServerLastArtifact, handleMissingBackendArtifact, urlWorkflowName, observeSessionMeta, hydrateServerArtifactForChat]);
  useEffect(() => {
    handleIncomingRef.current = handleIncoming;
  }, [handleIncoming]);

  // Debug: Log spinner state changes
  useEffect(() => {
  }, [showInitSpinner]);

  // Failsafe: never leave the one-time init spinner on indefinitely.
  useEffect(() => {
    if (!showInitSpinner || initSpinnerHiddenOnceRef.current) return undefined;

    const timer = setTimeout(() => {
      if (!initSpinnerHiddenOnceRef.current) {
        initSpinnerHiddenOnceRef.current = true;
        setShowInitSpinner(false);
      }
    }, 4000);

    return () => clearTimeout(timer);
  }, [showInitSpinner]);

  // Workflow configuration & resume bootstrap (no direct startChat here; handled by preflight existence effect)
  useEffect(() => {
    if (!api) return;

    // Hard requirement: app_id must be set via route/query/env (no implicit fallback)
    if (!currentAppId) {
      console.error(
        "❌ Missing app_id. Provide it via URL (/chat/<app_id>), query (?appId=...), or REACT_APP_DEFAULT_APP_ID."
      );
      setConnectionStatus('error');
      setLoading(false);
      // Allow retry once the user fixes config (don’t lock the flags)
      setConnectionInitialized(false);
      connectionInProgressRef.current = false;
      return;
    }
    // Fetch workflow configs first; only signal ready once the registry is populated.
    // This prevents connectWithCorrectTransport from firing against an empty registry.
    void workflowConfig.fetchWorkflowConfigs();
    // Keep the routed session active across catalog recovery. Clearing a matching
    // ID would tear down its live socket as the saved transcript starts to replay.
    if (savedAskRef.current) return;
    if (queryFreshStart || (queryChatId && !currentChatId)) {
      setActiveChatId(active => !queryFreshStart && active === queryChatId ? active : null);
    }

    if (queryMode !== 'ask' && !queryForceAsk && !currentChatId && !queryChatId && !queryFreshStart) {
      const exactStoredWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName());
      const exactActiveWorkflow = workflowConfig.resolveKnownWorkflowName(activeWorkflowName);
      const exactCurrentWorkflow = workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
      const exactUrlWorkflow = workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
      const storedWorkflowName =
        exactCurrentWorkflow
        || exactUrlWorkflow
        || exactActiveWorkflow
        || exactStoredWorkflow
        || resolveKnownWorkflowName(currentWorkflowName)
        || resolveKnownWorkflowName(urlWorkflowName)
        || resolveKnownWorkflowName(activeWorkflowName)
        || resolveKnownWorkflowName(getStoredActiveWorkflowName());
      const scopedStored = storedWorkflowName
        ? getStoredWorkflowChatId({
            appId: currentAppId,
            userId: currentUserId,
            workflowName: storedWorkflowName,
          })
        : null;
      const stored = scopedStored || getStoredActiveChatId();
      if (stored) {
        setCurrentChatId(stored);
        const seedStored = getStoredChatCacheSeed(stored);
        if (seedStored !== null) {
          setCacheSeed(seedStored);
        }
      }
    }
  }, [
    activeWorkflowName,
    api,
    currentAppId,
    currentChatId,
    currentUserId,
    currentWorkflowName,
    queryChatId,
    queryFreshStart,
    queryForceAsk,
    queryMode,
    resolveKnownWorkflowName,
    setActiveChatId,
    urlWorkflowName,
    workflowConfig,
  ]);

  // Preflight chat existence + scoped workflow resume.
  useEffect(() => {
    if (!api) return;
    if (!workflowConfigLoaded) return;
    if (currentChatId || currentChatIdRef.current) return;
    if (savedAskRef.current) return;
    if (queryDeferStart) {
      setLoading(false);
      pendingStartRef.current = false;
      return;
    }
    if (pendingStartRef.current) return;

    pendingStartRef.current = true;
    (async () => {
      try {
        const askCarrierMode = queryMode === 'ask' || queryForceAsk || (!queryMode && conversationMode === 'ask');
        const exactStoredWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName());
        const exactActiveWorkflow = workflowConfig.resolveKnownWorkflowName(activeWorkflowName);
        const exactCurrentWorkflow = workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
        const exactUrlWorkflow = workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
        const preferredWorkflowCandidates = buildWorkflowResolutionCandidates({
          workflowConfig,
          candidates: [
            ...(queryChatId
              ? [exactStoredWorkflow, exactActiveWorkflow, exactCurrentWorkflow, exactUrlWorkflow]
              : [exactCurrentWorkflow, exactUrlWorkflow, exactActiveWorkflow, exactStoredWorkflow]),
            resolveKnownWorkflowName(currentWorkflowName),
            resolveKnownWorkflowName(urlWorkflowName),
            resolveKnownWorkflowName(activeWorkflowName),
            resolveKnownWorkflowName(getStoredActiveWorkflowName()),
          ],
          includeAvailable: Boolean(queryChatId),
        });
        const startWorkflowName = preferredWorkflowCandidates[0];
        if (!startWorkflowName) {
          console.warn('⚠️ [INIT] No runnable workflow resolved; skipping startChat');
          return;
        }

        const scopedStoredChatId = !queryFreshStart && !askCarrierMode
          ? getStoredWorkflowChatId({
              appId: currentAppId,
              userId: currentUserId,
              workflowName: startWorkflowName,
            })
          : null;
        const candidateWorkflowChatIds = queryFreshStart
          ? []
          : [
              queryChatId,
              scopedStoredChatId,
              activeChatId,
              getStoredActiveChatId(),
            ].filter((candidate, index, all) => candidate && all.indexOf(candidate) === index);

        const markCandidateStale = (candidateChatId, workflowNamesToClear = [startWorkflowName]) => {
          clearStoredArtifactState(candidateChatId);
          clearStoredChatCacheSeed(candidateChatId);
          if (getStoredActiveChatId() === candidateChatId) {
            setStoredActiveChatId(null);
          }
          const clearWorkflows = buildWorkflowResolutionCandidates({
            workflowConfig,
            candidates: workflowNamesToClear,
          });
          for (const workflowNameToClear of clearWorkflows) {
            clearStoredWorkflowChatId({
              appId: currentAppId,
              userId: currentUserId,
              workflowName: workflowNameToClear,
            });
          }
          if (candidateChatId === queryChatId) {
            consumeNavigationQueryParams(['chat_id']);
          }
        };

        for (const candidateChatId of candidateWorkflowChatIds) {
          const candidateWorkflowCandidates = buildWorkflowResolutionCandidates({
            workflowConfig,
            candidates: [
              ...preferredWorkflowCandidates,
              startWorkflowName,
            ],
            includeAvailable: candidateChatId === queryChatId,
          });
          const resolution = await resolveWorkflowForChat({
            api,
            appId: currentAppId,
            chatId: candidateChatId,
            workflowCandidates: candidateWorkflowCandidates,
          });
          if (linkedAskChat) {
            if (navigationChatIdRef.current !== candidateChatId || currentChatIdRef.current
              || reviewOwnerRef.current.app_id !== currentAppId || reviewOwnerRef.current.user_id !== currentUserId) return;
            // A linked Ask session must never substitute another chat on lookup failure.
            if (!resolution.workflowName || resolution.validationIncomplete) {
              setConnectionStatus('error');
              setLoading(false);
              return;
            }
          }
          let resolvedCandidateWorkflow = resolution.workflowName;
          let candidateExists = Boolean(resolvedCandidateWorkflow);

          if (resolution.validationIncomplete) {
            if (resolution.error) {
              console.warn('⚠️ [EXISTS] Could not validate workflow chat candidate; attempting resume:', resolution.error);
            }
            resolvedCandidateWorkflow = candidateWorkflowCandidates[0] || startWorkflowName;
            candidateExists = null;
          }

          if (!resolvedCandidateWorkflow) {
            if (resolution.sawMissingWorkflow) {
              markCandidateStale(candidateChatId, candidateWorkflowCandidates);
            }
            continue;
          }

          setCurrentChatId(candidateChatId);
          setChatExists(candidateExists === true ? true : null);

          if (askCarrierMode) {
            if (linkedAskChat) {
              validatedChatIdRef.current = candidateChatId;
              setActiveChatId(candidateChatId);
            }
            setCurrentWorkflowName(resolvedCandidateWorkflow);
            setConversationMode('ask');
            setConnectionInitialized(false);
            connectionInProgressRef.current = false;
            return;
          }

          setActiveChatId(candidateChatId);
          setActiveWorkflowName(resolvedCandidateWorkflow);
          setCurrentWorkflowName(resolvedCandidateWorkflow);
          setChatMinimized(false);
          rememberWorkflowChatSession(candidateChatId, resolvedCandidateWorkflow);

          const nextParams = new URLSearchParams(location.search || '');
          nextParams.delete('context');
          nextParams.delete('new');
          nextParams.delete('fresh');
          nextParams.delete('force_new');
          nextParams.set('workflow', resolvedCandidateWorkflow);
          nextParams.set('chat_id', candidateChatId);
          nextParams.set('mode', 'workflow');
          const nextSearch = nextParams.toString();
          navigate(location.pathname + (nextSearch ? `?${nextSearch}` : ''), { replace: true });
          return;
        }

        const triggerMeta = {
          trigger_source: queryTriggerSource,
          ...(queryActionId ? { action_id: queryActionId } : {}),
          ...(queryChangeClass ? { change_class: queryChangeClass } : {}),
          ...(queryArtifactVersionId ? { artifact_version_id: queryArtifactVersionId } : {}),
        };
        const sessionOptions = {
          ...(askCarrierMode ? { transportPurpose: 'ask_carrier' } : {}),
          ...(queryFreshStart ? { forceNew: true } : {}),
        };
        const result = await api.startChat(
          currentAppId,
          startWorkflowName,
          currentUserId,
          {},
          queryContext,
          triggerMeta,
          Object.keys(sessionOptions).length > 0 ? sessionOptions : null,
        );
        if (result && (result.chat_id || result.id)) {
          const newId = result.chat_id || result.id;
          const reused = !!result.reused;
          const resolvedWorkflowName = result.workflow_name || startWorkflowName;
          setCurrentChatId(newId);
          setChatExists(reused);

          if (askCarrierMode) {
            setCurrentWorkflowName(resolvedWorkflowName);
            setConversationMode('ask');
            setConnectionInitialized(false);
            connectionInProgressRef.current = false;
            if (!reused) {
              clearStoredArtifactState(newId);
            }
            return;
          }

          const nextParams = new URLSearchParams(location.search || '');
          nextParams.delete('context');
          nextParams.delete('new');
          nextParams.delete('fresh');
          nextParams.delete('force_new');
          nextParams.set('workflow', resolvedWorkflowName);
          nextParams.set('chat_id', newId);
          nextParams.set('mode', 'workflow');
          const nextSearch = nextParams.toString();
          navigate(location.pathname + (nextSearch ? `?${nextSearch}` : ''), { replace: true });

          setActiveChatId(newId);
          setActiveWorkflowName(resolvedWorkflowName);
          setCurrentWorkflowName(resolvedWorkflowName);
          setChatMinimized(false);
          rememberWorkflowChatSession(newId, resolvedWorkflowName);
          if (!reused) {
            clearStoredArtifactState(newId);
          }
        }
      } catch (e) {
        console.error('❌ [INIT] Failed to initialize chat:', e);
      } finally {
        pendingStartRef.current = false;
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeWorkflowName, api, workflowConfigLoaded, currentChatId, currentWorkflowName, currentAppId, currentUserId, activeChatId, linkedAskChat, connectionRetryNonce, queryChatId, queryDeferStart, queryForceAsk, queryFreshStart, queryMode, conversationMode, resolveKnownWorkflowName, consumeNavigationQueryParams, rememberWorkflowChatSession, urlWorkflowName, workflowConfig]);

  // Ensure resumed workflow chats always keep a canonical URL session context.
  // This prevents ambiguous reconnect behavior when the page was loaded with only ?workflow=...
  // and currentChatId came from storage or metadata.
  useEffect(() => {
    if (queryFreshStart || chatNavigationPending) {
      return;
    }
    const canonicalChatId = currentChatId || activeChatId;
    if (!canonicalChatId) {
      return;
    }
    if (conversationMode !== 'workflow') {
      return;
    }

    if (validatedChatIdRef.current !== canonicalChatId) {
      return;
    }

    const workflowForUrl =
      workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
      || workflowConfig.resolveKnownWorkflowName(urlWorkflowName)
      || workflowConfig.getDefaultWorkflow();
    if (!workflowForUrl) {
      return;
    }
    rememberWorkflowChatSession(canonicalChatId, workflowForUrl);
    replaceWorkflowRoute(canonicalChatId, workflowForUrl);
  }, [
    activeChatId,
    chatNavigationPending,
    conversationMode,
    currentChatId,
    currentWorkflowName,
    replaceWorkflowRoute,
    queryFreshStart,
    rememberWorkflowChatSession,
    resolveKnownWorkflowName,
    urlWorkflowName,
    workflowConfig,
  ]);

  // Guard against stale chat IDs restored from local storage (e.g. after cleanse).
  // If the chat does not exist anymore, clear it so preflight can create a new one.
  useEffect(() => {
    if (!api) return;
    if (!workflowConfigLoaded) return;
    if (!currentAppId) return;
    if (!currentChatId) return;
    if (validatingChatIdRef.current) return;
    if (savedAskRef.current?.carrier === currentChatId) return;
    if (validatedChatIdRef.current === currentChatId) return;

    validatingChatIdRef.current = true;
    (async () => {
      try {
        const storedWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName());
        const activeResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(activeWorkflowName);
        const currentResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
        const urlResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
        const workflowCandidates = buildWorkflowResolutionCandidates({
          workflowConfig,
          candidates: [
            storedWorkflow,
            activeResolvedWorkflow,
            currentResolvedWorkflow,
            urlResolvedWorkflow,
            workflowConfig.getDefaultWorkflow(),
            'GreenRoom',
          ],
          includeAvailable: true,
        });
        const resolution = await resolveWorkflowForChat({
          api,
          appId: currentAppId,
          chatId: currentChatId,
          workflowCandidates,
        });

        if (currentChatIdRef.current !== currentChatId) return;
        if (resolution.validationIncomplete) {
          validatedChatIdRef.current = currentChatId;
          return;
        }

        const resolvedWorkflowForChat = resolution.workflowName;

        if (resolvedWorkflowForChat) {
          if (resolvedWorkflowForChat !== currentWorkflowName) {
            currentWorkflowNameRef.current = resolvedWorkflowForChat;
            setCurrentWorkflowName(resolvedWorkflowForChat);
          }
          if (resolvedWorkflowForChat !== activeWorkflowName) {
            setActiveWorkflowName(resolvedWorkflowForChat);
          }
          rememberWorkflowChatSession(currentChatId, resolvedWorkflowForChat);
          validatedChatIdRef.current = currentChatId;
          return;
        }

        if (resolution.sawMissingWorkflow) {
          console.warn('🧹 [CHAT_GUARD] Stale chat id detected; resetting:', currentChatId);
          try {
            const activeWs = wsRef.current;
            if (activeWs && typeof activeWs.close === 'function') {
              activeWs.close();
            }
          } catch {}

          clearStoredArtifactState(currentChatId);
          clearStoredChatCacheSeed(currentChatId);
          setStoredActiveChatId(null);
          for (const workflowForCheck of workflowCandidates) {
            clearStoredWorkflowChatId({
              appId: currentAppId,
              userId: currentUserId,
              workflowName: workflowForCheck,
            });
          }
          validatedChatIdRef.current = null;
          setActiveChatId(null);
          setMessagesWithLogging([]);
          setCurrentChatId(null);
          return;
        }

        validatedChatIdRef.current = currentChatId;
      } catch (err) {
        if (currentChatIdRef.current !== currentChatId) return;
        console.warn('⚠️ [CHAT_GUARD] Chat existence validation failed, keeping current chat id:', err);
        validatedChatIdRef.current = currentChatId;
      } finally {
        validatingChatIdRef.current = false;
      }
    })();
  }, [
    api,
    workflowConfigLoaded,
    currentAppId,
    currentChatId,
    activeWorkflowName,
    currentWorkflowName,
    urlWorkflowName,
    resolveKnownWorkflowName,
    rememberWorkflowChatSession,
    setActiveChatId,
    setActiveWorkflowName,
    setCurrentWorkflowName,
    setMessagesWithLogging,
  ]);

  // Expose a helper to force-reset the current chat client-side (can be wired to a debug button later)
  const forceResetChat = useCallback(() => {
    const current = getStoredActiveChatId();
    if (current) {
      clearStoredArtifactState(current);
      clearStoredChatCacheSeed(current);
    }
    setCurrentArtifactMessages([]);
    artifactRevisionRef.current += 1;
    lastArtifactEventRef.current = null;
    artifactRestoredOnceRef.current = false;
    artifactCacheValidRef.current = false;
    setCurrentChatId(null);
  }, []);

  // Dev: expose reset helper & read cacheSeed to avoid unused warnings
  useEffect(() => {
    // Use cacheSeed in a benign way (log only when it changes)
    if (cacheSeed !== null) {
      // Minimal, low-noise log – toggle off by removing line if undesired
      console.debug('🧬 Active cacheSeed now', cacheSeed);
    }
    // Expose forceResetChat for manual debugging in console
    try { window.__mozaiksForceResetChat = forceResetChat; } catch {}
    
    // Expose artifact inspection helper
    try {
      window.__mozaiksInspectArtifacts = () => {
        const keys = [];
        const chatId = currentChatId || getStoredActiveChatId();
        if (chatId) {
          const currentArtifact = readStoredCurrentArtifact(chatId);
          const lastArtifact = readStoredLastArtifact(chatId);
          const cacheSeedValue = getStoredChatCacheSeed(chatId);
          keys.push({ key: `mozaiks.current_artifact.${chatId}`, value: currentArtifact ? JSON.stringify(currentArtifact).slice(0, 200) : null });
          keys.push({ key: `mozaiks.last_artifact.${chatId}`, value: lastArtifact ? JSON.stringify(lastArtifact).slice(0, 200) : null });
          keys.push({ key: `${LOCAL_STORAGE_KEY}.cache_seed.${chatId}`, value: cacheSeedValue });
        }
        
        console.table(keys);
        return keys;
      };
    } catch {}
  }, [cacheSeed, forceResetChat, currentChatId]);

  // Canonicalizing a linked Ask URL must not close the authenticated socket
  // between its switch acknowledgement and the server's replay.
  const socketNavigationRef = useRef(null);
  socketNavigationRef.current = {linkedAskChat, consumeNavigationQueryParams, replaceWorkflowRoute};
  const socketParams = new URLSearchParams(location.search);
  if (linkedAskChat) {
    socketParams.set('workflow', urlWorkflowName);
    socketParams.set('mode', 'workflow');
  }
  // Catalog discovery and consuming the original query cannot change the
  // identity of a saved general conversation. Neither should reconnect it.
  const savedSocket = currentChatId && savedAskRef.current?.carrier === currentChatId;
  const socketSearch = savedSocket ? '' : socketParams.toString();

  // Connect to streaming when API becomes available and chat ID exists
  useEffect(() => {
    if (!api) return;
    if (chatNavigationPending) return;
    
    // Wait for workflow configuration to be loaded before connecting
    if (!workflowConfigLoaded) {
  // console.debug('Waiting for workflow configuration to load...');
      return;
    }
    
    // Require chat ID to connect
    if (!currentChatId) {
  // console.debug('Waiting for chat ID to be available...');
      return;
    }
    
    // A server handoff can update chat state before Router commits its new
    // location. Only that handoff must wait. Manual resumes can need this
    // socket to discover their canonical route.
    const pending = pendingJourneyRouteRef.current;
    if (pending?.origin === location && pending.chatId === currentChatId
      && pending.workflow === currentWorkflowName && pending.appId === currentAppId
      && pending.userId === currentUserId) return;
    pendingJourneyRouteRef.current = null;

    const savedAsk = savedSocket ? savedAskRef.current : null;
    if (savedAsk && (savedAsk.appId !== currentAppId || savedAsk.userId !== currentUserId)) return;
    const routeParams = new URLSearchParams(socketSearch);
    const routeChatId = routeParams.get('chat_id');
    const routeWorkflowName = workflowConfig.resolveKnownWorkflowName(routeParams.get('workflow'));
    const preferredConnectionWorkflow =
      workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
      || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
      || workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
    const expectedConnectionWorkflow = routeWorkflowName || preferredConnectionWorkflow;
    const existingConnectionWorkflow = workflowConfig.resolveKnownWorkflowName(wsRef.current?.workflowName);

    // Prevent duplicate connections, but do not keep a same-chat socket when
    // transition routing has moved that chat into a different workflow.
    if (connectionInProgressRef.current) {
      // console.debug('Connection already initialized or in progress, skipping...');
      return;
    }
    if (
      wsRef.current
      && wsRef.current.chatId === currentChatId
      && (
        !expectedConnectionWorkflow
        || !existingConnectionWorkflow
        || existingConnectionWorkflow === expectedConnectionWorkflow
      )
    ) {
      return;
    }
    if (
      wsRef.current
      && wsRef.current.chatId === currentChatId
      && expectedConnectionWorkflow
      && existingConnectionWorkflow
      && existingConnectionWorkflow !== expectedConnectionWorkflow
    ) {
      try {
        wsRef.current.close?.();
      } catch {}
      wsRef.current = null;
      setWs(null);
    }
    
  // console.debug('Establishing WebSocket connection');
    
    // Mark connection as in progress immediately to prevent duplicates
    connectionInProgressRef.current = true;
    setConnectionInitialized(true);
    let effectDisposed = false;
    let cleanup = () => {};
    
    // Define connection functions inside useEffect to avoid dependency issues
    const connectWebSocket = (resolvedWorkflowName = null) => {
      // WebSocket connection for chat communication
      if (effectDisposed) {
        setConnectionInitialized(false);
        connectionInProgressRef.current = false;
        return () => {};
      }
      if (!currentChatId) {
        console.error('❌ WebSocket requires existing chat ID');
        return () => {};
      }

      setConnectionStatus('connecting');
      setTransportType('websocket');

      const workflowName = workflowConfig.resolveKnownWorkflowName(resolvedWorkflowName)
        || workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
        || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
        || workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
        || workflowConfig.resolveKnownWorkflowName(urlWorkflowName)
        || resolveWorkflow(resolvedWorkflowName || urlWorkflowName || currentWorkflowName);
      if (!workflowName) {
        console.warn('⚠️ No workflow available to connect');
        setConnectionInitialized(false);
        connectionInProgressRef.current = false;
        return () => {};
      }

      // If a stale connection is still around from a prior chat/session, close it first.
      if (wsRef.current && wsRef.current.chatId && wsRef.current.chatId !== currentChatId) {
        try {
          wsRef.current.close();
        } catch {}
        wsRef.current = null;
        setWs(null);
      }

      let connection = null;
      const connectReplayPolicy = workflowConnectReplayPolicyRef.current;
      const suppressHistoryReplay = Boolean(connectReplayPolicy?.suppressHistoryReplay);
      if (suppressHistoryReplay) {
        logChatPersistence('workflow_ws_connect_replay_suppressed', {
          chatId: currentChatId || null,
          workflowName,
          reason: connectReplayPolicy?.reason || null,
        });
      }
      connection = api.createWebSocketConnection(
        currentAppId,
        currentUserId,
        {
          onOpen: () => {
            if (!connection || wsRef.current !== connection) {
              return;
            }
            // console.debug('WebSocket connection established');
            // Transport ordering is scoped to this socket's server process.
            // The callback identity guard rejects events from replaced sockets.
            setChatStatusProgress(emptyChatStatusProgress());
            setConnectionStatus('connected');
            setLoading(false);
            if (suppressHistoryReplay) {
              workflowConnectReplayPolicyRef.current = null;
            }
            // Show one-time spinner ONLY if it has never been shown and never been hidden
            if (!initSpinnerHiddenOnceRef.current && !initSpinnerShownRef.current) {
              setShowInitSpinner(true);
              initSpinnerShownRef.current = true;
            } else {
              // Ensure we never regress into showing again this session
              if (initSpinnerHiddenOnceRef.current) {
                initSpinnerShownRef.current = true; // lock state
              }
            }
            if (conversationModeRef.current === 'workflow') {
              rememberWorkflowChatSession(currentChatId, workflowName);
            }
          },
          onMessage: (data) => {
            // Ignore callbacks from stale sockets that are no longer active.
            if (!connection || wsRef.current !== connection) return;
            // Two automatic steps can share the first socket until React
            // reconnects. Only accept a switch chained from the current chat.
            if (connection.chatId !== currentChatIdRef.current && !(
              data?.type === 'chat.context_switched' && currentChatIdRef.current
              && data.data?.from_chat_id === currentChatIdRef.current
              && data.data?.to_chat_id && data.data?.workflow_name
            )) return;
            // The replay can follow the ACK before React commits the mode change.
            if (connection.awaitingAskReplay && data?.type === 'chat.context_switched'
              && data.data?.to_chat_id === connection.chatId) {
              if (data.data.from_chat_id !== connection.chatId || data.data.app_id !== currentAppId
                || data.data.workflow_name !== workflowName || currentWorkflowNameRef.current !== workflowName
                || reviewOwnerRef.current.app_id !== currentAppId || reviewOwnerRef.current.user_id !== currentUserId) return;
              connection.awaitingAskReplay = false;
              conversationModeRef.current = 'workflow';
            }
            const boundary = data?.type === 'chat.resume_boundary';
            if (handleIncomingRef.current) {
              handleIncomingRef.current(data);
            }
            if (boundary) {
              const scope = {app_id: currentAppId, user_id: currentUserId, chat_id: connection.chatId, workflow_name: workflowName};
              const current = () => wsRef.current === connection && scope.chat_id === currentChatIdRef.current
                && currentWorkflowNameRef.current === workflowName
                && reviewOwnerRef.current.app_id === currentAppId && reviewOwnerRef.current.user_id === currentUserId;
              if (conversationModeRef.current === 'ask') {
                if (!current()) return;
                const ids = connection.askReviews?.ids || new Map();
                restoreInlineReviews([], data, scope, ids);
                connection.askReviews = ids.size ? {...scope, ids} : null;
                return;
              }
              setMessagesWithLogging(rows => (
                current() && conversationModeRef.current === 'workflow'
                  ? restoreInlineReviews(rows, data, scope) : rows
              ));
            }
          },
          onError: (error) => {
            if (!connection || wsRef.current !== connection) {
              return;
            }
            if (savedAsk?.pendingNew === connection) savedAsk.pendingNew = null;
            console.error('❌ WebSocket error:', error);
            setConnectionStatus('error');
            setConnectionInitialized(false);
            connectionInProgressRef.current = false;
            setLoading(false);
            // A rejected saved attachment needs an explicit retry, never a spin loop.
            if (!savedAsk) setTimeout(() => {
              setConnectionRetryNonce((prev) => prev + 1);
            }, 250);
          },
          onClose: (closeInfo) => {
            if (!connection || wsRef.current !== connection) {
              return;
            }
            if (savedAsk?.pendingNew === connection) savedAsk.pendingNew = null;
            // console.debug('WebSocket connection closed');
            setConnectionStatus('disconnected');
            setConnectionInitialized(false);
            connectionInProgressRef.current = false;
            wsRef.current = null;
            setWs(null);
            // Only a close we did not ask for is worth reconnecting from.
            // Retrying a deliberate close raced the reconnect this effect was
            // already making for the new chat, so a sequence transition opened
            // two sockets for one chat and the server evicted the live one.
            if (!savedAsk && shouldReconnectAfterClose(closeInfo)) {
              setTimeout(() => {
                setConnectionRetryNonce((prev) => prev + 1);
              }, 250);
            }
          }
        },
        workflowName,
        currentChatId, // Pass the existing chat ID
        {
          suppressHistoryReplay,
          ...(savedAsk ? { transportPurpose: 'ask_carrier', suppressHistoryReplay: true, generalChatId: savedAsk.id } : {}),
        }
      );

      if (!connection) {
        setConnectionStatus('error');
        setLoading(false);
        setConnectionInitialized(false);
        connectionInProgressRef.current = false;
        return () => {};
      }
      connection.chatId = currentChatId;
      if (savedAsk) connection.generalChatId = savedAsk.id;
      setWs(connection);
      wsRef.current = connection;
  // console.debug('WebSocket connection established:', !!ws);
      return () => {
        if (connection) {
          // A replacement can install its socket before the old onClose runs.
          if (savedAsk?.pendingNew === connection) savedAsk.pendingNew = null;
          connection.close();
          // console.debug('WebSocket connection closed');
        }
        if (wsRef.current === connection) {
          wsRef.current = null;
          setWs(null);
          setConnectionStatus('disconnected');
        }
      };
    };

    const clearMissingConnectionChat = (missingChatId, workflowNamesToClear = []) => {
      if (!missingChatId) {
        return;
      }
      console.warn('🔌 [WS_CONNECT] Chat id no longer exists; resetting before websocket connect:', missingChatId);
      clearStoredArtifactState(missingChatId);
      clearStoredChatCacheSeed(missingChatId);
      if (getStoredActiveChatId() === missingChatId) {
        setStoredActiveChatId(null);
      }
      for (const workflowNameToClear of workflowNamesToClear) {
        clearStoredWorkflowChatId({
          appId: currentAppId,
          userId: currentUserId,
          workflowName: workflowNameToClear,
        });
      }
      if (activeChatId === missingChatId) {
        setActiveChatId(null);
      }
      setMessagesWithLogging([]);
      setCurrentChatId(null);
      setConnectionStatus('disconnected');
      setConnectionInitialized(false);
      connectionInProgressRef.current = false;
      if (routeChatId === missingChatId) {
        socketNavigationRef.current.consumeNavigationQueryParams(['chat_id']);
      }
    };

    const resolveConnectionWorkflowForChat = async (preferredWorkflowName) => {
      const storedWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName());
      const activeResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(activeWorkflowName);
      const currentResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
      const urlResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(urlWorkflowName);
      const workflowCandidates = buildWorkflowResolutionCandidates({
        workflowConfig,
        candidates: [
          preferredWorkflowName,
          storedWorkflow,
          activeResolvedWorkflow,
          currentResolvedWorkflow,
          urlResolvedWorkflow,
          workflowConfig.getDefaultWorkflow(),
          'GreenRoom',
        ],
        includeAvailable: true,
      });

      const resolution = await resolveWorkflowForChat({
        api,
        appId: currentAppId,
        chatId: currentChatId,
        workflowCandidates,
      });

      if (effectDisposed || currentChatIdRef.current !== currentChatId) {
        return null;
      }

      if (resolution.workflowName) {
        const resolvedConnectionWorkflow = resolution.workflowName;
        validatedChatIdRef.current = currentChatId;
        currentWorkflowNameRef.current = resolvedConnectionWorkflow;
        setActiveWorkflowName(resolvedConnectionWorkflow);
        setCurrentWorkflowName(resolvedConnectionWorkflow);
        rememberWorkflowChatSession(currentChatId, resolvedConnectionWorkflow);
        if (conversationModeRef.current === 'workflow' && socketNavigationRef.current.replaceWorkflowRoute(currentChatId, resolvedConnectionWorkflow)) {
          return null;
        }
        return resolvedConnectionWorkflow;
      }

      if (socketNavigationRef.current.linkedAskChat) {
        // Keep the original target for Reconnect if the socket lookup no longer confirms it.
        setConnectionStatus('error');
        setLoading(false);
        return null;
      }
      if (resolution.sawMissingWorkflow && !resolution.validationIncomplete) {
        clearMissingConnectionChat(currentChatId, workflowCandidates);
        return null;
      }

      if (resolution.validationIncomplete && resolution.error) {
        console.warn('🔌 [WS_CONNECT] Could not validate chat owner before websocket connect; using preferred workflow:', resolution.error);
      }

      return preferredWorkflowName;
    };

    // Query the workflow transport type and use WebSocket connection
    const connectWithCorrectTransport = async () => {
      if (savedAsk) return connectWebSocket();
      try {
        // Prefer the active chat's workflow over the URL because transitions
        // can briefly leave the previous workflow in location.search.
        const preferredWorkflowName = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
          || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
          || workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
          || workflowConfig.resolveKnownWorkflowName(urlWorkflowName)
          || resolveWorkflow(currentWorkflowName)
          || resolveWorkflow(urlWorkflowName);
        const workflowName = await resolveConnectionWorkflowForChat(preferredWorkflowName);
        if (!workflowName) {
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          return () => {};
        }
  // console.debug('Using workflow name:', workflowName);
        
        // Query transport info from backend and use it (was previously unused)
        const transportInfo = await api.getWorkflowTransport(workflowName);
        // transportInfo example: { transport: 'websocket' | 'sse' | 'poll', allow_resume: true }
        if (transportInfo && transportInfo.transport) {
          setTransportType(transportInfo.transport);
        } else {
          setTransportType('websocket');
        }
        // Expose transport flags or capabilities if provided
        if (transportInfo && transportInfo.allow_resume === false) {
          console.debug('Transport indicates resume is disabled for', workflowName);
        }
        if (effectDisposed) {
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          return () => {};
        }
        setCurrentWorkflowName(workflowName);
        return connectWebSocket(workflowName);
      } catch (error) {
        console.error('❌ Error querying workflow transport:', error);
        if (effectDisposed) {
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          return () => {};
        }
        // Fallback to WebSocket
        const fallbackPreferredWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName())
          || workflowConfig.resolveKnownWorkflowName(activeWorkflowName)
          || workflowConfig.resolveKnownWorkflowName(currentWorkflowName)
          || workflowConfig.resolveKnownWorkflowName(urlWorkflowName)
          || resolveWorkflow(currentWorkflowName)
          || resolveWorkflow(urlWorkflowName);
        const fallbackWf = await resolveConnectionWorkflowForChat(fallbackPreferredWorkflow);
        if (!fallbackWf) {
          console.warn('⚠️ No workflow available for fallback');
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          return () => {};
        }
        setTransportType('websocket');
        setCurrentWorkflowName(fallbackWf);
        return connectWebSocket(fallbackWf);
      }
    };
    
    // Execute the async function and handle cleanup
    connectWithCorrectTransport().then(cleanupFn => {
      const normalizedCleanup = typeof cleanupFn === 'function' ? cleanupFn : () => {};
      if (effectDisposed) {
        try { normalizedCleanup(); } catch {}
        return;
      }
      cleanup = normalizedCleanup;
    }).catch(error => {
      console.error('❌ Failed to connect with transport:', error);
      // Reset connection flags on error so user can retry
      setConnectionInitialized(false);
      connectionInProgressRef.current = false;
    });
    
    return () => {
      effectDisposed = true;
      if (cleanup) cleanup();
      // Reset the in-progress flag when component unmounts
      connectionInProgressRef.current = false;
    };
  }, [savedSocket ? null : activeChatId, api, chatNavigationPending, currentAppId, currentUserId,
    workflowConfigLoaded, currentChatId, savedSocket ? null : urlWorkflowName,
    savedSocket ? null : currentWorkflowName, savedSocket ? null : activeWorkflowName,
    savedSocket ? null : rememberWorkflowChatSession, resolveKnownWorkflowName, connectionRetryNonce,
    location.pathname, location.hash, socketSearch, setActiveChatId, setActiveWorkflowName, setCurrentChatId,
    setCurrentWorkflowName, setMessagesWithLogging, workflowConfig]);

  // Retry connection function
  const retryConnection = useCallback(() => {
    const saved = savedAskRef.current;
    if (saved?.id && !saved.carrier) {
      setConnectionStatus('connecting');
      void hydrateGeneralTranscript(saved.id);
      return;
    }
    if (!workflowConfigLoaded) {
      void workflowConfig.fetchWorkflowConfigs();
    } else if (currentChatId || linkedAskChat) {
      setConnectionRetryNonce(value => value + 1);
    }
  }, [currentChatId, linkedAskChat, workflowConfigLoaded, hydrateGeneralTranscript]);

  // Subscribe to DynamicUIHandler updates and insert tool_call render events into chat messages
  useEffect(() => {
    // Bridge workflow UI tool calls into the chat message stream
    const unsubscribe = dynamicUIHandler.onUIUpdate((update) => {
      try {
        if (!update || !update.type) return;

        // ui.update — patch live component payload without re-mounting
        if (update.type === 'ui.update') {
          const { tool_call_id: patchId, patch = {} } = update;
          if (patchId) {
            const applyPatch = msg => patchToolCallMessage(msg, patchId, patch);
            setMessagesWithLogging(prev => prev.map(applyPatch));
            setCurrentArtifactMessages(prev => prev.map(applyPatch));
          }
          return;
        }

        if (update.type === 'ui.dismiss') {
          dismissToolCall(update.tool_call_id);
          return;
        }

        // tool_call (InputRequestEvent path) and ui.render (typed UI path)
        if (update.type === 'tool_call' || update.type === 'ui.render') {
          setPendingWorkflowReply(null);
          if (dispatchSurfaceEvent) {
            dispatchSurfaceEvent(update);
          }
          const { tool_name, payload = {}, tool_call_id, workflow_name, onResponse, display } = update;
          // Interactive tools wait inside the run, without an awaiting_reply event.
          if ((update.awaiting_response ?? payload.awaiting_response) === true) {
            setLoading(false);
            setMessagesWithLogging(prev => (
              prev.some(m => m?.isThinking) ? prev.filter(m => !m?.isThinking) : prev
            ));
          }
          const toolName = tool_name || payload.tool_name || update.component_type || update.component || null;
          const toolCallId = tool_call_id || payload.tool_call_id || null;
          const componentType =
            update.component_type
            || update.component
            || payload.component_type
            || payload.component
            || toolName
            || null;
          const payloadKeys = Object.keys(payload || {});
          // If this UI tool requests artifact display, auto-open the ArtifactPanel like OpenAI/Claude canvases
          const displayMode = (display || payload.display || payload.mode);
          const resolvedAgentName =
            payload.agentName
            || payload.agent_name
            || update.agent_name
            || update.agent
            || 'Agent';
          const composerPrompt = String(
            payload.prompt
              || payload.agent_message
              || payload.description
              || ''
          ).trim();
          if (displayMode === 'composer') {
            setMessagesWithLogging((prev) => {
              const withoutThinking = prev.filter((msg) => !msg.isThinking);
              const messageKey = toolCallId || toolName;
              const composerMessage = {
                id: `tool-call-${messageKey || Date.now()}`,
                sender: 'agent',
                agentName: resolvedAgentName,
                content: '',
                isStreaming: false,
                toolCall: {
                  tool_name: toolName,
                  payload: {
                    ...payload,
                    ...(composerPrompt ? { prompt: composerPrompt } : {}),
                  },
                  tool_call_id: toolCallId,
                  workflow_name,
                  onResponse,
                  display: 'composer',
                  component_type: componentType,
                  response_available: update.response_available,
                },
                metadata: {
                  type: 'composer_tool_call',
                  toolCallId: messageKey,
                  tool_name: toolName,
                  display: 'composer',
                  hideInTranscript: true,
                },
              };

              const existingIndex = withoutThinking.findIndex(
                (msg) => msg?.metadata?.toolCallId === messageKey && msg?.metadata?.hideInTranscript
              );
              if (existingIndex === -1) {
                return [...withoutThinking, composerMessage];
              }

              const updated = [...withoutThinking];
              updated[existingIndex] = {
                ...updated[existingIndex],
                ...composerMessage,
                id: updated[existingIndex]?.id || composerMessage.id,
              };
              return updated;
            });
            return;
          }
          const isViewDisplay = isArtifactViewDisplay(displayMode);
          if (isViewDisplay) {
            const snapshotState = surfaceStateRef.current;
            if (snapshotState?.layoutMode !== 'view') {
              const snapshotLayout = snapshotState?.layoutMode || 'split';
              viewArtifactSnapshotRef.current = {
                isOpen: Boolean(snapshotState?.artifact?.panelOpen),
                layoutMode: snapshotLayout,
                messages: Array.isArray(currentArtifactMessagesRef.current) ? [...currentArtifactMessagesRef.current] : [],
              };
            }
          }
          const shouldRenderArtifact = isCanvasDisplay(displayMode);
          if (shouldRenderArtifact) {
            const awaitingResponse = update.awaiting_response ?? payload.awaiting_response ?? payload.awaitingResponse ?? null;
            artifactAutoClearRef.current = displayMode === 'artifact' ? false : awaitingResponse !== false;
            startArtifactPanelLoading();
            logChatPersistence('artifact_loading_started', {
              chatId: currentChatId || null,
              workflowName: workflow_name || currentWorkflowName || null,
              displayMode,
              componentType,
              toolName,
              toolCallId,
              payloadKeys,
              hasStructuredOutput: Boolean(payload.structured_output && typeof payload.structured_output === 'object'),
            });
            logChatPersistence('artifact_surface_rendered', {
              chatId: currentChatId || null,
              workflowName: workflow_name || currentWorkflowName || null,
              displayMode,
              componentType,
              toolName,
              toolCallId,
              payloadKeys,
              hasStructuredOutput: Boolean(payload.structured_output && typeof payload.structured_output === 'object'),
              awaitingResponse,
              autoClearOnNextTurn: artifactAutoClearRef.current,
            });
            if (isMobileView) {
              setMobileDrawerState('expanded');
              setHasUnseenArtifact(false);
            }
            if (!dispatchSurfaceEvent) {
              setIsSidePanelOpen(true);
            }
            const agentText = payload.agent_message || payload.description || null;
            if (agentText) {
              setMessagesWithLogging((prev) => {
                const withoutThinking = prev.filter(msg => !msg.isThinking);
                const messageKey = toolCallId || toolName;
                const hasExisting = withoutThinking.some(msg => msg?.metadata?.toolCallId === messageKey && msg?.metadata?.type === 'tool_call_agent_message');
                if (hasExisting) return withoutThinking;
                return [
                  ...withoutThinking,
                  {
                    id: `tool-call-msg-${messageKey || Date.now()}`,
                    sender: 'agent',
                    agentName: resolvedAgentName,
                    content: agentText,
                    isStreaming: false,
                    metadata: { type: 'tool_call_agent_message', toolCallId: messageKey, tool_name: toolName }
                  }
                ];
              });
            }
            // Create artifact payload for ArtifactPanel to render
            let artifactPayload = null;
            try {
              artifactPayload = {
                ...payload,
                artifact_id: deriveArtifactId(payload, toolCallId || toolName || null),
              };
              logChatPersistence('artifact_payload_prepared', {
                chatId: currentChatId || null,
                workflowName: workflow_name || currentWorkflowName || null,
                displayMode,
                componentType,
                toolName,
                toolCallId,
                artifactId: artifactPayload.artifact_id || null,
                hasStructuredOutput: Boolean(artifactPayload.structured_output && typeof artifactPayload.structured_output === 'object'),
                payloadKeys: Object.keys(artifactPayload || {}),
              });
              const artifactMsg = {
                id: `tool-call-artifact-${toolCallId || artifactPayload.artifact_id || Date.now()}`,
                sender: 'agent',
                agentName: resolvedAgentName,
                content: artifactPayload.structured_output || artifactPayload.content || artifactPayload || {},
                isStreaming: false,
                toolCall: { tool_name: toolName, payload: artifactPayload, tool_call_id: toolCallId, workflow_name, onResponse, display: displayMode, component_type: componentType, response_available: update.response_available }
              };
              artifactRevisionRef.current += 1;
              // Metadata and the connection effect can both run before React
              // commits this live tool. Neither may restore its inert cache over it.
              artifactRestoredOnceRef.current = true;
              currentArtifactMessagesRef.current = [artifactMsg];
              setCurrentArtifactMessages(currentArtifactMessagesRef.current);
              artifactCacheValidRef.current = true;
              logChatPersistence('artifact_message_set', {
                chatId: currentChatId || null,
                workflowName: workflow_name || currentWorkflowName || null,
                displayMode,
                componentType,
                toolName,
                toolCallId,
                artifactId: artifactPayload.artifact_id || null,
                currentArtifactCount: 1,
              });
              
              // Also cache to platform storage for persistence across panel open/close
              try {
                if (currentChatId) {
                  // Create a serializable version without the function
                  const serializableArtifact = {
                    ...artifactMsg,
                    toolCall: {
                      ...artifactMsg.toolCall,
                      onResponse: null // Functions can't be serialized, will be reconstructed on restore
                    }
                  };
                  writeStoredCurrentArtifact(currentChatId, serializableArtifact);
                }
              } catch (e) { console.warn('⚠️ Failed to cache artifact', e); }
            } catch (e) {
              stopArtifactPanelLoading();
              console.warn('⚠️ Failed to set artifact message', e);
            }
            // Remember this artifact to collapse on next sequence
            lastArtifactEventRef.current = toolCallId || toolName || 'artifact';
            // Persist minimal artifact session state for graceful refresh restore
            try {
              if (currentChatId) {
                const cache = {
                  tool_name: toolName,
                  tool_call_id: toolCallId || null,
                  response_available: update.response_available,
                  component_type: componentType || toolName || null,
                  workflow_name,
                  payload: artifactPayload || payload,
                  display: displayMode || 'artifact',
                  ts: Date.now(),
                };
                writeStoredLastArtifact(currentChatId, cache);
              }
            } catch {}
            // Persist nav trigger cache if configured
            try {
              const navCache = navCacheContextRef.current;
              if (navCache?.cache_ttl && artifactPayload) {
                const artifactWorkflow = workflow_name || currentWorkflowName;
                if (navCache.workflow && artifactWorkflow && navCache.workflow !== artifactWorkflow) {
                  return;
                }
                const cacheWorkflow = navCache.workflow || artifactWorkflow;
                if (cacheWorkflow) {
                  writeNavigationCache(
                    cacheWorkflow,
                    navCache?.input ?? null,
                    {
                      tool_name: toolName,
                      tool_call_id: toolCallId || null,
                      component_type: componentType || toolName || null,
                      workflow_name: cacheWorkflow,
                      payload: artifactPayload,
                      display: displayMode || 'artifact',
                    },
                    navCache.cache_ttl,
                  );
                }
              }
            } catch (e) {
              console.warn('⚠️ Failed to cache nav-trigger artifact', e);
            }
            // Don't inject artifact UIs into the chat feed; they'll render in ArtifactPanel only
            return;
          }
          const messageKey = toolCallId || toolName;
          const resolvedWorkflowNameForMessage = workflow_name || currentWorkflowName || null;
          const inlineMessage = {
            id: `tool-call-${messageKey || Date.now()}`,
            sender: 'agent',
            agentName: resolvedAgentName,
            content: (payload.agent_message || payload.description || ''),
            isStreaming: false,
            toolCall: {
              tool_name: toolName,
              payload,
              tool_call_id: toolCallId,
              workflow_name: resolvedWorkflowNameForMessage,
              onResponse,
              display: displayMode || 'inline',
              component_type: componentType,
              response_available: update.response_available,
            },
            metadata: {
              toolCallId: messageKey,
              tool_call_id: toolCallId,
              tool_name: toolName,
              component_type: componentType,
              workflow_name: resolvedWorkflowNameForMessage,
              display: displayMode || 'inline',
              interaction_type: update.interaction_type || payload.interaction_type || 'ui_surface',
              awaiting_response: update.awaiting_response ?? payload.awaiting_response ?? false,
            },
          };
          cacheWorkflowTranscriptMessage(inlineMessage, {
            chatId: currentChatId,
            workflowName: resolvedWorkflowNameForMessage,
          });
          if (!update.replay && inlineMessage.metadata.awaiting_response) {
            setCurrentArtifactMessages(previous => {
              const current = previous[0];
              const next = refreshOpenPermissionsBreakdown(current, inlineMessage.toolCall, true);
              return next === current ? previous : [next];
            });
          }
          setMessagesWithLogging((prev) => upsertInlineToolCallMessage(
            prev.filter(m => !m.isThinking),
            inlineMessage,
          ));
        }
      } catch (err) {
        console.error('❌ Failed to handle DynamicUIHandler update in ChatPage:', err, {
          updateType: update?.type || null,
          toolName: update?.tool_name || update?.toolName || null,
          componentType: update?.component_type || update?.component || null,
          display: update?.display || update?.display_mode || update?.mode || null,
          hasPayload: Boolean(update?.payload),
          payloadKeys: update?.payload && typeof update.payload === 'object' ? Object.keys(update.payload) : [],
        });
      }
    });
    return () => {
      if (typeof unsubscribe === 'function') unsubscribe();
    };
    }, [
      cacheWorkflowTranscriptMessage,
      currentChatId,
      currentWorkflowName,
      dismissToolCall,
      setMessagesWithLogging,
    ]);

  const isComposerInputRequestToolCall = (toolCall, message = null) => {
    if (!toolCall?.tool_call_id || message?.tool_call_completed || toolCall.response_available === false) {
      return false;
    }
    const payload = toolCall.payload || {};
    const interactionType = String(
      toolCall.interaction_type || payload.interaction_type || ''
    ).trim().toLowerCase();
    if (interactionType !== 'input_request') {
      return false;
    }
    if (Boolean(payload.password)) {
      return false;
    }
    const displayMode = String(
      toolCall.display || payload.display || payload.mode || ''
    ).trim().toLowerCase();
    return displayMode === 'composer';
  };

  const findPendingComposerInputRequestToolCall = (messageList) => {
    if (!Array.isArray(messageList) || messageList.length === 0) {
      return null;
    }
    for (let index = messageList.length - 1; index >= 0; index -= 1) {
      const message = messageList[index];
      const toolCall = message?.toolCall;
      if (isComposerInputRequestToolCall(toolCall, message)) {
        return toolCall;
      }
    }
    return null;
  };

  const clearPendingComposerInputRequestToolCall = useCallback((toolCallId) => {
    if (!toolCallId) {
      return;
    }
    setMessagesWithLogging((prev) =>
      prev.filter(
        (msg) => !(
          msg?.metadata?.toolCallId === toolCallId
          && msg?.metadata?.hideInTranscript
        )
      )
    );
  }, [setMessagesWithLogging]);

  const buildToolCallTextResponseAction = (toolCall, text = '') => ({
    type: 'tool_call_response',
    tool_name: toolCall.tool_name,
    tool_call_id: toolCall.tool_call_id,
    response: {
      status: 'submitted',
      text,
      user_input: text,
      user_response: text,
    },
  });

  const handlePendingComposerInputSkip = async (toolCall) => {
    if (!toolCall?.tool_call_id) {
      return;
    }
    await handleAgentAction(buildToolCallTextResponseAction(toolCall, ''));
    clearPendingComposerInputRequestToolCall(toolCall.tool_call_id);
    setLoading(true);
  };

  const sendMessage = async (messageContent) => {
    if (conversationMode === 'ask' && savedAskRef.current &&
      (savedAskRef.current.pendingNew || waitingForSavedAsk || wsRef.current !== acknowledgedAsk)) return false;

    if (conversationMode === 'workflow' && currentWorkflowName === 'AppReview') {
      submittedRefinementModelRef.current = { chatId: currentChatId, model: refinementModelRef.current };
    }

    const usageChatId = conversationMode === 'ask' ? activeGeneralChatId : currentChatId;
    setChatStatusUsage(current => resetChatStatusRun(current, { mode: conversationMode, chatId: usageChatId }));
    setChatStatusProgress(current => beginChatStatusProgressTurn(current, {
      mode: conversationMode, chatId: currentChatId, workflowName: currentWorkflowName,
    }));

    const artifactContextPayload = buildComposerArtifactContext(
      messageContent?.artifactContext || currentArtifactContext || null
    );
    const pendingComposerInputRequestToolCall = findPendingComposerInputRequestToolCall(messagesRef.current);
    
    // Create a properly structured user message
    const userMessage = {
      id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`,
      sender: 'user',  // Use 'user' to align message to the right
      agentName: 'You',
      content: messageContent.content,
      timestamp: Date.now(),
      isStreaming: false,
      awaitingWorkflowAdmission: conversationMode === 'workflow' && !pendingComposerInputRequestToolCall,
      metadata: conversationMode === 'ask'
        ? {
            source: 'general_agent',
            ...(activeGeneralChatId ? { general_chat_id: activeGeneralChatId } : {})
          }
        : null
    };
    
    
    // Optimistic add: add user message to chat immediately, then add thinking indicator
    setMessagesWithLogging(prevMessages => {
      const existingThinking = prevMessages.filter(m => m.isThinking);
      if (existingThinking.length > 0) {
      }
      
      const thinkingBubble = {
        id: `thinking-${userMessage.id}`,
        sender: 'agent',
        agentName: 'Agent',
        content: '',
        isThinking: true,
        timestamp: Date.now()
      };
      
      
      return [
        ...prevMessages.filter(m => !m.isThinking), // Remove any existing thinking bubbles
        userMessage,
        thinkingBubble
      ];
    });
    
    if (conversationMode === 'ask') {
      const targetChatId = currentChatId;
      if (!targetChatId) {
        console.error('❌ [SEND] No chat available for ask-mode message');
        return;
      }

      if (shouldOfferHumanSupport(messageContent.content)) {
        const transcriptSnapshot = buildSupportConversationTranscript(
          [
            ...(messagesRef.current || []),
            userMessage,
          ],
          { includeMessage: messageContent.content },
        );
        if (!escalationCardInjectedRef.current) {
          escalationCardInjectedRef.current = true;
          setMessagesWithLogging(prev => [
            ...prev.filter(m => !m.isThinking),
            {
              id: `escalation-${Date.now()}`,
              sender: 'agent',
              agentName: 'Support',
              content: '',
              toolCall: {
                tool_name: 'EscalationCard',
                payload: {
                  conversationTranscript: transcriptSnapshot,
                },
              },
              isStreaming: false,
            },
          ]);
        } else {
          setMessagesWithLogging(prev => prev.filter(m => !m.isThinking));
        }
        setLoading(false);
        return;
      }

      const didSend = sendWsMessage({
        type: 'user.input.submit',
        chat_id: targetChatId,
        text: messageContent.content,
        context: {
          source: 'chat_interface',
          conversation_mode: 'ask',
          general_chat_id: activeGeneralChatId || undefined,
          ...(artifactContextPayload ? { artifact_context: artifactContextPayload } : {}),
        },
      });
      if (!didSend) {
        console.error('❌ [SEND] Failed to send ask-mode message (socket unavailable)');
        setMessagesWithLogging(prev => [
          ...prev.filter(m => !m.isThinking),
        ]);
        setLoading(false);
      } else {
        setLoading(true);
      }
      return;
    }

      if (pendingComposerInputRequestToolCall?.tool_call_id) {
        await handleAgentAction(
          buildToolCallTextResponseAction(
            pendingComposerInputRequestToolCall,
            messageContent.content,
          ),
        );
        clearPendingComposerInputRequestToolCall(pendingComposerInputRequestToolCall.tool_call_id);
        setLoading(true);
        return;
      }

      // Deferred workflow launch: create the runtime chat only when the user
      // sends the first real message, then route that message into the run.
      lastErrorIdRef.current = null;
      const submitted = rememberWorkflowSubmission(composerScope, currentChatId, userMessage);
      let attemptedInput = false;
      try {
      let targetChatId = currentChatId;
      let targetWorkflowName = resolveKnownWorkflowName(currentWorkflowName)
        || resolveKnownWorkflowName(urlWorkflowName)
        || resolveWorkflow(currentWorkflowName)
        || resolveWorkflow(urlWorkflowName);

      if (!targetChatId) {
        if (!targetWorkflowName) {
          throw new Error('No workflow is available for this message');
        }
        const startResult = await api.startChat(
          currentAppId,
          targetWorkflowName,
          currentUserId,
          {},
          queryContext,
          { trigger_source: queryTriggerSource },
          { forceNew: queryFreshStart },
        );
        if (!isCurrentSubmission(submitted)) return;
        targetChatId = startResult?.chat_id || startResult?.id || null;
        targetWorkflowName = startResult?.workflow_name || targetWorkflowName;
        if (!targetChatId) {
          throw new Error('Could not open a chat for this workflow');
        }
        bindCreatedChat(submitted, targetChatId, JSON.stringify(['workflow', currentAppId, currentUserId, targetWorkflowName, targetChatId]));
        setCurrentChatId(targetChatId);
        setActiveChatId(targetChatId);
        setCurrentWorkflowName(targetWorkflowName);
        setActiveWorkflowName(targetWorkflowName);
        setConversationMode('workflow');

        const nextParams = new URLSearchParams(location.search || '');
        nextParams.delete('context');
        nextParams.delete('new');
        nextParams.delete('fresh');
        nextParams.delete('force_new');
        nextParams.delete('defer_start');
        nextParams.set('workflow', targetWorkflowName);
        nextParams.set('chat_id', targetChatId);
        nextParams.set('mode', 'workflow');
        const nextSearch = nextParams.toString();
        navigate(location.pathname + (nextSearch ? `?${nextSearch}` : ''), { replace: true });
      }
      
      if (pendingWorkflowReply) setPendingWorkflowReply(null);
      setLoading(true);
      attemptedInput = true;
      const success = await api.sendMessageToWorkflow(
        messageContent.content, 
        currentAppId, 
        currentUserId, 
        targetWorkflowName,
        targetChatId,
        { client_message_id: userMessage.id, ...(artifactContextPayload ? { artifact_context: artifactContextPayload } : {}) }
      );
      if (!isCurrentSubmission(submitted) || submitted.rejected || submitted.settled) return;
      if (success && success.success !== false) {
        if (success.delivery_state === 'accepted') {
          submitted.accepted = true;
          confirmWorkflowMessage(userMessage.id);
        }
        const runStatus = success.result?.run_status;
        if (['paused', 'completed', 'failed'].includes(runStatus)) {
          setLoading(false);
          setMessagesWithLogging(rows => rows.filter(row => row.id !== `thinking-${userMessage.id}`));
          if (runStatus === 'paused') {
            setPendingWorkflowReply(previous => previous || { reason: 'awaiting_user_reply' });
          }
        }
        if (runStatus === 'failed') {
          setMessagesWithLogging(prev => [
            ...prev.filter(message => !message.isThinking),
            {
              id: `run-failed-${userMessage.id}`,
              sender: 'system',
              content: 'Your message reached the workflow, but the run failed. Review the chat before trying again.',
              timestamp: Date.now(),
            },
          ]);
        }
      } else {
        const error = new Error('Workflow connection is unavailable');
        error.deliveryState = success === false ? 'refused' : success?.delivery_state;
        throw error;
      }
    } catch (error) {
      if (!isCurrentSubmission(submitted)) return;
      console.error('❌ [SEND] Failed to send message to workflow:', error);
      setLoading(false);
      const refused = !attemptedInput || error?.deliveryState === 'refused';
      if (refused) restoreRefusedDraft(submitted);
      setMessagesWithLogging(prev => [
        ...prev.filter(message => !message.isThinking),
        {
          id: `send-failed-${userMessage.id}`,
          sender: 'system',
          content: refused
            ? 'Your message was not sent. Check the connection and try again.'
            : 'Could not confirm whether your message was delivered. Check this chat before trying again.',
          timestamp: Date.now(),
        },
      ]);
    } finally {
      finishWorkflowSubmission(submitted);
    }
  };

  const sendWsMessage = useCallback((payload) => {
    const activeWs = wsRef.current;
    if (!activeWs || typeof activeWs.send !== 'function') {
      console.warn('⚠️ No websocket connection available for payload', payload?.type || payload);
      return false;
    }
    try {
      return activeWs.send(payload) !== false;
    } catch (err) {
      console.error('❌ Failed to send websocket payload', payload, err);
      return false;
    }
  }, []);

  const isViewArtifactMessage = useCallback((msg) => {
    const toolCall = msg?.toolCall;
    if (!toolCall) return false;
    const display = toolCall.display || toolCall?.payload?.display || toolCall?.payload?.mode;
    if (display === 'view' || display === 'fullscreen') return true;
    if (toolCall?.payload?.page && toolCall?.payload?.presentation === 'artifact') return true;
    return false;
  }, []);

  const restoreViewSnapshot = useCallback(() => {
    const snapshot = viewArtifactSnapshotRef.current;
    if (!snapshot) return false;
    const nextLayout = snapshot.layoutMode || (snapshot.isOpen ? 'split' : 'full');
    if (setLayoutMode) setLayoutMode(nextLayout);
    setIsSidePanelOpen(Boolean(snapshot.isOpen));
    if (Array.isArray(snapshot.messages)) {
      setCurrentArtifactMessages(snapshot.messages);
    }
    viewArtifactSnapshotRef.current = null;
    return true;
  }, [setLayoutMode, setIsSidePanelOpen, setCurrentArtifactMessages]);

  const clearViewArtifacts = useCallback(() => {
    if (!Array.isArray(currentArtifactMessages) || currentArtifactMessages.length === 0) return false;
    const hasView = currentArtifactMessages.some(isViewArtifactMessage);
    if (hasView) {
      setCurrentArtifactMessages([]);
      return true;
    }
    return false;
  }, [currentArtifactMessages, isViewArtifactMessage, setCurrentArtifactMessages]);

  const exitViewMode = () => {
    const restored = restoreViewSnapshot();
    if (!restored) {
      const cleared = clearViewArtifacts();
      if (setLayoutMode) setLayoutMode('split');
      setIsSidePanelOpen(!cleared);
    }
    if (isMobileView) {
      setMobileDrawerState('expanded');
    }
    if (widgetOverlayOpen) {
      setWidgetOverlayOpen(false);
    }
  };

  const describeApiError = useCallback((error) => ({
    status: error?.status || null,
    message: error?.message || String(error),
    body: error?.body || null,
  }), []);
  const {
    ensureGeneralMode,
    startNewGeneralSession,
    handleSelectGeneralChat: selectGeneralChat,
    ensureWorkflowMode,
    resumeWorkflowSession,
    handleSelectWorkflowSession,
    handleConversationModeChange: changeConversationMode,
  } = useConversationModeController({
    wsRef,
    artifactRevisionRef,
    currentChatIdRef,
    activeGeneralChatId,
    conversationMode,
    refreshGeneralSessions,
    sendWsMessage,
    setConversationMode,
    setMessagesWithLogging,
    currentArtifactMessages,
    isSidePanelOpen,
    layoutMode,
    askMessages,
    workflowReplayPendingRef,
    workflowConnectReplayPolicyRef,
    workflowMessagesCacheRef,
    artifactWorkspaceSnapshotRef,
    artifactCacheValidRef,
    artifactRestoredOnceRef,
    generalMessagesCacheRef,
    messagesRef,
    setIsSidePanelOpen,
    setCurrentArtifactMessages,
    currentChatId: savedSocket ? null : currentChatId,
    setCurrentChatId,
    activeChatId,
    sanitizeVisibleWorkflowMessages,
    workflowMessages,
    surfaceStateRef,
    setLayoutMode,
    currentWorkflowName,
    setActiveChatId,
    setActiveWorkflowName,
    rememberWorkflowChatSession,
    currentWorkflowNameRef,
    setCurrentWorkflowName,
    workflowMessagesSharedRef,
    activeWorkflowName,
    configuredEntryWorkflow,
    resolveKnownWorkflowName,
    generalHydrationPendingRef,
    setActiveGeneralChatId,
    generalChatSessions,
    setGeneralChatSummary,
    hydrateGeneralTranscript,
    api,
    currentAppId,
    currentUserId,
    refreshWorkflowSessions,
    describeApiError,
    modeChangeInProgressRef,
    setModeChangePending,
    queryResumeHandledRef,
    consumeNavigationQueryParams,
    isMobileView,
    setMobileDrawerState,
    isInWidgetMode,
    navigate,
    setIsInWidgetMode,
    workflowConfigLoaded,
    workflowConfig,
    urlWorkflowName,
    restoreViewSnapshot,
    clearViewArtifacts,
    restoreStoredArtifactForChat,
    hydrateServerArtifactForChat,
    queryMode,
    queryGeneralChatId,
    setConnectionInitialized,
    connectionInProgressRef,
    applySessionRouterState,
  });

  const handleSelectGeneralChat = useCallback(chatId => {
    const saved = savedAskRef.current;
    if (!saved) return selectGeneralChat(chatId);
    if (!chatId || saved.id === chatId) return;
    // A new selection gets its own attachment only after owner verification.
    wsRef.current?.close();
    wsRef.current = null;
    setWs(null);
    setCurrentChatId(null);
    savedAskRef.current = { id: chatId, appId: currentAppId, userId: currentUserId };
    setConnectionStatus('connecting');
    generalMessagesCacheRef.current = [];
    setMessagesWithLogging([]);
    replaceSavedAskRoute(chatId);
    void hydrateGeneralTranscript(chatId);
  }, [selectGeneralChat, currentAppId, currentUserId, setCurrentChatId,
    setMessagesWithLogging, replaceSavedAskRoute, hydrateGeneralTranscript]);

  const waitingForSavedAsk = conversationMode === 'ask' && Boolean(savedAskRef.current)
    && (!ws || acknowledgedAsk !== ws || connectionStatus !== 'connected' || ws.generalChatId !== activeGeneralChatId);
  const waitingForLinkedAsk = linkedAskChat && (currentChatId !== queryChatId
    || connectionStatus !== 'connected' || wsRef.current?.chatId !== queryChatId);
  const handleConversationModeChange = useCallback(mode => {
    if (mode === 'workflow' && waitingForLinkedAsk) return;
    return changeConversationMode(mode);
  }, [changeConversationMode, waitingForLinkedAsk]);

  useChatStartupEffects({
    artifactRevisionRef,
    api,
    currentChatIdRef,
    currentAppId,
    currentUserId,
    refreshGeneralSessions,
    refreshWorkflowSessions,
    conversationBootstrapRef,
    linkedAskChat,
    queryMode,
    queryGeneralChatId,
    navigationLoading,
    configuredStartupMode,
    setConversationMode,
    consumeNavigationQueryParams,
    askMessages,
    generalMessagesCacheRef,
    setMessagesWithLogging,
    setIsSidePanelOpen,
    setCurrentArtifactMessages,
    setLayoutMode,
    queryChatId,
    artifactWorkspaceSnapshotRef,
    artifactCacheValidRef,
    artifactRestoredOnceRef,
    currentChatId,
    activeChatId,
    restoreStoredArtifactForChat,
    hydrateServerArtifactForChat,
    urlWorkflowName,
    conversationMode,
    connectionStatus,
    askModeSyncedChatRef,
    wsRef,
    isSidePanelOpen,
    layoutMode,
    activeGeneralChatId,
    generalHydrationPendingRef,
    hydrateGeneralTranscript,
    workflowMessagesCacheRef,
    workflowMessagesSharedRef,
    sanitizeVisibleWorkflowMessages,
    workflowMessages,
    setWorkflowMessages,
    messagesRef,
    isPrimaryChatRoute,
    isInWidgetMode,
    currentArtifactMessages,
    surfaceState,
    layoutModeForConversation,
    widgetOverlayOpen,
    setWidgetOverlayOpen,
    queryResumeHandledRef,
    currentWorkflowName,
    resumeWorkflowSession,
    resolveKnownWorkflowName,
    setIsInWidgetMode,
    setActiveChatId,
    rememberWorkflowChatSession,
    workflowConfig,
    workflowReplayPendingRef,
  });

  const handleStartGeneralChat = useCallback(() => {
    const saved = savedAskRef.current;
    if (!saved) return startNewGeneralSession();
    // The same socket will switch conversations. Its previous acknowledgement
    // must not authorize a second create or a send while we wait for the new ID.
    if (saved.pendingNew || waitingForSavedAsk || !wsRef.current || wsRef.current !== acknowledgedAsk) return;
    // Isolate text typed after New Chat from the old conversation. Keep
    // this local scope stable across the server assigning its new chat ID.
    saved.draftScope = ['creating', saved.id];
    saved.pendingNew = wsRef.current;
    setAcknowledgedAsk(null);
    if (!startNewGeneralSession()) {
      saved.pendingNew = null;
      setConnectionStatus('error');
    }
  }, [startNewGeneralSession, waitingForSavedAsk, acknowledgedAsk]);

  // Force Ask mode once when transitioning away from the primary chat routes
  useEffect(() => {
    const wasPrimary = lastPrimaryRouteRef.current;
    if (!isPrimaryChatRoute && wasPrimary) {
      ensureGeneralMode();
    }
    lastPrimaryRouteRef.current = isPrimaryChatRoute;
  }, [ensureGeneralMode, isPrimaryChatRoute]);

  const sendArtifactAction = useCallback((action, contextData = {}) => {
    const fallbackId = currentArtifactContext?.id || (lastArtifactEventRef.current ? String(lastArtifactEventRef.current) : null);
    const payload = buildArtifactAction(action, contextData, {
      chat_id: currentChatId, app_id: currentAppId, user_id: currentUserId, workflow_name: currentWorkflowName,
    }, fallbackId);
    if (!payload) return null;
    const { action_id: actionId, artifact_id: artifactId } = payload;

    const connection = wsRef.current;
    if (connection && typeof connection.send === 'function') {
      connection.send(payload);
      setActionStatusMap((prev) => ({
        ...prev,
        [actionId]: { status: 'pending', tool: action.tool, artifact_id: artifactId, started_at: Date.now() }
      }));
      if (action.optimistic) {
        applyOptimisticForAction(actionId, artifactId, action.optimistic);
      }
    } else {
      console.warn('⚠️ No WebSocket connection available for artifact.action');
      return null;
    }

    return actionId;
  }, [
    currentArtifactContext,
    currentChatId,
    currentUserId,
    currentAppId,
    currentWorkflowName,
    applyOptimisticForAction,
  ]);

  // Handle agent UI actions
  const handleAgentAction = async (action) => {

    try {
      // EscalationCard: create a support request from the current session, then
      // navigate to the profile support tab so the user sees the new ticket immediately.
      if (
        action.type === 'tool_call_response' &&
        action.tool_name === 'EscalationCard' &&
        action.response?.action === 'open_support'
      ) {
        const latestUserMessage = [...(messagesRef.current || [])]
          .reverse()
          .find((message) => message?.sender === 'user' && String(message?.content || '').trim());
        const supportMessage = String(latestUserMessage?.content || 'Requested operator assistance from chat.').trim();
        const conversationTranscript = Array.isArray(action?.payload?.conversationTranscript)
          ? action.payload.conversationTranscript
          : buildSupportConversationTranscript(messagesRef.current, {
            includeMessage: supportMessage,
          });
        try {
          const supportScope = await resolveSupportRequestScope({
            api,
            auth,
            config,
            user,
            fallbackAppId: currentAppId,
            fallbackUserId: currentUserId,
          });
          const supportToken = getAccessToken();
          const response = await fetch(`${getSupportApiBaseUrl(api, config)}/api/modules/workspace_support/create_support_request`, {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              ...(supportToken ? { Authorization: `Bearer ${supportToken}` } : {}),
            },
            body: JSON.stringify(buildSupportRequestPayload({
              message: supportMessage,
              appId: currentAppId || supportScope.appId,
              severity: 'low',
              pageUrl: window.location.href,
              pageTitle: 'Chat session',
              conversationTranscript,
            })),
          });
          if (!response.ok) throw new Error(`Support request failed with ${response.status}`);
          const created = await response.json();
          const requestId = created?.request_id || created?.request?.request_id || created?.result?.request_id || created?.data?.request_id;
          const createdAppId =
            created?.app_id ||
            created?.subject_app_id ||
            created?.request?.app_id ||
            created?.request?.subject_app_id ||
            created?.result?.app_id ||
            created?.result?.subject_app_id ||
            created?.data?.app_id ||
            created?.data?.subject_app_id ||
            supportScope.appId ||
            currentAppId;
          if (requestId) {
            navigate(buildUserSupportPath({ requestId, appId: createdAppId }));
            return;
          }
          throw new Error('Support request response had no request ID');
        } catch (_) {
          setMessagesWithLogging(prev => [...prev, {
            id: `support-error-${Date.now()}`,
            sender: 'agent',
            agentName: 'Support',
            content: 'Your support request could not be sent. Please try again.',
            isStreaming: false,
          }]);
        }
        return;
      }

      // Handle UI tool responses for the dynamic UI system
      if (action.type === 'tool_call_response') {
        // Keep the review available until the server accepts this decision.
        if (action.tool_call_id) {
          const mode = conversationModeRef.current;
          const chatId = mode === 'ask' ? activeGeneralChatIdRef.current : currentChatIdRef.current;
          const stillHere = () => mode === conversationModeRef.current
            && chatId === (mode === 'ask' ? activeGeneralChatIdRef.current : currentChatIdRef.current);
          let failure = null;
          try {
            await submitToolCallResponse(action.tool_call_id, action.response, {
              baseUrl: api?.getHttpBaseUrl?.(), token: getAccessToken(),
            });
          } catch (error) {
            failure = error.message;
          }
          if (!stillHere()) return false;
          if (failure) {
            // Keep a failed approval on its own card. A broadcast also reaches other chat surfaces.
            if (action.payload?.component_type === 'ApprovalCard' && (action.payload.display || 'inline') === 'inline') {
              setMessagesWithLogging(prev => !stillHere() ? prev : prev.map(message => {
                const tool = message.toolCall;
                if (tool?.tool_call_id !== action.tool_call_id || tool.payload?.review_id !== action.payload.review_id
                    || message.tool_call_completed || tool.response_available === false) return message;
                return patchToolCallMessage(message, action.tool_call_id, { error: failure });
              }));
              return false;
            }
            dynamicUIHandler.notifyUIUpdate({
              type: 'ui.update', tool_call_id: action.tool_call_id, patch: { error: failure },
            });
            setMessagesWithLogging(prev => [...prev, {
              id: `ui-response-error-${Date.now()}`, sender: 'system', agentName: 'System',
              content: failure, isStreaming: false,
            }]);
            return false;
          }
        }

        // Read-only restored artifacts have no response ID and only close locally.
        if (lastArtifactEventRef.current && (!action.tool_call_id || action.tool_call_id === lastArtifactEventRef.current)) {
          setIsSidePanelOpen(false);
          if (dispatchSurfaceAction) {
            dispatchSurfaceAction({ type: 'ARTIFACT_CLEARED' });
          }
          artifactRevisionRef.current += 1;
          lastArtifactEventRef.current = null;
          artifactAutoClearRef.current = true;
          setCurrentArtifactMessages([]);
          // Clear persisted artifact cache for this chat
          if (currentChatId) {
            clearStoredArtifactState(currentChatId);
          }
        }
        return true;
      }
      
      // Handle other agent action types
    // console.debug('Agent action handled through workflow system');
      // Other response types will come through WebSocket from backend
    } catch (error) {
      console.error('❌ Error handling agent action:', error);
    }
  };

  const handleAppClick = () => {
  // console.debug('Navigate to App');
  };

  const handleNotificationClick = () => {
  // console.debug('Show notifications');
  };

  const emitLocalArtifactEvent = useCallback((event) => {
    try {
      if (!event || !event.tool_name) {
        return;
      }
      dynamicUIHandler.notifyUIUpdate(event);
    } catch (err) {
      console.warn('⚠️ Failed to emit local artifact event', err);
    }
  }, []);

  const { handleHeaderAction } = useEmbeddedViewController({
    conversationMode,
    isSidePanelOpen,
    layoutMode,
    currentArtifactMessages,
    viewArtifactSnapshotRef,
    handleConversationModeChange,
    emitLocalArtifactEvent,
    queryEmbeddedView,
    embeddedViewHandledRef,
    isInWidgetMode,
    setIsInWidgetMode,
    locationPathname: location.pathname,
    locationSearch: location.search,
    navigate,
    logout,
  });

  const handleReturnToChat = useCallback(() => {
    navigate('/chat');
  }, [navigate]);

  const toggleWidgetChatMinimized = useCallback(() => {
    setWidgetChatMinimized(prev => !prev);
  }, []);

  useChatArtifactLayoutEffects({
    hasArtifactContent: currentArtifactMessages.length > 0,
    hasLiveArtifactContent: currentArtifactMessages.some(message => !message.toolCall?.restored),
    connectionStatus,
    currentChatId,
    chatExists,
    artifactRestoredOnceRef,
    conversationMode,
    currentWorkflowName,
    restoreStoredArtifactForChat,
    layoutMode,
    setLayoutMode,
    setIsMobileView,
    setForceOverlay,
    widgetOverlayOpen,
    setWidgetOverlayOpen,
    isSidePanelOpen,
    setIsSidePanelOpen,
    isMobileView,
    mobileDrawerState,
    setMobileDrawerState,
    setHasUnseenArtifact,
    hasUnseenChat,
    setHasUnseenChat,
    forceOverlay,
    isInWidgetMode,
    widgetChatMinimized,
    setWidgetChatMinimized,
  });

  const toggleSidePanel = () => {
    if (layoutMode === 'view') {
      exitViewMode();
      return;
    }
    setIsSidePanelOpen((open) => {
      const next = !open;
      
      // Update fluid layout state
      if (next) {
        // Opening artifact - switch to split view
        setLayoutMode('split');
      } else {
        // Closing artifact - back to full chat
        setLayoutMode('full');
      }

      if (isMobileView) {
        setMobileDrawerState(next ? 'expanded' : 'peek');
      }
      
      if (next && currentArtifactMessages.length === 0 && artifactCacheValidRef.current) {
        artifactCacheValidRef.current = restoreStoredArtifactForChat(currentChatId, currentWorkflowName);
      }
      
      return next;
    });
  };

  // Only show artifact toggle in workflow mode (Ask mode has no artifacts)
  const artifactToggleHandler = conversationMode === 'ask'
    ? null
    : isInWidgetMode
      ? handleReturnToChat
      : (isMobileView
          ? () => {
              if (layoutMode === 'view') {
                exitViewMode();
                return;
              }
              const opening = mobileDrawerState !== 'expanded';
              setIsSidePanelOpen(opening);
              setMobileDrawerState(opening ? 'expanded' : 'peek');
            }
          : toggleSidePanel);

  const artifactToggleLabel = conversationMode === 'ask'
    ? undefined
    : isInWidgetMode
      ? 'Return to chat'
      : (isMobileView ? 'Artifact drawer' : undefined);

  const pendingComposerInputToolCall = findPendingComposerInputRequestToolCall(messages);
  const activeThinkingMessage = [...messages].reverse().find(message => message?.isThinking);
  const activeThinkingAgent = activeThinkingMessage?.agentName;
  const progressScope = { mode: conversationMode, chatId: currentChatId, workflowName: currentWorkflowName };
  const workflowProgress = getChatStatusProgress(chatStatusProgress, progressScope);
  const isWorking = loading || Boolean(activeThinkingMessage) || Boolean(workflowProgress);
  const waitingForInput = Boolean(pendingHarnessDecision || pendingWorkflowReply || pendingComposerInputToolCall);
  const workflowSendDisabled = conversationMode === 'workflow' && (sendingWorkflowInput || (Boolean(currentChatId) && isWorking && !waitingForInput));
  useEffect(() => {
    const scope = { mode: conversationMode, chatId: currentChatId, workflowName: currentWorkflowName };
    setChatStatusProgress(current => {
      const mustClear = connectionStatus !== 'connected' || waitingForInput
        || failedWorkflowRetry.available || workflowCompleted
        || (current.progress && !getChatStatusProgress(current, scope));
      return mustClear ? clearChatStatusProgress(current, scope) : current;
    });
  }, [connectionStatus, waitingForInput, failedWorkflowRetry.available, workflowCompleted, conversationMode, currentChatId, currentWorkflowName]);
  const chatStatus = {
    phase: pendingHarnessDecision || pendingWorkflowReply || pendingComposerInputToolCall
      ? 'waiting'
      : failedWorkflowRetry.available
        ? 'error'
        : workflowCompleted
          ? 'complete'
          : isWorking
            ? 'working'
            : 'idle',
    detail: pendingHarnessDecision
      ? 'Choose the next step'
      : pendingWorkflowReply || pendingComposerInputToolCall
        ? 'Reply to continue'
        : isWorking
          ? activeThinkingAgent && activeThinkingAgent !== 'Agent'
            ? `${activeThinkingAgent} is working`
            : 'Processing your request'
          : '',
    totalTokens: chatStatusUsage.scopeKey === statusScopeKey ? chatStatusUsage.totalTokens : null,
    progress: isWorking && !waitingForInput && !failedWorkflowRetry.available && !workflowCompleted ? workflowProgress : null,
  };

  const handleViewWidgetAsk = useCallback(() => {
    setWidgetOverlayOpen(false);
    handleConversationModeChange('ask');
  }, [handleConversationModeChange, setWidgetOverlayOpen]);

  const handleViewWidgetWorkflow = useCallback(() => {
    setWidgetOverlayOpen(false);
    handleConversationModeChange('workflow');
  }, [handleConversationModeChange, setWidgetOverlayOpen]);

  const handleOpenViewWidget = useCallback(() => {
    setWidgetOverlayOpen(true);
  }, [setWidgetOverlayOpen]);

  const handleCloseViewWidget = useCallback(() => {
    setWidgetOverlayOpen(false);
  }, [setWidgetOverlayOpen]);

  const viewPermissionsBreakdown = (message) => {
    setCurrentArtifactMessages([message]);
    setIsSidePanelOpen(true);
    if (isMobileView) setMobileDrawerState('expanded');
    else setLayoutMode('split');
  };

  const viewWidgetChatContent = (
    <ChatInterface
      messages={messages}
      onSendMessage={sendMessage}
      loading={loading}
      onAgentAction={handleAgentAction}
      connectionStatus={connectionStatus}
      chatStatus={chatStatus}
      transportType={transportType}
      workflowName={currentWorkflowName}
      modelPicker={refinementModelPicker || workflowModel.picker}
      modelSaving={workflowModel.saving || waitingForRefinementModel}
      composerValue={composerDraft}
      onComposerChange={changeDraft}
      rejectedDraft={recoveredWorkflowDraft}
      sendDisabled={workflowSendDisabled}
      waitingForConnection={waitingForWorkflowSocket || waitingForLinkedAsk || waitingForSavedAsk}
      structuredOutputs={getWorkflow(currentWorkflowName)?.structuredOutputs || {}}
      startupMode={workflowConfig?.getWorkflowConfig(currentWorkflowName)?.startup_mode}
      onRetry={retryConnection}
      conversationMode={conversationMode}
      onConversationModeChange={handleConversationModeChange}
      onStartGeneralChat={handleStartGeneralChat}
      generalChatSummary={generalChatSummary}
      isOnChatPage={false}
      generalSessionsLoading={generalSessionsLoading}
      showAskHistoryMenu={false}
      showHistoryMenu={false}
      hideHeader={true}
      disableMobileShellChrome={true}
      plainContainer={true}
      chatTheme={chatTheme}
      appDisplayName={resolvedAppDisplayName}
      artifactContext={currentArtifactContext}
      onArtifactAction={sendArtifactAction}
      onViewPermissionsBreakdown={viewPermissionsBreakdown}
      actionStatusMap={actionStatusMap}
      pendingComposerInputToolCall={pendingComposerInputToolCall}
      pendingComposerReply={pendingWorkflowReply}
      onPendingComposerInputSkip={handlePendingComposerInputSkip}
      pendingHarnessDecision={pendingHarnessDecision}
      pendingHarnessDecisionBusy={pendingHarnessDecisionBusy}
      pendingHarnessDecisionError={pendingHarnessDecisionError}
      failedWorkflowRetry={failedWorkflowRetry.available ? failedWorkflowRetry : null}
      onPendingHarnessDecisionAction={handlePendingHarnessDecisionAction}
    />
  );

  const viewWidget = isViewMode ? (
    <ChatPageViewWidget
      widgetOverlayOpen={widgetOverlayOpen}
      onOpen={handleOpenViewWidget}
      onClose={handleCloseViewWidget}
      brandLogoSrc={brandLogoSrc}
      onBrandImageError={event => applyBrandImageFallback(event, getBrandLogoSrc({ branding: { name: chatTheme?.branding?.name } }))}
      appDisplayName={resolvedAppDisplayName}
      onAskClick={handleViewWidgetAsk}
      onWorkflowClick={handleViewWidgetWorkflow}
      chatContent={viewWidgetChatContent}
    />
  ) : null;

  const mobileChatPaddingBottomClass = 'pb-[calc(env(safe-area-inset-bottom,0px)+0.5rem)]';
  const mobileChatTopMarginClass = 'mt-0';

  const isChatPageSurface = isPrimaryChatRoute && !isInWidgetMode && !isViewMode;
  const showAskHistorySidebar = isChatPageSurface && !isMobileView && conversationMode === 'ask';
  const showWorkflowHistorySidebar = false;
  const showMobileAskHistoryMenu = isChatPageSurface && isMobileView && conversationMode === 'ask';
  const showMobileWorkflowHistoryMenu = false;
  const showMobileHistoryMenu = showMobileAskHistoryMenu || showMobileWorkflowHistoryMenu;
  const mobileHistoryLabel = conversationMode === 'workflow' ? 'Workflows' : 'Chats';

  useEffect(() => {
    if (!showMobileHistoryMenu && isAskHistoryDrawerOpen) {
      setIsAskHistoryDrawerOpen(false);
    }
  }, [showMobileHistoryMenu, isAskHistoryDrawerOpen]);

  useEffect(() => {
    if (!isAskHistoryDrawerOpen) {
      return undefined;
    }
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    return () => {
      document.body.style.overflow = previous;
    };
  }, [isAskHistoryDrawerOpen]);

  const currentWorkflowConfig = workflowConfig?.getWorkflowConfig(currentWorkflowName) || {};
  const uiStartupMode = currentWorkflowConfig?.startup_mode;

  const handlePendingTransitionNavigate = useCallback(
    async (option_id = null, contextVariables = {}) => {
      if (!pendingTransitionId) return false;

      // workflow_complete is a client-terminal transition — dismiss the overlay
      // without hitting the backend. The run is already finished.
      if (pendingTransitionId === 'workflow_complete') {
        setPendingTransitionId(null);
        setPendingTransitionContext({});
        return true;
      }

      const callerContext = { ...(contextVariables || {}) };
      const resolvedAppId = (
        appId ||
        user?.app_id ||
        config?.chat?.defaultAppId ||
        config?.appId ||
        config?.app_id ||
        'default'
      );
      const resolvedUserId = user?.id || user?.user_id || user?.email || null;

      try {
        const res = await authFetch('/api/transitions/resolve', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            transition_id: pendingTransitionId,
            source_chat_id: currentChatId || null,
            option_id,
            context_variables: callerContext,
            app_id: resolvedAppId,
            user_id: resolvedUserId,
          }),
        }, { auth });

        if (!res.ok) {
          const err = await res.json().catch(() => ({ detail: res.statusText }));
          throw new Error(err.detail || 'Failed to resolve transition');
        }

        const data = await res.json();
        const closeActiveWorkflowConnection = () => {
          try {
            const activeWs = wsRef.current;
            if (activeWs && typeof activeWs.close === 'function') {
              activeWs.close();
            }
          } catch {}
          wsRef.current = null;
          setWs(null);
          validatedChatIdRef.current = null;
          queryResumeHandledRef.current = null;
        };

        if (data.resolution_type === 'transition' && data.transition?.id) {
          setPendingTransitionContext(data.context_variables ?? callerContext);
          setPendingTransitionId(data.transition.id);
          return true;
        }

        if (data.resolution_type === 'workflow' && data.chat_id && data.workflow_id) {
          const resolvedWorkflowId = resolveKnownWorkflowName(data.workflow_id) || data.workflow_id;
          closeActiveWorkflowConnection();
          setPendingTransitionId(null);
          setPendingTransitionContext({});
          setCurrentChatId(data.chat_id);
          setActiveChatId(data.chat_id);
          currentWorkflowNameRef.current = resolvedWorkflowId;
          setCurrentWorkflowName(resolvedWorkflowId);
          setActiveWorkflowName(resolvedWorkflowId);
          rememberWorkflowChatSession(data.chat_id, resolvedWorkflowId);
          workflowReplayPendingRef.current = false;
          setWorkflowCompleted(false);
          setCompletionData(null);
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          setConversationMode('workflow');
          const chatParams = new URLSearchParams({
            mode: 'workflow',
            workflow: String(resolvedWorkflowId),
            chat_id: String(data.chat_id),
          });
          navigate(`/chat?${chatParams.toString()}`);
          return true;
        }

        if (data.resolution_type === 'chat_session' && data.chat_id && data.workflow_id) {
          const resolvedWorkflowId = resolveKnownWorkflowName(data.workflow_id) || data.workflow_id;
          closeActiveWorkflowConnection();
          setPendingTransitionId(null);
          setPendingTransitionContext({});
          setCurrentChatId(data.chat_id);
          setActiveChatId(data.chat_id);
          currentWorkflowNameRef.current = resolvedWorkflowId;
          setCurrentWorkflowName(resolvedWorkflowId);
          setActiveWorkflowName(resolvedWorkflowId);
          rememberWorkflowChatSession(data.chat_id, resolvedWorkflowId);
          workflowReplayPendingRef.current = false;
          setWorkflowCompleted(false);
          setCompletionData(null);
          setConnectionInitialized(false);
          connectionInProgressRef.current = false;
          setConversationMode('workflow');
          const chatParams = new URLSearchParams({
            mode: 'workflow',
            workflow: String(resolvedWorkflowId),
            chat_id: String(data.chat_id),
          });
          navigate(`/chat?${chatParams.toString()}`);
          return true;
        }

        throw new Error('Transition resolution returned an unsupported response');
      } catch (err) {
        // TransitionScreen's resolve funnel turns a rejection into its error
        // state; returning false here left the user on a dead button.
        console.error('❌ [ChatPage] transition resolution failed:', err);
        throw err;
      }
    },
    [
      appId,
      auth,
      config,
      navigate,
      pendingTransitionId,
      connectionInProgressRef,
      currentChatId,
      currentWorkflowNameRef,
      rememberWorkflowChatSession,
      resolveKnownWorkflowName,
      setActiveChatId,
      setActiveWorkflowName,
      setCompletionData,
      setConnectionInitialized,
      setConversationMode,
      setCurrentChatId,
      setCurrentWorkflowName,
      setWorkflowCompleted,
      user,
      workflowReplayPendingRef,
    ]
  );

  const chatInterface = (
    <ErrorBoundary fallback={<ChatInterfaceErrorFallback onRetry={() => window.location.reload()} />}>
      <ChatInterface
        messages={messages}
        onSendMessage={sendMessage}
        loading={loading}
        onAgentAction={handleAgentAction}
        onArtifactToggle={artifactToggleHandler}
        artifactToggleLabel={artifactToggleLabel}
        connectionStatus={connectionStatus}
        chatStatus={chatStatus}
        transportType={transportType}
        workflowName={currentWorkflowName}
        modelPicker={refinementModelPicker || workflowModel.picker}
        modelSaving={workflowModel.saving || waitingForRefinementModel}
        composerValue={composerDraft}
        onComposerChange={changeDraft}
        rejectedDraft={recoveredWorkflowDraft}
        sendDisabled={workflowSendDisabled}
        waitingForConnection={waitingForWorkflowSocket || waitingForLinkedAsk || waitingForSavedAsk}
        structuredOutputs={getWorkflow(currentWorkflowName)?.structuredOutputs || {}}
        startupMode={uiStartupMode}
        onRetry={retryConnection}
        onBrandClick={undefined}
        conversationMode={conversationMode}
        onConversationModeChange={handleConversationModeChange}
        modeTogglePending={modeChangePending || waitingForLinkedAsk}
        onStartGeneralChat={handleStartGeneralChat}
        generalChatSummary={generalChatSummary}
        isOnChatPage={isChatPageSurface}
        generalSessionsLoading={generalSessionsLoading}
        showAskHistoryMenu={showMobileAskHistoryMenu}
        onAskHistoryToggle={() => setIsAskHistoryDrawerOpen((prev) => !prev)}
        showHistoryMenu={showMobileHistoryMenu}
        onHistoryToggle={() => setIsAskHistoryDrawerOpen((prev) => !prev)}
        historyMenuLabel={mobileHistoryLabel}
              chatTheme={chatTheme}
              appDisplayName={resolvedAppDisplayName}
              artifactContext={currentArtifactContext}
              onArtifactAction={sendArtifactAction}
              onViewPermissionsBreakdown={viewPermissionsBreakdown}
        actionStatusMap={actionStatusMap}
        pendingComposerInputToolCall={pendingComposerInputToolCall}
        pendingComposerReply={pendingWorkflowReply}
        onPendingComposerInputSkip={handlePendingComposerInputSkip}
        pendingHarnessDecision={pendingHarnessDecision}
        pendingHarnessDecisionBusy={pendingHarnessDecisionBusy}
        pendingHarnessDecisionError={pendingHarnessDecisionError}
        failedWorkflowRetry={failedWorkflowRetry.available ? failedWorkflowRetry : null}
        onPendingHarnessDecisionAction={handlePendingHarnessDecisionAction}
        hasUnseenArtifact={hasUnseenArtifact}
      />
    </ErrorBoundary>
  );


  // Widget mode has its own UI (persistent widget on non-ChatPage routes), so render that
  if (isInWidgetMode) {
    if (widgetChatMinimized) {
      return (
        <div className="fixed right-4 bottom-4 z-50 widget-safe-bottom">
          <button
            type="button"
            onClick={toggleWidgetChatMinimized}
            className="group relative w-20 h-20 rounded-2xl bg-gradient-to-br from-primary to-secondary shadow-[0_8px_32px_rgba(15,23,42,0.6)] border-2 border-primary/50 hover:shadow-[0_16px_48px_rgba(51,240,250,0.4)] hover:scale-105 transition-all duration-300 flex items-center justify-center"
            title="Expand chat"
          >
            <div className="absolute inset-0 rounded-2xl bg-gradient-to-br from-primary/20 to-transparent opacity-0 group-hover:opacity-100 transition-opacity"></div>
            <img 
              src={brandLogoSrc} 
              alt=""
              aria-hidden="true"
              className="w-11 h-11 relative z-10 group-hover:scale-110 transition-transform"
              onError={event => applyBrandImageFallback(event, getBrandLogoSrc({ branding: { name: chatTheme?.branding?.name } }))}
            />
          </button>
        </div>
      );
    }

    return (
      <div className="fixed right-4 bottom-4 z-50 flex flex-col items-end gap-0 pointer-events-none widget-safe-bottom">
        <button
          type="button"
          onClick={toggleWidgetChatMinimized}
          className="pointer-events-auto relative group mb-[-1px] z-20"
          title="Minimize chat"
        >
          <div className="w-32 h-8 rounded-t-2xl bg-gradient-to-r from-primary/40 to-secondary/40 border-t border-l border-r border-primary/40 backdrop-blur-sm flex items-center justify-center group-hover:from-primary/60 group-hover:to-secondary/60 transition-all">
            <svg className="w-5 h-5 text-primary group-hover:text-white transition-colors" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth="2.5">
              <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
            </svg>
          </div>
        </button>
        <div className="pointer-events-auto w-[26rem] max-w-[calc(100vw-2.5rem)] h-[50vh] md:h-[70vh] min-h-[360px]">
          <div className="h-full">
            {chatInterface}
          </div>
        </div>
      </div>
    );
  }

  return (
    <div
      className="relative flex flex-col h-screen min-h-screen overflow-hidden"
      data-chat-workspace=""
      style={chatPageShellStyle}
    >
      {showInitSpinner && (
        // Make the overlay visually blocking but non-interactive so background UI can still receive events
        <div className="fixed inset-0 flex items-center justify-center bg-black/20 backdrop-blur-sm z-50 pointer-events-none">
          <div className="pointer-events-auto">
            <LoadingSpinner />
          </div>
        </div>
      )}
      {pendingTransitionId && (
        <TransitionScreen
          transitionId={pendingTransitionId}
          onNavigate={handlePendingTransitionNavigate}
          context={pendingTransitionContext}
        />
      )}
      {chatBackgroundSrc && (
        <img src={chatBackgroundSrc} alt="" className="z-[-10] fixed sm:-w-auto w-full h-full top-0 object-cover" />
      )}
      <Header 
        user={user}
        chatTheme={chatTheme}
        themeLoading={themeLoading}
        onNotificationClick={handleNotificationClick}
        onAction={handleHeaderAction}
      />
      
      {/* Main content area that fills remaining screen height - no scrolling */}
      <div
        className={`flex-1 flex flex-col min-h-0 overflow-hidden ${mainPaddingClass}`}
        style={mainContentStyle}
      >{/* Padding for header */}
        <div className={isMobileView
          ? `relative flex flex-1 min-h-0 flex-col ${mobileChatTopMarginClass} ${mobileChatPaddingBottomClass}`
          : 'flex flex-1 min-h-0 gap-4 px-3 md:px-6 pt-5 pb-4 items-stretch'}>
          {showAskHistorySidebar && (
            <AskHistorySidebar
              sessions={generalChatSessions}
              activeChatId={activeGeneralChatId}
              loading={generalSessionsLoading}
              onSelectChat={handleSelectGeneralChat}
              onStartNewChat={handleStartGeneralChat}
              onRefresh={handleRefreshGeneralSessions}
              onClear={handleClearGeneralSessions}
              onDeleteSession={handleDeleteGeneralSession}
            />
          )}
          <div key="conversation-workspace" className={isMobileView
            ? 'relative flex-1 min-h-0'
            : 'flex-1 min-w-0 min-h-0 -my-2 h-[calc(100%+1rem)]'}>
            <FluidChatLayout
              conversationMode={conversationMode}
              layoutMode={effectiveLayoutMode}
              isMobile={isMobileView}
              mobileDrawerState={conversationMode === 'workflow' ? mobileDrawerState : 'hidden'}
              onMobileDrawerStateChange={setMobileDrawerState}
              onArtifactClose={() => {
                setMobileDrawerState('peek');
                setIsSidePanelOpen(false);
              }}
              onExitView={exitViewMode}
              onLayoutChange={setLayoutMode}
              isArtifactAvailable={true}
              hasActiveChat={!!currentChatId}
              onToggleArtifact={() => {
                if (layoutMode === 'full') {
                  setLayoutMode('split');
                  setIsSidePanelOpen(true);
                } else {
                  setLayoutMode('full');
                  setIsSidePanelOpen(false);
                }
              }}
              onToggleChat={() => {
                if (layoutMode === 'minimized') {
                  setLayoutMode('split');
                }
              }}
              chatContent={chatInterface}
              artifactContent={
                <ErrorBoundary fallback={<ArtifactErrorFallback onRetry={() => setLayoutMode('full')} />}>
                  <ArtifactPanel
                    onClose={toggleSidePanel}
                    isMobile={isMobileView}
                    isEmbedded={isMobileView}
                    viewMode={isViewMode}
                    onExitView={exitViewMode}
                    onExpand={() => {
                      viewArtifactSnapshotRef.current = {
                        layoutMode, isOpen: isSidePanelOpen,
                      };
                      setLayoutMode('view');
                      setIsSidePanelOpen(true);
                    }}
                    messages={currentArtifactMessages}
                    loading={artifactPanelLoading}
                    chatId={currentChatId}
                    workflowName={currentWorkflowName}
                    chatTheme={chatTheme}
                    onArtifactAction={sendArtifactAction}
                    actionStatusMap={actionStatusMap}
                    floatingWidget={viewWidget}
                  />
                </ErrorBoundary>
              }
            />
          </div>
          {showMobileHistoryMenu && (
            <MobileAskHistoryDrawer
              mode={conversationMode}
              open={isAskHistoryDrawerOpen}
              sessions={conversationMode === 'workflow' ? workflowSessions : generalChatSessions}
              activeChatId={conversationMode === 'workflow' ? (activeChatId || currentChatId) : activeGeneralChatId}
              loading={conversationMode === 'workflow' ? workflowSessionsLoading : generalSessionsLoading}
              onSelectChat={handleSelectGeneralChat}
              onSelectWorkflow={handleSelectWorkflowSession}
              onStartNewChat={handleStartGeneralChat}
              onStartEntryWorkflow={() => handleConversationModeChange('workflow')}
              onRefresh={conversationMode === 'workflow' ? handleRefreshWorkflowSessions : handleRefreshGeneralSessions}
              onClear={conversationMode === 'workflow' ? handleClearWorkflowSessions : handleClearGeneralSessions}
              onDeleteSession={conversationMode === 'ask' ? handleDeleteGeneralSession : undefined}
              onClose={() => setIsAskHistoryDrawerOpen(false)}
            />
          )}
        </div>
      </div>
      {!isMobileView && <Footer />}

    </div>
  );
};

export default ChatPage;
