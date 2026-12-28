import React, { useState, useEffect, useRef, useCallback } from 'react';
import { useNavigate } from 'react-router-dom';
import { useChatUI } from '../../context/ChatUIContext';
import ChatInterface from './ChatInterface';
import useTheme from '../../styles/useTheme';
import {
  applyBrandImageFallback,
  getBrandLogoSrc,
} from '../../styles/brandAssets';
import { authFetch } from '../../adapters/api';
import { useWidgetAskWS } from '../../hooks/useWidgetAskWS';
import { applyChatUsageDelta, emptyChatStatusUsage, resetChatStatusRun } from '../../pages/chatStatusUsage';
import {
  buildSupportConversationTranscript,
  buildSupportRequestPayload,
  buildUserSupportPath,
  getSupportApiBaseUrl,
  resolveSupportRequestScope,
  shouldOfferHumanSupport,
  supportTrace,
  supportWarn,
} from '../../utils/supportLinks';
import {
  getStoredActiveWorkflowName,
  getStoredWorkflowChatId,
  setStoredActiveChatId,
  setStoredActiveWorkflowName,
  setStoredWorkflowChatId,
} from '../../session/chatSessionStorage';

/**
 * PersistentChatWidget - Floating chat widget in bottom-right corner.
 *
 * Always runs in ask/general mode — the widget is for quick questions and
 * page-contextual help on any route. Workflow sessions live in the full
 * ChatPage; the widget never enters workflow mode.
 *
 * The widget maintains its own WebSocket connection (separate chat_id from any
 * workflow session) so it works independently of ChatPage. The connection is
 * established lazily on first open and stays alive for the page session.
 *
 * Header:
 * - Left 🧠 button: opens full ChatPage in ask mode
 * - Right logo: "Back to workspace" — only shown when a workflow session exists
 * - ? button: opens the operator support form
 *
 * Ask session persistence:
 * - activeGeneralChatId is stored in localStorage via setStoredActiveGeneralChatId
 * - On next page load the widget resumes the same general chat via chat.enter_general_mode
 */
