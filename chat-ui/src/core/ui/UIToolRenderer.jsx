import React from 'react';
import { useChatUI } from '../../context/ChatUIContext';
import PrimitiveRenderer from '../../primitives/PrimitiveRenderer';
import { isCoreArtifact } from '../../primitives/utils';

/**
 * UIToolRenderer
 *
 * The OSS-friendly contract here is: chat-ui renders UI tools only if the host
 * provides a renderer function (via ChatUIProvider `uiToolRenderer`).
 *
 * This avoids coupling @mozaiks/chat-ui to any workflow registry implementation.
 */
export const WorkflowToolSurface = ({ event, onResponse, className = '', onArtifactAction, actionStatusMap, uiToolRenderer }) => {
  if (!event || !event.tool_name) {
    return null;
  }

  // Keep the same form mounted across a waiter recheck. An inactive card
  // may retain a typed rationale but cannot submit it.
  const inactive = event.response_available === false;
  const approval = event.display === 'inline'
    && (event.component_type === 'ApprovalCard' || event.payload?.workflow_primitive === 'approval_card');
  if (inactive || (approval && event.response_available === true)) {
    return (
      <div className={className} role={inactive ? 'region' : undefined} aria-label={inactive ? 'Inactive saved review' : undefined}>
        {inactive && <p role="status">
          This saved review is not active. If the workflow is unfinished, send a message
          in this chat to resume it and request a fresh review. This saved review cannot accept a decision.
        </p>}
        <div ref={element => { if (element) element.inert = inactive; }} aria-disabled={inactive || undefined}>
          <WorkflowToolSurface
            event={{...event, response_available: undefined}}
            onResponse={inactive ? async () => { throw new Error('This saved review is not active.'); } : onResponse}
            onArtifactAction={inactive ? undefined : onArtifactAction}
            actionStatusMap={inactive ? undefined : actionStatusMap}
            uiToolRenderer={uiToolRenderer}
            className={inactive ? 'opacity-60' : ''}
          />
        </div>
      </div>
    );
  }

  const payload = event.payload || {};
  const isCore = isCoreArtifact(payload) || (typeof event.tool_name === 'string' && event.tool_name.startsWith('core.'));
  const hasArtifactType = payload?.artifact_type || payload?.data?.artifact_type;
  const corePayload = isCore && !hasArtifactType
    ? { ...payload, artifact_type: event.tool_name }
    : payload;

  if (typeof uiToolRenderer === 'function') {
    try {
      const rendered = uiToolRenderer(event, onResponse, {
        onArtifactAction,
        actionStatusMap,
      });
      if (rendered !== null && rendered !== undefined) {
        return <div className={className}>{rendered}</div>;
      }
    } catch (err) {
      // Do not hard-fail the whole chat UI if a host renderer throws.
      console.error('❌ UIToolRenderer: host uiToolRenderer threw', err);
      if (isCore) {
        return (
          <div className={className}>
            <PrimitiveRenderer
              payload={corePayload}
              onAction={onArtifactAction}
              actionStatusMap={actionStatusMap}
            />
          </div>
        );
      }
      return (
          <div className={className}>
            <div className="text-xs text-[var(--color-warning)]">
            UI tool renderer error: {event.tool_name}
          </div>
        </div>
      );
    }
  }

  if (isCore) {
    return (
      <div className={className}>
        <PrimitiveRenderer
          payload={corePayload}
          onAction={onArtifactAction}
          actionStatusMap={actionStatusMap}
        />
      </div>
    );
  }

  // Default: render nothing (workflow UI tools are an optional integration).
  return null;
};

export default function UIToolRenderer(props) {
  const { uiToolRenderer } = useChatUI();
  return <WorkflowToolSurface {...props} uiToolRenderer={uiToolRenderer} />;
}
