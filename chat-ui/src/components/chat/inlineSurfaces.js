import { deriveArtifactId } from '../../core/actions/actionUtils';
import { isCanvasDisplay } from '../../state/uiSurfaceReducer';

const INLINE_DISPLAY = 'inline';

function asPlainObject(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
}

function firstFiniteNumber(...values) {
  for (const value of values) {
    const number = Number(value);
    if (Number.isFinite(number)) return number;
  }
  return 0;
}

function compactStringList(value, limit = 4) {
  return Array.isArray(value)
    ? value.map((item) => String(item || '').trim()).filter(Boolean).slice(0, limit)
    : [];
}

function normalizeToolCallId(toolName, componentType, fallbackId = null) {
  if (fallbackId) return fallbackId;
  const stableKey = `${toolName || componentType || 'inline-ui'}`
    .replace(/[^a-zA-Z0-9_.-]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .toLowerCase();
  return `inline-ui-${stableKey || Date.now()}`;
}

export function buildInlineToolCallMessageFromEvent(data, currentWorkflowName) {
  return buildToolCallMessageFromEvent(data, currentWorkflowName, INLINE_DISPLAY);
}

export function buildToolCallMessageFromEvent(data, currentWorkflowName, expectedDisplay) {
  if (!data || typeof data !== 'object') {
    return null;
  }

  const detail = asPlainObject(data.data);
  const payload = asPlainObject(detail.payload || data.payload);
  const display = String(
    data.display_mode
    || data.display
    || data.display_type
    || data.mode
    || detail.display_mode
    || detail.display
    || detail.display_type
    || detail.mode
    || payload.display
    || payload.mode
    || INLINE_DISPLAY
  ).trim().toLowerCase();

  if (display !== expectedDisplay && !(expectedDisplay === 'artifact' && isCanvasDisplay(display))) {
    return null;
  }

  const toolName = data.tool_name || detail.tool_name || payload.tool_name || data.component_type || detail.component_type || data.component || detail.component || null;
  const componentType = data.component_type || detail.component_type || payload.component_type || data.component || detail.component || toolName;
  if (!toolName && !componentType) {
    return null;
  }

  const toolCallId = normalizeToolCallId(
    toolName,
    componentType,
    data.tool_call_id || data.corr || detail.tool_call_id || detail.corr || payload.tool_call_id || null,
  );
  const workflowName = data.workflow_name || data.workflow || detail.workflow_name || detail.workflow || payload.workflow_name || currentWorkflowName || null;
  const agentName = data.agent || data.agent_name || detail.agent || detail.agent_name || payload.agent || payload.agent_name || 'Agent';
  const typedRender = data.type === 'ui.render' || data.type === 'chat.ui.render';
  const awaitingResponse = data.awaiting_response ?? detail.awaiting_response ?? payload.awaiting_response ?? typedRender;
  const interactionType = data.interaction_type || detail.interaction_type || payload.interaction_type || (awaitingResponse ? 'ui_tool' : 'ui_surface');
  const content = String(payload.agent_message || payload.description || '').trim();

  return {
    id: `tool-call-${toolCallId}`,
    sender: 'agent',
    agentName,
    content,
    isStreaming: false,
    toolCall: {
      tool_name: toolName || componentType,
      payload: {
        ...payload,
        tool_name: toolName || componentType,
        component_type: componentType || toolName,
        workflow_name: workflowName,
        display,
        mode: display,
        awaiting_response: awaitingResponse,
        interaction_type: interactionType,
      },
      tool_call_id: toolCallId,
      workflow_name: workflowName,
      display,
      component_type: componentType || toolName,
      ...((data.response_available ?? detail.response_available) === false && { response_available: false }),
    },
    metadata: {
      toolCallId,
      tool_call_id: toolCallId,
      tool_name: toolName || componentType,
      component_type: componentType || toolName,
      workflow_name: workflowName,
      display,
      interaction_type: interactionType,
      awaiting_response: awaitingResponse,
    },
  };
}

// A saved or replayed decision needs a current server waiter. Passive surfaces still own their ordinary actions.
export function savedResponseAvailability(tool) {
  if (tool.awaiting_response === false || tool.interaction_type === 'ui_surface'
    || tool.payload?.interaction_type === 'ui_surface') return tool.response_available;
  return Boolean((tool.tool_call_id || tool.corr) && tool.response_available === true);
}

export function projectSavedArtifact(lastArtifact, workflowName) {
  const payload = asPlainObject(lastArtifact.payload);
  const passive = payload.interaction_type === 'ui_surface' || lastArtifact.awaiting_response === false;
  const cachedArtifact = {
    tool_name: lastArtifact.tool_name,
    tool_call_id: lastArtifact.tool_call_id || null,
    component_type: lastArtifact.component_type || lastArtifact.tool_name,
    response_available: savedResponseAvailability(lastArtifact),
    workflow_name: workflowName,
    payload,
    display: lastArtifact.display || 'artifact',
    ts: Date.now(),
  };
  const artifactPayload = {
    ...payload,
    ...(passive && {awaiting_response: false}),
    artifact_id: deriveArtifactId(payload, cachedArtifact.tool_call_id || cachedArtifact.tool_name),
  };
  const restoredArtifactMessage = {
    id: `ui-restored-${cachedArtifact.tool_call_id || cachedArtifact.tool_name}`,
    sender: 'agent',
    agentName: artifactPayload.agentName || artifactPayload.agent_name || 'Agent',
    content: artifactPayload.structured_output || artifactPayload,
    isStreaming: false,
    toolCall: {
      tool_name: cachedArtifact.tool_name,
      payload: artifactPayload,
      tool_call_id: cachedArtifact.tool_call_id,
      workflow_name: workflowName,
      onResponse: null,
      display: cachedArtifact.display,
      component_type: cachedArtifact.component_type,
      response_available: cachedArtifact.response_available,
      restored: true,
    },
  };
  return {cachedArtifact, restoredArtifactMessage};
}

// Replay sends history-attached tools in the boundary instead of sending a
// second tool event. Only the authenticated server can confirm a live waiter.
export function restoreInlineReviews(rows, frame, scope, pendingReviews = null) {
  const data = frame?.data;
  const replay = data?.ag2_resume;
  if (frame?.type !== 'chat.resume_boundary' || !Array.isArray(replay?.events)
    || (data.chat_id ?? frame.chat_id) !== scope.chat_id) return rows;

  const matches = part => ['app_id', 'user_id', 'chat_id', 'workflow_name'].every(
    key => scope[key] && (part?.[key] == null || part[key] === scope[key]),
  );
  if (![frame, data, replay].every(matches)) return rows;
  // A partial resume can omit earlier unanswered events.
  if (pendingReviews && replay.start_index === 0) pendingReviews.clear();

  for (const event of replay.events) {
    const meta = event?.metadata;
    const tool = meta?.tool_call;
    const id = tool?.tool_call_id;
    if (typeof id !== 'string' || !id.trim() || tool.display !== 'inline'
      || tool.workflow_name !== scope.workflow_name || tool.data != null
      || !tool.payload || typeof tool.payload !== 'object' || Array.isArray(tool.payload)
      || (tool.component_type !== 'ApprovalCard' && tool.payload.workflow_primitive !== 'approval_card')
      || ![event, meta, tool, tool.payload].every(matches)
      || event.role !== 'assistant' || meta.source === 'general_agent' || meta.source === 'workflow_user'
      || meta.hideInTranscript || ['hidden', 'trace'].includes(meta.ui_visibility)) continue;

    const prior = rows.find(row => row.toolCall?.tool_call_id === id);
    if (prior && (prior.tool_call_completed || prior.toolCall.workflow_name !== scope.workflow_name
      || prior.toolCall.payload?.review_id !== tool.payload.review_id)) continue;
    if (tool.tool_call_completed === true) {
      pendingReviews?.set(id, {completed:true});
      if (prior) rows = rows.map(row => row === prior
        ? {...row, tool_call_completed: true, tool_call_status: tool.tool_call_status} : row);
      continue;
    }
    if (tool.tool_call_status !== 'pending' || tool.tool_call_completed !== false
      || tool.awaiting_response !== true || tool.payload.interaction_type === 'ui_surface'
      || tool.interaction_type === 'ui_surface') continue;

    const available = savedResponseAvailability(tool);
    // Cache identity and availability only to detect a stale card. Never grant a response here.
    if (pendingReviews) {
      if (!pendingReviews.get(id)?.completed) {
        pendingReviews.set(id, {reviewId: tool.payload.review_id, available});
      }
      continue;
    }
    if (prior) {
      // Keep edits and callbacks on a live card. Revoke stale actions.
      if (available && prior.toolCall.response_available !== false) continue;
      rows = rows.map(row => row === prior ? {...row, toolCall: {
        ...row.toolCall, response_available: available, ...(!available && {onResponse: null}),
      }} : row);
      continue;
    }
    const card = buildInlineToolCallMessageFromEvent(tool, scope.workflow_name);
    if (!card) continue;
    card.content = ''; // Preserve the existing transcript text exactly once.
    card.toolCall.response_available = available;
    rows = upsertInlineToolCallMessage(rows, card);
  }
  return rows;
}

export function upsertInlineToolCallMessage(messageList, inlineMessage) {
  if (!inlineMessage) {
    return Array.isArray(messageList) ? messageList : [];
  }

  const messagesList = Array.isArray(messageList) ? [...messageList] : [];
  const messageKey = inlineMessage.metadata?.toolCallId || inlineMessage.toolCall?.tool_call_id;
  const existingIndex = messagesList.findIndex((msg) => (
    messageKey
    && msg?.toolCall
    && (
      msg?.metadata?.toolCallId === messageKey
      || msg?.metadata?.tool_call_id === messageKey
      || msg?.toolCall?.tool_call_id === messageKey
    )
  ));

  if (existingIndex >= 0) {
    const existing = messagesList[existingIndex];
    messagesList[existingIndex] = {
      ...existing,
      ...inlineMessage,
      id: existing.id || inlineMessage.id,
      metadata: {
        ...(existing.metadata || {}),
        ...inlineMessage.metadata,
      },
    };
    return messagesList;
  }

  return [...messagesList, inlineMessage];
}

export function patchToolCallMessage(message, toolCallId, patch) {
  const tool = message?.toolCall;
  if (!tool || (tool.tool_call_id !== toolCallId && message.metadata?.toolCallId !== toolCallId)) return message;
  return {...message, toolCall: {...tool, payload: {...tool.payload, ...patch}}};
}

export function buildComposerArtifactContext(artifactContext) {
  if (!artifactContext || typeof artifactContext !== 'object') {
    return null;
  }

  const payload = asPlainObject(artifactContext.payload);
  const catalog = asPlainObject(payload.catalog);
  const coverage = asPlainObject(catalog.coverage || payload.coverage);
  const artifactVersionIds = asPlainObject(payload.artifact_version_ids);
  const artifactId = artifactContext.artifact_id
    || payload.artifact_id
    || deriveArtifactId(payload, artifactContext.id || payload.tool_call_id || artifactContext.type || null);
  const componentType = payload.component_type || payload.tool_name || artifactContext.type || null;

  const compactContext = {
    id: artifactContext.id || payload.tool_call_id || null,
    type: artifactContext.type || componentType,
    artifact_id: artifactId,
    chat_id: artifactContext.chat_id || null,
    workflow_name: artifactContext.workflow_name || payload.workflow_name || null,
    display: artifactContext.display || payload.display || payload.mode || null,
  };

  if (coverage || Object.keys(artifactVersionIds).length > 0) {
    compactContext.summary = {
      component_type: componentType,
      artifact_version_ids: artifactVersionIds,
      coverage: {
        files: firstFiniteNumber(coverage.file_count, payload.total_files_scanned),
        symbols: firstFiniteNumber(coverage.symbol_count),
        graph_nodes: firstFiniteNumber(coverage.node_count),
        graph_edges: firstFiniteNumber(coverage.edge_count),
      },
      suggested_adjustments_count: Array.isArray(payload.suggested_adjustments)
        ? payload.suggested_adjustments.length
        : 0,
      warnings: compactStringList(payload.warnings || catalog.warnings, 4),
    };
  }

  return compactContext;
}

// Project the already-bound review event into a read-only artifact. No tool response is sent.
export function designPermissionsBreakdownMessage(toolCall) {
  const payload = toolCall?.payload;
  const breakdown = payload?.permissions_breakdown;
  if (toolCall?.workflow_name !== 'DesignDocs' || toolCall.tool_name !== 'save_design_docs_bundle'
    || !toolCall.tool_call_id || !payload?.review_id || !Array.isArray(payload.checkpoints)
    || !Array.isArray(breakdown?.features) || !Array.isArray(breakdown?.access)) return null;
  return {
    id: `permissions-breakdown-${toolCall.tool_call_id}`,
    toolCall: {
      tool_name: toolCall.tool_name,
      component_type: toolCall.component_type,
      tool_call_id: `permissions-breakdown-${toolCall.tool_call_id}`,
      workflow_name: toolCall.workflow_name,
      display: 'artifact',
      payload: {
        review_id: payload.review_id, permissions_breakdown: breakdown,
        checkpoints: payload.checkpoints, permissions_breakdown_only: true, awaiting_response: false,
      },
    },
  };
}

export function refreshOpenPermissionsBreakdown(current, review, awaitingResponse) {
  if (current?.toolCall?.payload?.permissions_breakdown_only !== true
    || awaitingResponse !== true || review?.response_available === false) return current;
  return designPermissionsBreakdownMessage(review) ?? current;
}
