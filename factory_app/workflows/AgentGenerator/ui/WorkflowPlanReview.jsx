import { ApprovalCard, DiagramViewer } from '@mozaiks/chat-ui';
import { useState } from 'react';

function PlanDiagram({ payload }) {
  const [expanded, setExpanded] = useState(false);
  return (
    <details onToggle={event => setExpanded(event.currentTarget.open)}>
      <summary className="cursor-pointer py-2">Workflow diagram</summary>
      {expanded && (
        <DiagramViewer payload={{ ...payload, title: 'Workflow steps', checkpoints: [] }} />
      )}
    </details>
  );
}

export default function WorkflowPlanReview({ payload = {}, onResponse, workflowName }) {
  const respond = (response) => onResponse({ ...response, review_id: payload.review_id });
  return (
    <div className="min-w-0 space-y-4" key={payload.review_id}>
      <ApprovalCard
        payload={payload}
        workflowName={workflowName}
        onResponse={respond}
        onCancel={() => respond({ action: 'cancel', approved: false })}
      />
      {payload.workflow_count > 0 ? <PlanDiagram payload={payload} /> : null}
    </div>
  );
}
