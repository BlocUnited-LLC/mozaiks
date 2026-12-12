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