const PersistentChatWidget = ({
  suppressed = false,
  workflowName,
  pageContext = null,
  pagePath = null,
  freshStartPath = null,
  supportModule = 'workspace_support',
}) => {
  const {
    setConversationMode,
    activeWorkflowName,
    setActiveChatId,
    setActiveWorkflowName,
    activeGeneralChatId,
    setActiveGeneralChatId,
    askMessages,
    setAskMessages,
    unreadChatCount,
    setUnreadChatCount,
    isChatOverlayOpen,
    setIsChatOverlayOpen: setIsExpanded,
    api,
    auth,
    user,
    config,
  } = useChatUI();
  const isExpanded = isChatOverlayOpen && !suppressed;
  const navigate = useNavigate();

  const [wsEnabled, setWsEnabled] = useState(false);
  const [inSupportMode, setInSupportMode] = useState(false);
  const [supportMessage, setSupportMessage] = useState('');
  const [supportSent, setSupportSent] = useState(false);
  const [supportError, setSupportError] = useState(null);
  const [supportLoading, setSupportLoading] = useState(false);
  const [statusUsage, setStatusUsage] = useState(emptyChatStatusUsage);

  // Resolve identity from ChatUIProvider context
  const resolvedAppId = user?.app_id || config?.appId || config?.app_id || null;
  const resolvedUserId = user?.id || user?.user_id || user?.sub || null;
  const [widgetIdentity, setWidgetIdentity] = useState({
    appId: resolvedAppId,
    userId: resolvedUserId,
    sourceAppId: resolvedAppId,
    sourceUserId: resolvedUserId,
  });
  const identityMatches = widgetIdentity.sourceAppId === resolvedAppId && widgetIdentity.sourceUserId === resolvedUserId;
  const effectiveAppId = resolvedAppId || (identityMatches ? widgetIdentity.appId : null);
  const effectiveUserId = resolvedUserId || (identityMatches ? widgetIdentity.userId : null);
  const { theme: chatTheme } = useTheme(resolvedAppId);
  const brandLogoSrc = getBrandLogoSrc(chatTheme);
  const assistantName = config?.appName || chatTheme?.branding?.name || 'Assistant';

  useEffect(() => {
    let cancelled = false;
    if (effectiveAppId && effectiveUserId) return () => {};

    resolveSupportRequestScope({
      api,
      auth,
      config,
      user,
      fallbackAppId: resolvedAppId,
      fallbackUserId: resolvedUserId,
    }).then((scope) => {
      if (cancelled) return;
      setWidgetIdentity({
        appId: scope.appId || resolvedAppId,
        userId: scope.userId || resolvedUserId,
        sourceAppId: resolvedAppId,
        sourceUserId: resolvedUserId,
      });
    });

    return () => {
      cancelled = true;
    };
  }, [api, auth, config, effectiveAppId, effectiveUserId, resolvedAppId, resolvedUserId, user]);

  // Enable the WS connection the first time the widget is opened (stays alive after)
  useEffect(() => {
    if (isExpanded && !wsEnabled) setWsEnabled(true);
  }, [isExpanded, wsEnabled]);

  const pendingWidgetSendsRef = useRef([]);
  const [pendingSendCount, setPendingSendCount] = useState(0);
  const clearPendingSends = useCallback(() => {
    pendingWidgetSendsRef.current = [];
    setPendingSendCount(0);
  }, []);
  useEffect(clearPendingSends, [clearPendingSends, effectiveAppId, effectiveUserId]);
  useEffect(() => {
    setStatusUsage(emptyChatStatusUsage());
  }, [effectiveAppId, effectiveUserId]);
  useEffect(() => {
    setStatusUsage(current => current.scopeKey === (activeGeneralChatId ? `ask:${activeGeneralChatId}` : null)
      ? current : resetChatStatusRun(current, { mode: 'ask', chatId: activeGeneralChatId }));
  }, [activeGeneralChatId]);

  const handleUsageDelta = useCallback((payload) => {
    setStatusUsage(current => applyChatUsageDelta(current, { mode: 'ask', chatId: payload.chat_id }, payload));
  }, []);

  // Widget's own WS connection in ask/general mode.
  const {
    send: wsSend, status: wsStatus, isAgentTyping, generalModeReady,
    historyStatus, retryHistory, retryConnection, startNewConversation, selectingNew, getQueueScope,
  } = useWidgetAskWS({
    api,
    appId: effectiveAppId,
    userId: effectiveUserId,
    workflowName: null,
    activeGeneralChatId,
    setActiveGeneralChatId,
    messages: askMessages,
    setMessages: setAskMessages,
    getPendingMessageIds: (gid, pendingScope) => pendingWidgetSendsRef.current
      .filter(message => message.generalChatId === pendingScope || message.generalChatId === gid)
      .map(message => message.id),
    onConversationAcknowledged: (gid, pendingScope) => {
      pendingWidgetSendsRef.current = pendingWidgetSendsRef.current.map(message =>
        message.generalChatId === pendingScope ? { ...message, generalChatId: gid } : message);
      setAskMessages(previous => {
        const ids = new Set(previous.map(message => message.id));
        return [...previous, ...pendingWidgetSendsRef.current
          .filter(message => message.generalChatId === gid && !ids.has(message.id))
          .map(message => message.optimistic)];
      });
    },
    onUsageDelta: handleUsageDelta,
    enabled: wsEnabled,
    pageContext,
    pagePath,
  });
  const hasPendingCurrentSends = pendingSendCount > 0 && pendingWidgetSendsRef.current.some(message =>
    message.generalChatId === getQueueScope());
  const statusPhase = historyStatus === 'error'
    ? 'error'
    : selectingNew || (wsStatus === 'connected' && !generalModeReady) || isAgentTyping || hasPendingCurrentSends
      ? 'working'
      : 'idle';
  const statusDetail = historyStatus === 'error'
    ? 'Conversation history unavailable'
    : selectingNew
      ? 'Starting a new conversation'
      : wsStatus === 'connected' && !generalModeReady
        ? 'Loading conversation'
        : isAgentTyping || hasPendingCurrentSends
          ? 'Assistant is responding'
          : '';
  const runTokens = !selectingNew && activeGeneralChatId && statusUsage.scopeKey === `ask:${activeGeneralChatId}`
    ? statusUsage.totalTokens : null;

  // Server-known workflow session (survives cleared localStorage) so the
  // "Back to workspace" logo button stays reliable across pages and reloads.
  const [serverWorkflowSession, setServerWorkflowSession] = useState(null);
  useEffect(() => {
    if (!isExpanded || !effectiveAppId || !effectiveUserId) return undefined;
    let cancelled = false;
    const params = new URLSearchParams({ app_id: effectiveAppId, user_id: effectiveUserId });
    authFetch(`/api/session/state?${params.toString()}`, {}, config)
      .then((response) => (response.ok ? response.json() : null))
      .then((payload) => {
        if (cancelled) return;
        const snapshot = payload?.session_state || null;
        const workflowId = String(snapshot?.current_workflow_id || '').trim();
        const chatIdFromState = String(snapshot?.current_chat_id || '').trim();
        setServerWorkflowSession(workflowId && chatIdFromState
          ? { workflowName: workflowId, chatId: chatIdFromState }
          : null);
      })
      .catch(() => {
        if (!cancelled) setServerWorkflowSession(null);
      });
    return () => {
      cancelled = true;
    };
  }, [isExpanded, effectiveAppId, effectiveUserId, config]);

  useEffect(() => {
    if (wsStatus !== 'connected' || !generalModeReady || pendingWidgetSendsRef.current.length === 0) {
      return;
    }
    const gid = getQueueScope();
    const pending = pendingWidgetSendsRef.current.filter(message => message.generalChatId === gid);
    pendingWidgetSendsRef.current = pendingWidgetSendsRef.current.filter(message => message.generalChatId !== gid);
    pending.forEach((message) => {
      const sent = message.send(message.text);
      if (!sent) {
        pendingWidgetSendsRef.current.push(message);
      }
    });
    setPendingSendCount(pendingWidgetSendsRef.current.length);
  }, [generalModeReady, getQueueScope, wsStatus]);

  // Every in-progress workflow session this user owns. The widget is ask-only,
  // so this list is the user's route back into any build they have running —
  // not just the one this browser last touched.
  const [workflowSessions, setWorkflowSessions] = useState([]);
  const [showWorkflowPicker, setShowWorkflowPicker] = useState(false);
  useEffect(() => {
    if (!isExpanded || !effectiveAppId || !effectiveUserId) return undefined;
    let cancelled = false;
    authFetch(`/api/sessions/list/${encodeURIComponent(effectiveAppId)}/${encodeURIComponent(effectiveUserId)}`, {}, config)
      .then((response) => (response.ok ? response.json() : null))
      .then((payload) => {
        if (cancelled) return;
        const sessions = Array.isArray(payload?.sessions) ? payload.sessions : [];
        setWorkflowSessions(sessions.filter((session) => session?.chat_id && session?.workflow_name));
      })
      .catch(() => {
        if (!cancelled) setWorkflowSessions([]);
      });
    return () => {
      cancelled = true;
    };
  }, [isExpanded, effectiveAppId, effectiveUserId, config]);

  const storedWorkflowNameForWidget = workflowName || activeWorkflowName || getStoredActiveWorkflowName();
  const storedWorkflowChatIdForWidget = storedWorkflowNameForWidget
    ? getStoredWorkflowChatId({
        appId: effectiveAppId || resolvedAppId,
        userId: effectiveUserId || resolvedUserId,
        workflowName: storedWorkflowNameForWidget,
      })
    : null;
  const resumableWorkflow = storedWorkflowChatIdForWidget
    ? { workflow_name: storedWorkflowNameForWidget, chat_id: storedWorkflowChatIdForWidget }
    : serverWorkflowSession
      ? { workflow_name: serverWorkflowSession.workflowName, chat_id: serverWorkflowSession.chatId }
      : null;
  const hasWorkflowAccess = workflowSessions.length > 0 || Boolean(resumableWorkflow) || Boolean(freshStartPath);

  // Unread badge: count new messages that arrive while the widget is collapsed
  const prevAskLenRef = useRef(null);
  const supportCueInjectedRef = useRef(false);
  useEffect(() => {
    const aLen = Array.isArray(askMessages) ? askMessages.length : 0;
    if (prevAskLenRef.current === null) {
      prevAskLenRef.current = aLen;
      return;
    }
    if (!isExpanded) {
      const delta = aLen - (prevAskLenRef.current ?? aLen);
      if (delta > 0) setUnreadChatCount(prev => prev + delta);
    }
    prevAskLenRef.current = aLen;
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [askMessages?.length]);

  // Programmatic support navigation (e.g. EscalationCard on other pages)
  useEffect(() => {
    if (suppressed) return;
    const handler = () => {
      supportTrace('open_support:event', {
        source: 'window_event',
        resolvedAppId,
        activeGeneralChatId,
      });
      setIsExpanded(false);
      navigate(buildUserSupportPath({ appId: resolvedAppId }));
    };
    window.addEventListener('mozaiks:open_support', handler);
    return () => window.removeEventListener('mozaiks:open_support', handler);
  }, [activeGeneralChatId, navigate, resolvedAppId, suppressed]);

  const handleSendMessage = (message) => {
    const text = message && typeof message === 'object' ? message.content : message;
    if (!text?.trim()) return;
    const wantsHumanSupport = shouldOfferHumanSupport(text);
    const id = `opt_${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;

    // Optimistic — show the user's message immediately
    const optimistic = {
      id,
      sender: 'user',
      agentName: 'You',
      content: text,
      timestamp: new Date().toISOString(),
    };
    setAskMessages(prev => [...prev, optimistic]);

    if (wantsHumanSupport) {
      const transcriptSnapshot = buildSupportConversationTranscript(
        [
          ...(askMessages || []),
          {
            sender: 'user',
            content: text,
          },
        ],
        { includeMessage: text },
      );
      supportTrace('escalation_card:injected', {
        source: 'widget_ask',
        activeGeneralChatId,
        generalModeReady,
        resolvedAppId,
        alreadyInjected: supportCueInjectedRef.current,
        transcriptCount: transcriptSnapshot.length,
      });
      if (!supportCueInjectedRef.current) {
        supportCueInjectedRef.current = true;
        setAskMessages(prev => [
          ...prev,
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
      }
      return;
    }

    // Send via the widget's own WS; queue if the user submits before connect finishes.
    setStatusUsage(current => resetChatStatusRun(current, { mode: 'ask', chatId: activeGeneralChatId }));
    if (wsStatus === 'connected' && generalModeReady && wsSend(text)) return;
    // Keep the originating page context. The sender still checks the live
    // connection and identity when this conversation's history is ready.
    pendingWidgetSendsRef.current.push({ id, text, optimistic, generalChatId: getQueueScope(), send: wsSend });
    setPendingSendCount(pendingWidgetSendsRef.current.length);
    setWsEnabled(true);
  };

  const canLeaveUnavailableHistory = Boolean(activeGeneralChatId) && ['error', 'disconnected'].includes(wsStatus);
  // Start a fresh ask conversation
  const handleNewConversation = () => {
    if (startNewConversation()) {
      supportCueInjectedRef.current = false;
      setStatusUsage(current => resetChatStatusRun(current, { mode: 'ask', chatId: null }));
    }
  };

  // Navigate to full ask ChatPage
  const handleOpenAsk = () => {
    setConversationMode('ask');
    setIsExpanded(false);
    const params = new URLSearchParams({ mode: 'ask', force_ask: '1' });
    if (resolvedAppId) params.set('app_id', resolvedAppId);
    if (activeGeneralChatId) params.set('general_chat_id', activeGeneralChatId);
    if (pageContext) params.set('page_context', pageContext);
    navigate(`/chat?${params.toString()}`);
  };

  // Resume only a complete session from the scoped cache or the owned server list.
  const handleBackToWorkspace = (target = resumableWorkflow) => {
    const resolvedWorkflowName = target?.workflow_name;
    const resolvedChatId = target?.chat_id;
    if (!resolvedWorkflowName || !resolvedChatId) return;

    if (resolvedChatId) {
      setActiveChatId(resolvedChatId);
      setStoredActiveChatId(resolvedChatId);
    }
    if (resolvedWorkflowName) {
      setActiveWorkflowName(resolvedWorkflowName);
      setStoredActiveWorkflowName(resolvedWorkflowName);
      if (resolvedChatId) {
        setStoredWorkflowChatId({
          appId: effectiveAppId || resolvedAppId,
          userId: effectiveUserId || resolvedUserId,
          workflowName: resolvedWorkflowName,
          chatId: resolvedChatId,
        });
      }
    }

    setConversationMode('workflow');
    setIsExpanded(false);
    setShowWorkflowPicker(false);

    const params = new URLSearchParams({ mode: 'workflow' });
    if (resolvedChatId) params.set('chat_id', resolvedChatId);
    if (resolvedWorkflowName) params.set('workflow', resolvedWorkflowName);
    navigate(`/chat?${params.toString()}`);
  };

  // Workflow access requires a resumable session or an app-declared entrypoint.
  const workflowAccessLabel = workflowSessions.length > 1
    ? `Go to a workflow (${workflowSessions.length} running)`
    : workflowSessions.length === 1
      ? `Go to ${workflowSessions[0].workflow_name}`
      : 'Go to workflows';

  const handleWorkflowAccess = () => {
    if (workflowSessions.length > 1) {
      setShowWorkflowPicker((open) => !open);
      return;
    }
    if (workflowSessions.length === 1) {
      handleBackToWorkspace(workflowSessions[0]);
      return;
    }
    if (resumableWorkflow) {
      handleBackToWorkspace();
      return;
    }
    if (freshStartPath) {
      // Start where the app declares builds begin. Routing to bare workflow
      // mode instead would resolve a workflow from stored client state, which
      // lands the user in whichever workflow this browser last touched.
      setIsExpanded(false);
      navigate(freshStartPath);
    }
  };

  // Support form handlers
  const handleOpenSupport = () => {
    supportTrace('support_form:open', {
      source: 'widget_header',
      appId: resolvedAppId,
      activeGeneralChatId,
      pageContext,
    });
    setSupportSent(false);
    setSupportError(null);
    setSupportMessage('');
    setInSupportMode(true);
  };

  const openSupportThread = useCallback((created) => {
    const requestId =
      created?.request_id ||
      created?.request?.request_id ||
      created?.result?.request_id ||
      created?.data?.request_id ||
      null;
    const messageThreadId =
      created?.message_thread_id ||
      created?.request?.message_thread_id ||
      created?.result?.message_thread_id ||
      created?.data?.message_thread_id ||
      null;
    const createdAppId =
      created?.app_id ||
      created?.subject_app_id ||
      created?.request?.app_id ||
      created?.request?.subject_app_id ||
      created?.result?.app_id ||
      created?.result?.subject_app_id ||
      created?.data?.app_id ||
      created?.data?.subject_app_id ||
      resolvedAppId;
    const path = buildUserSupportPath({ requestId, appId: createdAppId });
    supportTrace('support_thread:open', {
      requestId,
      appId: createdAppId,
      messageThreadId,
      path,
    });
    if (!requestId) {
      supportWarn('support_thread:missing_request_id', {
        appId: resolvedAppId,
        responseKeys: created && typeof created === 'object' ? Object.keys(created) : [],
      });
    }
    setIsExpanded(false);
    navigate(path);
  }, [navigate, resolvedAppId]);

  const createSupportRequest = useCallback(async ({
    message,
    conversationTranscript = null,
    pageTitle = null,
    pageUrl = null,
    severity = 'low',
  }) => {
    if (!['support', 'workspace_support'].includes(supportModule)) {
      throw new Error('Support is unavailable for this app.');
    }
    const supportScope = await resolveSupportRequestScope({
      api,
      auth,
      config,
      user,
      fallbackAppId: resolvedAppId,
      fallbackUserId: resolvedUserId,
    });
    const payload = buildSupportRequestPayload({
      message,
      appId: resolvedAppId || supportScope.appId,
      pageUrl: pageUrl || (typeof window !== 'undefined' ? window.location.href : null),
      pageTitle: pageTitle || pageContext || null,
      severity,
      conversationTranscript,
    });
    supportTrace('support_request:create:start', {
      appId: payload.subject_app_id || null,
      severity,
      pageUrl: payload.page_url || null,
      pageTitle: payload.page_title || null,
      transcriptCount: payload.conversation_transcript?.length || 0,
      message,
    });
    const supportToken = await auth?.getAccessToken?.();
    const requestPayload = supportModule === 'support'
      ? { message: payload.message, severity: payload.severity, ...(payload.page_url ? { page_url: payload.page_url } : {}), ...(payload.page_title ? { page_title: payload.page_title } : {}) }
      : payload;
    const response = await fetch(`${getSupportApiBaseUrl(api, config)}/api/modules/${supportModule}/create_support_request`, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        ...(supportToken ? { Authorization: `Bearer ${supportToken}` } : {}),
      },
      body: JSON.stringify(supportModule === 'support' ? { params: requestPayload } : requestPayload),
    });
    if (!response.ok) {
      supportWarn('support_request:create:failed_http', {
        status: response.status,
        appId: resolvedAppId,
      });
      throw new Error(`Support request failed with ${response.status}`);
    }
    const created = await response.json();
    if (created?.success === false) throw new Error(created.error || 'Support request could not be created.');
    supportTrace('support_request:create:success', {
      requestId: created?.request_id || created?.request?.request_id || created?.result?.request_id || created?.data?.request_id || null,
      appId: created?.app_id || created?.subject_app_id || created?.result?.app_id || created?.data?.app_id || resolvedAppId || null,
      userId: supportScope.userId || resolvedUserId || null,
      messageThreadId: created?.message_thread_id || created?.request?.message_thread_id || created?.result?.message_thread_id || created?.data?.message_thread_id || null,
      status: created?.status || created?.request?.status || created?.result?.status || created?.data?.status || null,
      responseKeys: created && typeof created === 'object' ? Object.keys(created) : [],
    });
    return created;
  }, [api, auth, config, pageContext, resolvedAppId, resolvedUserId, user, supportModule]);

  const handleSubmitSupport = useCallback(async () => {
    const text = supportMessage.trim();
    if (!text || supportLoading) return;
    setSupportLoading(true);
    setSupportError(null);
    try {
      const created = await createSupportRequest({ message: text });
      openSupportThread(created);
    } catch (error) {
      supportWarn('support_request:create:failed_widget_form', {
        appId: resolvedAppId,
        error: error?.message || String(error || ''),
      });
      setSupportError('Could not send your request. Please try again.');
    }
    setSupportLoading(false);
  }, [createSupportRequest, openSupportThread, supportMessage, supportLoading]);

  if (suppressed) return null;

  // ─── Minimized state ────────────────────────────────────────────────────────
  if (!isExpanded) {
    return (
      <div className="fixed right-0 bottom-6 z-[45] widget-safe-bottom widget-floating-launcher">
        <button
          type="button"
          onClick={() => { setIsExpanded(true); setUnreadChatCount(0); }}
          className="widget-launcher-button group relative flex min-w-11 flex-col items-center gap-1 rounded-l-2xl border-2 border-r-0 border-primary/70 bg-card px-2 py-2 shadow-[0_8px_28px_rgba(0,0,0,0.45)] ring-1 ring-primary/25 transition-colors duration-200 hover:border-primary hover:bg-muted md:gap-2 md:px-2.5 md:py-5"
          title="Open assistant"
          aria-label="Open assistant"
        >
          <img
            src={brandLogoSrc}
            alt=""
            aria-hidden="true"
            className="h-5 w-5 transition-transform group-hover:scale-110 md:h-9 md:w-9"
            onError={event => applyBrandImageFallback(event, getBrandLogoSrc({ branding: { name: chatTheme?.branding?.name } }))}
          />
          <svg
            className="h-4 w-4 text-primary transition-colors group-hover:text-foreground"
            fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth="2.5"
          >
            <path strokeLinecap="round" strokeLinejoin="round" d="M15 19l-7-7 7-7" />
          </svg>
          {unreadChatCount > 0 && (
            <span className="absolute -top-1.5 -left-1.5 h-3.5 w-3.5 rounded-full border-2 border-card bg-primary" />
          )}
        </button>
      </div>
    );
  }

  // ─── Expanded state ──────────────────────────────────────────────────────────
  const connectionDot = wsStatus === 'connected'
    ? 'bg-success'
    : wsStatus === 'connecting'
    ? 'bg-warning animate-pulse'
    : 'bg-muted-foreground/40';

  return (
    <div className="fixed right-4 bottom-4 z-[45] flex flex-col items-end gap-0 pointer-events-none widget-safe-bottom">
      {/* Collapse tab */}
      <button
        type="button"
        onClick={() => setIsExpanded(false)}
        className="pointer-events-auto relative group mb-[-1px] z-20"
        title="Minimize"
      >
        <div className="w-32 h-8 rounded-t-2xl bg-gradient-to-r from-[rgba(var(--color-primary-rgb),0.4)] to-[rgba(var(--color-secondary-rgb),0.4)] border-t border-l border-r border-[rgba(var(--color-primary-light-rgb),0.4)] backdrop-blur-sm flex items-center justify-center group-hover:from-[rgba(var(--color-primary-rgb),0.6)] group-hover:to-[rgba(var(--color-secondary-rgb),0.6)] transition-all">
          <svg className="w-5 h-5 text-[var(--color-primary-light)] group-hover:text-[var(--color-text-primary)] transition-colors" fill="none" stroke="currentColor" viewBox="0 0 24 24" strokeWidth="2.5">
            <path strokeLinecap="round" strokeLinejoin="round" d="M19 9l-7 7-7-7" />
          </svg>
        </div>
      </button>

      {/* Chat panel */}
      <div id="mozaiks-assistant-panel" className="pointer-events-auto w-[26rem] max-w-[calc(100vw-2.5rem)] h-[50vh] md:h-[70vh] min-h-[360px] bg-[var(--color-surface)] text-[var(--color-text-primary)] backdrop-blur-xl border border-[rgba(var(--color-primary-light-rgb),0.3)] rounded-2xl rounded-tr-none shadow-2xl overflow-hidden flex flex-col">

        {/* Header */}
        <div className="flex-shrink-0 bg-[var(--color-surface-alt)] border-b border-[rgba(var(--color-primary-light-rgb),0.2)] backdrop-blur-xl">
          <div className="flex flex-row items-center justify-between px-3 py-2.5 sm:px-4 sm:py-3 gap-2">

            {/* Left: Ask mode label / support label */}
            <button
              type="button"
              onClick={inSupportMode ? () => { setInSupportMode(false); setSupportSent(false); setSupportError(null); setSupportMessage(''); } : handleOpenAsk}
              className="flex items-center gap-2 sm:gap-3 focus:outline-none focus:ring-2 focus:ring-[var(--color-primary-light)]/60 rounded-xl min-w-0 flex-1"
              title={inSupportMode ? 'Back to chat' : 'Open full Ask chat'}
            >
              <span className={`w-9 h-9 sm:w-10 sm:h-10 rounded-lg sm:rounded-xl flex items-center justify-center shadow-lg flex-shrink-0 ${inSupportMode ? 'bg-gradient-to-br from-warning/60 to-warning/30' : 'bg-gradient-to-br from-[var(--color-secondary)] to-[var(--color-primary)]'}`}>
                <span className="text-xl sm:text-2xl" role="img" aria-hidden="true">
                  {inSupportMode ? '?' : '🧠'}
                </span>
              </span>
              <span className="text-left min-w-0 flex-1">
                <span className="block text-sm sm:text-lg font-bold text-[var(--color-text-primary)] tracking-tight truncate">
                  {inSupportMode ? 'Help & Support' : assistantName}
                </span>
                <span className="block text-[10px] sm:text-xs text-[var(--color-text-muted)] truncate flex items-center gap-1.5">
                  {inSupportMode ? 'Talk to an operator' : (
                    <>
                      <span className={`inline-block w-1.5 h-1.5 rounded-full ${connectionDot}`} />
                  {historyStatus === 'error' ? 'History unavailable' : generalModeReady ? 'Ask anything' : historyStatus === 'loading' ? 'Loading conversation…' : wsStatus === 'connecting' || (wsStatus === 'connected' && !generalModeReady) ? 'Connecting…' : 'Ask mode'}
                    </>
                  )}
                </span>
              </span>
            </button>

            {/* Right actions */}
            <div className="flex items-center gap-1.5 flex-shrink-0">
              {/* Operator support */}
              <button
                type="button"
                onClick={handleOpenSupport}
                title="Get help from an operator"
                className={`flex h-9 w-9 items-center justify-center rounded-lg border text-base transition-all duration-200 ${
                  inSupportMode
                    ? 'border-warning/60 bg-warning/20 text-warning'
                    : 'border-[rgba(var(--color-primary-light-rgb),0.25)] bg-[rgba(var(--color-primary-rgb),0.08)] text-[var(--color-text-secondary)] hover:border-[rgba(var(--color-primary-light-rgb),0.5)] hover:text-[var(--color-text-primary)]'
                }`}
              >
                <span role="img" aria-label="Get help from an operator">🛟</span>
              </button>

              {/* The widget stays in Ask mode; declared targets open full workflows. */}
              {!inSupportMode && hasWorkflowAccess && (
                <button
                  onClick={handleWorkflowAccess}
                  className="group relative p-2 rounded-lg bg-gradient-to-r from-[rgba(var(--color-primary-rgb),0.1)] to-[rgba(var(--color-secondary-rgb),0.1)] border border-[rgba(var(--color-primary-light-rgb),0.3)] hover:border-[rgba(var(--color-primary-light-rgb),0.6)] transition-all duration-300 backdrop-blur-sm"
                  title={workflowAccessLabel}
                  // The brand mark would otherwise supply a static accessible
                  // name, so assistive tech would announce "Go to workflows"
                  // even with several builds running. Label the button itself
                  // and hide the decorative image from the a11y tree.
                  aria-label={workflowAccessLabel}
                  aria-haspopup={workflowSessions.length > 1 ? 'menu' : undefined}
                  aria-expanded={workflowSessions.length > 1 ? showWorkflowPicker : undefined}
                >
                  <img
                    src={brandLogoSrc}
                    className="w-8 h-8 opacity-70 group-hover:opacity-100 transition-all duration-300 group-hover:scale-105"
                    alt=""
                    aria-hidden="true"
                    onError={event => applyBrandImageFallback(event, getBrandLogoSrc({ branding: { name: chatTheme?.branding?.name } }))}
                  />
                  {workflowSessions.length > 1 && (
                    <span className="absolute -top-1 -right-1 flex h-4 min-w-4 items-center justify-center rounded-full bg-primary px-1 text-[10px] font-bold text-primary-foreground">
                      {workflowSessions.length}
                    </span>
                  )}
                </button>
              )}
            </div>
          </div>
        </div>

        {/* Workflow picker — shown when several builds are running */}
        {showWorkflowPicker && !inSupportMode && workflowSessions.length > 1 && (
          <div className="flex-shrink-0 max-h-44 overflow-y-auto border-b border-[rgba(var(--color-primary-light-rgb),0.15)] bg-[var(--color-surface-alt)] px-2 py-2">
            <div className="px-1 pb-1 text-[10px] font-semibold uppercase tracking-[0.14em] text-[var(--color-text-muted)]">
              Your running workflows
            </div>
            {workflowSessions.map((session) => (
              <button
                key={session.chat_id}
                type="button"
                onClick={() => handleBackToWorkspace(session)}
                className="flex w-full items-center justify-between gap-2 rounded-lg px-2 py-2 text-left transition-colors hover:bg-[rgba(var(--color-primary-rgb),0.12)]"
              >
                <span className="min-w-0 truncate text-xs font-semibold text-[var(--color-text-primary)]">
                  {session.workflow_name}
                </span>
                <span className="flex-shrink-0 text-[10px] text-[var(--color-text-muted)]">Resume</span>
              </button>
            ))}
          </div>
        )}

        {/* Sub-header: compose link */}
        {!inSupportMode && (
          <div className="flex-shrink-0 px-3 pt-2 pb-1.5 border-b border-[rgba(var(--color-primary-light-rgb),0.06)]">
            <div className="flex items-center justify-between gap-2">
              <button
                type="button"
                onClick={handleNewConversation}
                disabled={(wsStatus !== 'connected' && !canLeaveUnavailableHistory) || selectingNew || hasPendingCurrentSends}
                className="text-[11px] text-[var(--color-primary-light)] hover:text-[var(--color-text-primary)] transition-colors opacity-60 hover:opacity-100 flex items-center gap-1"
              >
                <span>+</span>
                <span>New conversation</span>
              </button>
              {pageContext && (
                <span className="text-[10px] text-[var(--color-text-muted)] truncate max-w-[8rem]" title={pageContext}>
                  📍 {pageContext}
                </span>
              )}
            </div>
          </div>
        )}

        {/* Body */}
        {!inSupportMode && wsEnabled && ['error', 'disconnected'].includes(wsStatus) && (
          <div role="status" className="flex-shrink-0 px-3 py-2 text-xs text-[var(--color-text-secondary)]">
            The assistant is disconnected.{hasPendingCurrentSends ? ' Your messages are waiting.' : ''}
            <button type="button" onClick={retryConnection} className="ml-2 underline">Retry connection</button>
          </div>
        )}
        {!inSupportMode && wsStatus === 'connected' && historyStatus === 'error' && (
          <div role="status" className="flex-shrink-0 px-3 py-2 text-xs text-[var(--color-text-secondary)]">
            Couldn’t load this conversation. Your messages will wait until it’s available.
            <button type="button" onClick={retryHistory} className="ml-2 underline">Retry history</button>
          </div>
        )}
        {inSupportMode ? (
          <div className="flex flex-1 flex-col overflow-hidden">
            {supportSent ? (
              <div className="flex flex-1 flex-col items-center justify-center gap-4 px-6 py-8 text-center">
                <span className="flex h-14 w-14 items-center justify-center rounded-full bg-success/20 text-3xl">✓</span>
                <p className="text-sm leading-relaxed text-[var(--color-text-secondary)]">
                  Got it — your request has been received. An operator will review it and follow up shortly.
                </p>
                <button
                  type="button"
                  onClick={() => { setInSupportMode(false); setSupportSent(false); setSupportError(null); setSupportMessage(''); }}
                  className="mt-2 rounded-xl border border-[rgba(var(--color-primary-light-rgb),0.3)] px-4 py-2 text-sm text-[var(--color-text-secondary)] transition-colors hover:border-[rgba(var(--color-primary-light-rgb),0.6)] hover:text-[var(--color-text-primary)]"
                >
                  Back to chat
                </button>
              </div>
            ) : (
              <div className="flex flex-1 flex-col gap-3 overflow-hidden px-4 py-4">
                <p className="text-[11px] text-[var(--color-text-muted)]">
                  Describe what you need help with and an operator will follow up shortly.
                </p>
                <textarea
                  value={supportMessage}
                  onChange={(e) => setSupportMessage(e.target.value)}
                  placeholder="What do you need help with?"
                  rows={5}
                  className="flex-1 resize-none rounded-xl border border-[var(--color-border-subtle)] bg-[var(--color-surface-alt)] px-3 py-2.5 text-sm text-[var(--color-text-primary)] placeholder:text-[var(--color-text-muted)] focus:border-[rgba(var(--color-primary-light-rgb),0.4)] focus:outline-none"
                />
                {supportError && (
                  <p className="text-xs leading-relaxed text-[var(--color-error)]">
                    {supportError}
                  </p>
                )}
                <button
                  type="button"
                  onClick={handleSubmitSupport}
                  disabled={!supportMessage.trim() || supportLoading}
                  className="rounded-xl bg-gradient-to-r from-[var(--color-primary)] to-[var(--color-secondary)] px-4 py-2.5 text-sm font-semibold text-white transition-opacity disabled:opacity-40 hover:opacity-90"
                >
                  {supportLoading ? 'Sending…' : 'Send request'}
                </button>
              </div>
            )}
          </div>
        ) : (
          <div className="flex-1 overflow-hidden">
            <ChatInterface
              messages={isAgentTyping ? [...askMessages, { id: 'widget-thinking', isThinking: true, agentName: 'Assistant' }] : askMessages}
              onSendMessage={handleSendMessage}
              loading={wsStatus === 'connecting'}
              connectionStatus={wsStatus}
              chatStatus={{ phase: statusPhase, detail: statusDetail, totalTokens: runTokens }}
              conversationMode="ask"
              onConversationModeChange={(mode) => setConversationMode(mode)}
              isOnChatPage={false}
              hideHeader={true}
              disableMobileShellChrome={true}
              plainContainer={true}
              chatTheme={chatTheme}
              onAgentAction={async (action) => {
                if (
                  action?.type === 'tool_call_response' &&
                  action?.tool_name === 'EscalationCard' &&
                  action?.response?.action === 'open_support'
                ) {
                  supportTrace('escalation_card:open_support:start', {
                    source: 'widget_card',
                    appId: resolvedAppId,
                    activeGeneralChatId,
                  });
                  try {
                    const latestUserMessage = [...(askMessages || [])]
                      .reverse()
                      .find((message) => message?.sender === 'user' && String(message?.content || '').trim());
                    const supportMessage = String(latestUserMessage?.content || 'Requested operator assistance from chat widget.').trim();
                    const conversationTranscript = Array.isArray(action?.payload?.conversationTranscript)
                      ? action.payload.conversationTranscript
                      : buildSupportConversationTranscript(askMessages, {
                        includeMessage: supportMessage,
                      });
                    supportTrace('escalation_card:open_support:transcript', {
                      source: action?.payload?.conversationTranscript ? 'card_payload' : 'state_fallback',
                      transcriptCount: conversationTranscript.length,
                    });
                    const created = await createSupportRequest({
                      message: supportMessage,
                      conversationTranscript,
                      pageUrl: window.location.href,
                    });
                    openSupportThread(created);
                    return;
                  } catch (error) {
                    supportWarn('escalation_card:open_support:create_failed', {
                      appId: resolvedAppId,
                      error: error?.message || String(error || ''),
                    });
                  }
                  setIsExpanded(false);
                  const fallbackPath = buildUserSupportPath({ appId: resolvedAppId });
                  supportTrace('escalation_card:open_support:fallback_navigate', {
                    appId: resolvedAppId,
                    path: fallbackPath,
                  });
                  navigate(fallbackPath);
                }
              }}
            />
          </div>
        )}
      </div>
    </div>
  );
};

export default PersistentChatWidget;
