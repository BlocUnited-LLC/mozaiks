import { useEffect } from 'react';
import { scheduleArtifactRestore } from '../session/artifactRestore';

import {
  clearStoredArtifactState,
  clearStoredChatCacheSeed,
  logChatPersistence,
  readStoredArtifactWorkspaceSnapshot,
  readStoredWorkflowTranscriptSnapshot,
  getStoredActiveChatId,
  getStoredActiveGeneralChatId,
  clearStoredWorkflowChatId,
  summarizeArtifactWorkspaceSnapshot,
  summarizeWorkflowTranscriptSnapshot,
  summarizeWorkflowMessages,
  setStoredActiveChatId,
  getStoredActiveWorkflowName,
} from '../session/chatSessionStorage';
import {
  buildWorkflowResolutionCandidates,
  resolveWorkflowForChat,
} from '../session/workflowChatResolution';

export function useChatStartupEffects({
  artifactRevisionRef,
  currentChatIdRef,
  api,
  currentAppId,
  currentUserId,
  refreshGeneralSessions,
  refreshWorkflowSessions,
  conversationBootstrapRef,
  linkedAskChat,
  queryMode,
  queryGeneralChatId = null,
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
  currentChatId,
  activeChatId,
  restoreStoredArtifactForChat,
  hydrateServerArtifactForChat = null,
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
  workflowMessagesSharedRef = null,
  sanitizeVisibleWorkflowMessages,
  workflowMessages,
  setWorkflowMessages = null,
  messagesRef,
  workflowReplayPendingRef,
  artifactCacheValidRef = null,
  artifactRestoredOnceRef = null,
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
  rememberWorkflowChatSession = null,
  workflowConfig,
}) {
  useEffect(() => {
    if (!api || !currentAppId || !currentUserId) {
      return;
    }
    refreshGeneralSessions();
  }, [api, currentAppId, currentUserId, refreshGeneralSessions]);

  useEffect(() => {
    if (!api || !currentAppId || !currentUserId) {
      return;
    }
    if (conversationMode !== 'workflow') {
      return;
    }
    refreshWorkflowSessions();
  }, [api, currentAppId, currentUserId, conversationMode, refreshWorkflowSessions]);

  useEffect(() => {
    if (conversationBootstrapRef.current) {
      return;
    }
    if (!queryMode && navigationLoading) {
      return;
    }
    conversationBootstrapRef.current = true;

    if (queryMode === 'ask') {
      setConversationMode('ask');
      // Preserve saved Ask links on reload and both parts of an explicit workflow link.
      // Removing mode alone would let route resume switch out of Ask.
      if (!linkedAskChat && !queryGeneralChatId) {
        consumeNavigationQueryParams(['mode', 'resume', 'chat_id', 'force_ask', 'general_chat_id', 'generalChatId']);
      }
      if (queryGeneralChatId) {
        // Only the bound transcript response can promote a link to the stored selection.
        generalMessagesCacheRef.current = [];
        setMessagesWithLogging([]);
        generalHydrationPendingRef.current = true;
        Promise.resolve(hydrateGeneralTranscript(queryGeneralChatId)).finally(() => {
          generalHydrationPendingRef.current = false;
        });
      } else if (askMessages && askMessages.length > 0) {
        setMessagesWithLogging(askMessages);
      } else if (generalMessagesCacheRef.current && generalMessagesCacheRef.current.length > 0) {
        setMessagesWithLogging(generalMessagesCacheRef.current);
      }
      setTimeout(() => {
        setIsSidePanelOpen(false);
        if (setLayoutMode) setLayoutMode('full');
      }, 50);
      return;
    }

    if (queryMode === 'workflow') {
      setConversationMode('workflow');
      consumeNavigationQueryParams(['mode', 'resume']);

      const restoreChatId = queryChatId || currentChatId || activeChatId || getStoredActiveChatId();
      const localSnapshot = artifactWorkspaceSnapshotRef.current;
      const storedSnapshot = restoreChatId ? readStoredArtifactWorkspaceSnapshot(restoreChatId) : null;
      const storedWorkflowTranscript = restoreChatId ? readStoredWorkflowTranscriptSnapshot(restoreChatId) : null;
      const storedWorkflowTranscriptMatches = Boolean(
        storedWorkflowTranscript
        && (
          !storedWorkflowTranscript.workflowName
          || !currentWorkflowName
          || storedWorkflowTranscript.workflowName === currentWorkflowName
          || storedWorkflowTranscript.workflowName === urlWorkflowName
        )
      );
      const storedWorkflowMessages = storedWorkflowTranscriptMatches
        ? sanitizeVisibleWorkflowMessages(storedWorkflowTranscript.messages)
        : [];
      const hasLocalSnapshot = Boolean(
        localSnapshot
        && (
          localSnapshot.chatId
          || localSnapshot.workflowName
          || localSnapshot.isOpen
          || (Array.isArray(localSnapshot.messages) && localSnapshot.messages.length > 0)
        ),
      );
      const snapshotCandidates = [hasLocalSnapshot ? localSnapshot : null, storedSnapshot].filter(Boolean);
      const snapshot = snapshotCandidates.find((candidate) => {
        const snapshotChatId = candidate.chatId || null;
        const snapshotWorkflowName = candidate.workflowName || null;
        const snapshotMatchesChat = !snapshotChatId || !restoreChatId || snapshotChatId === restoreChatId;
        const snapshotMatchesWorkflow = !snapshotWorkflowName || !currentWorkflowName || snapshotWorkflowName === currentWorkflowName;
        return snapshotMatchesChat && snapshotMatchesWorkflow;
      }) || null;

      logChatPersistence('startup_workflow_restore_decision', {
        restoreChatId: restoreChatId || null,
        queryChatId: queryChatId || null,
        currentChatId: currentChatId || null,
        activeChatId: activeChatId || null,
        currentWorkflowName: currentWorkflowName || null,
        queryWorkflowName: urlWorkflowName || null,
        localSnapshot: summarizeArtifactWorkspaceSnapshot(localSnapshot),
        storedSnapshot: summarizeArtifactWorkspaceSnapshot(storedSnapshot),
        selectedSnapshot: summarizeArtifactWorkspaceSnapshot(snapshot),
        storedWorkflowTranscript: summarizeWorkflowTranscriptSnapshot(storedWorkflowTranscript),
        storedWorkflowTranscriptMatches,
        storedWorkflowMessages: summarizeWorkflowMessages(storedWorkflowMessages),
        currentMessages: summarizeWorkflowMessages(messagesRef.current),
      });

      if (storedWorkflowMessages.length > 0 && messagesRef.current.length === 0) {
        workflowMessagesCacheRef.current = storedWorkflowMessages;
        if (workflowMessagesSharedRef?.current !== undefined) {
          workflowMessagesSharedRef.current = storedWorkflowMessages;
        }
        if (typeof setWorkflowMessages === 'function') {
          setWorkflowMessages(storedWorkflowMessages);
        }
        setMessagesWithLogging(storedWorkflowMessages);
      }

      if (snapshot?.messages?.length > 0 || snapshot?.isOpen) {
        scheduleArtifactRestore(artifactRevisionRef, () => {
          if (currentChatIdRef?.current && currentChatIdRef.current !== restoreChatId) return;
          if (snapshot?.messages?.length > 0) {
            setCurrentArtifactMessages(snapshot.messages);
            if (artifactCacheValidRef) {
              artifactCacheValidRef.current = true;
            }
            if (artifactRestoredOnceRef) {
              artifactRestoredOnceRef.current = true;
            }
          }
          if (snapshot?.isOpen) {
            setIsSidePanelOpen(true);
            if (snapshot.layoutMode && setLayoutMode) {
              setLayoutMode(snapshot.layoutMode);
            }
          } else {
            setIsSidePanelOpen(false);
            if (setLayoutMode) setLayoutMode('full');
          }
        });
      } else {
        if (snapshot?.messages?.length > 0) {
          artifactWorkspaceSnapshotRef.current = { isOpen: false, messages: [], layoutMode: 'split' };
        }
        if (restoreChatId) {
          const restored = restoreStoredArtifactForChat(restoreChatId, urlWorkflowName);
          logChatPersistence('startup_workflow_artifact_restore', {
            restoreChatId,
            restored,
            workflowName: urlWorkflowName || currentWorkflowName || null,
          });
          if (!restored && typeof hydrateServerArtifactForChat === 'function') {
            Promise.resolve(hydrateServerArtifactForChat({
              chatId: restoreChatId,
              workflowName: urlWorkflowName || currentWorkflowName,
              reason: 'startup_workflow_artifact_restore_miss',
              force: true,
            }));
          }
        }
      }
      return;
    }

    const startupDefault = configuredStartupMode;
    if (startupDefault === 'ask') {
      logChatPersistence('startup_default_mode', {
        requestedMode: 'ask',
        conversationMode,
        currentChatId: currentChatId || null,
        currentWorkflowName: currentWorkflowName || null,
      });
      setConversationMode('ask');
      setTimeout(() => {
        setIsSidePanelOpen(false);
        if (setLayoutMode) setLayoutMode('full');
      }, 50);
    } else if (conversationMode !== 'workflow') {
      logChatPersistence('startup_default_mode', {
        requestedMode: 'workflow',
        conversationMode,
        currentChatId: currentChatId || null,
        currentWorkflowName: currentWorkflowName || null,
      });
      setConversationMode('workflow');
    }
  }, [
    activeChatId,
    askMessages,
    configuredStartupMode,
    consumeNavigationQueryParams,
    conversationBootstrapRef,
    linkedAskChat,
    conversationMode,
    currentChatId,
    artifactRevisionRef,
    currentChatIdRef,
    currentWorkflowName,
    generalMessagesCacheRef,
    navigationLoading,
    queryChatId,
    queryMode,
    restoreStoredArtifactForChat,
    hydrateServerArtifactForChat,
    setConversationMode,
    setCurrentArtifactMessages,
    setIsSidePanelOpen,
    setLayoutMode,
    setMessagesWithLogging,
    setWorkflowMessages,
    sanitizeVisibleWorkflowMessages,
    urlWorkflowName,
    artifactWorkspaceSnapshotRef,
    messagesRef,
    workflowMessagesCacheRef,
    workflowMessagesSharedRef,
  ]);

  useEffect(() => {
    if (conversationMode !== 'ask') return;
    if (connectionStatus !== 'connected') return;
    if (!currentChatId) return;
    const activeWs = wsRef.current;
    if (!activeWs || typeof activeWs.send !== 'function') return;

    const syncKey = activeWs.generalChatId ? activeWs : currentChatId;
    if (askModeSyncedChatRef.current === syncKey) return;
    const preferredGeneralChatId = activeWs.generalChatId || getStoredActiveGeneralChatId();
    const sent = activeWs.send({
      type: 'chat.enter_general_mode',
      chat_id: currentChatId,
      ...(preferredGeneralChatId ? { general_chat_id: preferredGeneralChatId } : {}),
    });
    if (sent) {
      askModeSyncedChatRef.current = syncKey;
    }
  }, [askModeSyncedChatRef, connectionStatus, conversationMode, currentChatId, wsRef]);

  useEffect(() => {
    if (conversationMode === 'ask' && (isSidePanelOpen || layoutMode !== 'full')) {
      setIsSidePanelOpen(false);
      if (setLayoutMode) setLayoutMode('full');
    }
  }, [conversationMode, isSidePanelOpen, layoutMode, setLayoutMode, setCurrentArtifactMessages, setIsSidePanelOpen]);

  useEffect(() => {
    if (conversationMode === 'workflow') {
      return;
    }
    if (conversationMode !== 'ask') {
      return;
    }
    if (generalMessagesCacheRef.current && generalMessagesCacheRef.current.length > 0) {
      setMessagesWithLogging(generalMessagesCacheRef.current);
      return;
    }
    if ((!generalMessagesCacheRef.current || generalMessagesCacheRef.current.length === 0) && messagesRef.current.length > 0) {
      setMessagesWithLogging([]);
    }
    if (!activeGeneralChatId || generalHydrationPendingRef.current || queryGeneralChatId) {
      return;
    }
    generalHydrationPendingRef.current = true;
    Promise.resolve(hydrateGeneralTranscript(activeGeneralChatId)).finally(() => {
      generalHydrationPendingRef.current = false;
    });
  }, [
    activeGeneralChatId,
    conversationMode,
    generalHydrationPendingRef,
    generalMessagesCacheRef,
    queryGeneralChatId,
    hydrateGeneralTranscript,
    messagesRef,
    sanitizeVisibleWorkflowMessages,
    setMessagesWithLogging,
    workflowMessagesCacheRef,
  ]);

  const renderedArtifactRevision = artifactRevisionRef?.current;
  useEffect(() => {
    if (conversationMode !== 'workflow') return;
    if (!currentChatId || !currentWorkflowName) return;
    const hasArtifact = Array.isArray(currentArtifactMessages) && currentArtifactMessages.length > 0;
    const artifactActive = surfaceState?.artifact?.status === 'active';
    if (hasArtifact || artifactActive) return;
    // The socket can deliver or withdraw a review after this empty render.
    // Only restore the cache if the same chat and revision still need it.
    if (artifactRevisionRef?.current !== renderedArtifactRevision) return;
    if (currentChatIdRef?.current && currentChatIdRef.current !== currentChatId) return;

    const restored = typeof restoreStoredArtifactForChat === 'function'
      ? restoreStoredArtifactForChat(currentChatId, currentWorkflowName)
      : false;
    if (restored) {
      return;
    }

    if (typeof hydrateServerArtifactForChat === 'function') {
      Promise.resolve(hydrateServerArtifactForChat({
        chatId: currentChatId,
        workflowName: currentWorkflowName,
        reason: 'workflow_mode_empty_artifact',
      }));
    }
  }, [
    artifactRevisionRef,
    conversationMode,
    currentArtifactMessages,
    currentChatId,
    currentChatIdRef,
    currentWorkflowName,
    hydrateServerArtifactForChat,
    renderedArtifactRevision,
    restoreStoredArtifactForChat,
    surfaceState,
  ]);

  useEffect(() => {
    if (!queryChatId || queryChatId !== currentChatId) {
      return;
    }
    if (queryMode === 'ask') {
      return;
    }
    if (!isPrimaryChatRoute) {
      return;
    }
    if (connectionStatus !== 'connected') {
      return;
    }

    const workflowFromQuery = urlWorkflowName || currentWorkflowName;
    const cacheKey = `${queryChatId}:${workflowFromQuery || ''}`;
    if (queryResumeHandledRef.current === cacheKey) {
      return;
    }

    let cancelled = false;
    const superseded = () => cancelled || (currentChatIdRef && currentChatIdRef.current !== queryChatId);

    const attemptRouteResume = async () => {
      const storedWorkflow = workflowConfig.resolveKnownWorkflowName(getStoredActiveWorkflowName());
      const currentResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(currentWorkflowName);
      const queryResolvedWorkflow = workflowConfig.resolveKnownWorkflowName(workflowFromQuery);
      const preferredWorkflow =
        storedWorkflow
        || currentResolvedWorkflow
        || queryResolvedWorkflow
        || workflowConfig.getDefaultWorkflow()
        || workflowFromQuery;
      const workflowCandidates = buildWorkflowResolutionCandidates({
        workflowConfig,
        candidates: [
          preferredWorkflow,
          storedWorkflow,
          currentResolvedWorkflow,
          queryResolvedWorkflow,
          workflowConfig.getDefaultWorkflow(),
          workflowFromQuery,
        ],
        includeAvailable: true,
      });

      let resolvedWorkflowForChat = null;
      let sawMissingWorkflow = false;
      if (api && typeof api.getHttpBaseUrl === 'function' && currentAppId && workflowCandidates.length > 0) {
        try {
          const resolution = await resolveWorkflowForChat({
            api,
            appId: currentAppId,
            chatId: queryChatId,
            workflowCandidates,
          });
          if (superseded()) {
            return;
          }
          resolvedWorkflowForChat = resolution.workflowName;
          sawMissingWorkflow = resolution.sawMissingWorkflow;

          if (resolution.validationIncomplete) {
            resolvedWorkflowForChat = preferredWorkflow;
            sawMissingWorkflow = false;
          }

          if (!resolvedWorkflowForChat && sawMissingWorkflow) {
            console.warn('🧹 [ROUTE_RESUME] Ignoring stale query chat_id after no matching workflow session was found:', queryChatId);
            clearStoredArtifactState(queryChatId);
            clearStoredChatCacheSeed(queryChatId);
            for (const workflowForCheck of workflowCandidates) {
              clearStoredWorkflowChatId({
                appId: currentAppId,
                userId: currentUserId,
                workflowName: workflowForCheck,
              });
            }
            if (getStoredActiveChatId() === queryChatId) {
              setStoredActiveChatId(null);
            }
            if (activeChatId === queryChatId) {
              setActiveChatId(null);
            }
            queryResumeHandledRef.current = cacheKey;
            consumeNavigationQueryParams(['chat_id']);
            return;
          }
        } catch (err) {
          console.warn('⚠️ [ROUTE_RESUME] Could not validate query chat_id, attempting resume anyway:', err);
        }
      }

      if (superseded()) return;
      if (isInWidgetMode) {
        setIsInWidgetMode(false);
      }

      const resolvedWorkflowName = resolvedWorkflowForChat || preferredWorkflow || workflowFromQuery;
      const success = resumeWorkflowSession(queryChatId, resolvedWorkflowName);
      if (success) {
        if (typeof rememberWorkflowChatSession === 'function') {
          rememberWorkflowChatSession(queryChatId, resolvedWorkflowName);
        }
        queryResumeHandledRef.current = cacheKey;
      }
    };

    attemptRouteResume();

    return () => {
      cancelled = true;
    };
  }, [
    activeChatId,
    api,
    connectionStatus,
    consumeNavigationQueryParams,
    currentAppId,
    currentChatId,
    currentChatIdRef,
    currentWorkflowName,
    currentUserId,
    isInWidgetMode,
    isPrimaryChatRoute,
    queryChatId,
    queryMode,
    queryResumeHandledRef,
    rememberWorkflowChatSession,
    resolveKnownWorkflowName,
    resumeWorkflowSession,
    setActiveChatId,
    setIsInWidgetMode,
    urlWorkflowName,
    workflowConfig,
  ]);

  useEffect(() => {
    if (layoutMode !== 'view') {
      return;
    }
    if (!isPrimaryChatRoute || isInWidgetMode) {
      return;
    }
    const hasArtifact = Array.isArray(currentArtifactMessages) && currentArtifactMessages.length > 0;
    const artifactActive = surfaceState?.artifact?.status === 'active';
    if (hasArtifact || artifactActive) {
      return;
    }
    setLayoutMode(layoutModeForConversation);
    if (widgetOverlayOpen) {
      setWidgetOverlayOpen(false);
    }
  }, [
    currentArtifactMessages,
    isInWidgetMode,
    isPrimaryChatRoute,
    layoutMode,
    layoutModeForConversation,
    setLayoutMode,
    setWidgetOverlayOpen,
    surfaceState,
    widgetOverlayOpen,
  ]);
}
