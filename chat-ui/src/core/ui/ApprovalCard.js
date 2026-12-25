import { useRef, useState } from 'react';
import { Alert, Button, StatusPill, SurfaceCard } from '../../ui/primitives/index.js';
import { normalizePrimitiveActions, sendPrimitiveResponse } from './workflowPrimitiveUtils.js';

const fallbackActions = [
  { id: 'approve', label: 'Approve', variant: 'primary', approved: true },
  { id: 'request_changes', label: 'Request Changes', variant: 'secondary', approved: false },
];

export default function ApprovalCard({ payload = {}, onResponse, onCancel, workflowName, toolCallId }) {
  const [rationale, setRationale] = useState('');
  const [submittingAction, setSubmittingAction] = useState('');
  const [requestingChanges, setRequestingChanges] = useState(false);
  const [unconfirmed, setUnconfirmed] = useState(null);
  const responseInFlight = useRef(false);
  const actions = normalizePrimitiveActions(payload, fallbackActions);
  const checkpoints = Array.isArray(payload.checkpoints) ? payload.checkpoints : payload.items || [];

  const breakdown = payload.permissions_breakdown;
  const canOpenBreakdown = breakdown && typeof payload.openPermissionsBreakdown === 'function';
  const submit = async (action) => {
    if (responseInFlight.current) return;
    if (canOpenBreakdown && action.id === 'request_changes' && !requestingChanges) {
      setRequestingChanges(true);
      return;
    }
    responseInFlight.current = true;
    setUnconfirmed(null);
    setSubmittingAction(action.id);
    try {
      await sendPrimitiveResponse(onResponse, action, {
        rationale: rationale.trim(),
        workflow_name: workflowName,
      });
    } catch {
      // The host can supply more specific guidance on the same card.
      setUnconfirmed({ toolCallId, reviewId: payload.review_id });
    } finally {
      responseInFlight.current = false;
      setSubmittingAction('');
    }
  };

  if (breakdown && payload.permissions_breakdown_only === true) {
    return (
      <SurfaceCard title="Permissions breakdown">
        <div className="space-y-4 break-words">
          <div>
            <h3 className="font-semibold">Features</h3>
            <ul>{breakdown.features.map((feature, index) => <li key={index}>{feature}</li>)}</ul>
          </div>
          <div>
            <h3 className="font-semibold">Who can do what</h3>
            {breakdown.access.length ? (
              <ul>{breakdown.access.map((entry, index) => <li key={index}>{entry}</li>)}</ul>
            ) : <p>No role grants, sharing rules, restricted pages, or packs are listed.</p>}
            <p>Signing in does not assign a role. Record ownership still applies.</p>
          </div>
          <details>
            <summary>Technical details</summary>
            <ul>{checkpoints.map((checkpoint, index) => <li key={index}>{checkpoint}</li>)}</ul>
          </details>
        </div>
      </SurfaceCard>
    );
  }

  const failedHere = unconfirmed && unconfirmed.toolCallId === toolCallId && unconfirmed.reviewId === payload.review_id;
  const error = payload.error || (failedHere ? 'The server did not confirm your decision. Check this chat for the outcome.' : '');
  return (
    <SurfaceCard
      title={payload.title || 'Approval required'}
      subtitle={payload.summary || 'Review the details below and choose how the workflow should proceed.'}
      headerAction={canOpenBreakdown ? null : (
        <div className="flex flex-wrap items-center justify-end gap-2">
          <StatusPill label={payload.status || 'ready'} tone="default" />
        </div>
      )}
    >
      <div className="space-y-4">
        {error ? <Alert key={error} message={error} variant="warning" /> : null}

        {!canOpenBreakdown && checkpoints.length > 0 ? (
          <ul className="space-y-2">
            {checkpoints.map((checkpoint, index) => (
              <li key={`${index}-${String(checkpoint)}`} className="rounded-md border border-border/60 bg-muted/30 px-3 py-2 text-sm text-foreground">
                {typeof checkpoint === 'string'
                  ? checkpoint
                  : checkpoint?.label || checkpoint?.title || checkpoint?.summary || `Checkpoint ${index + 1}`}
              </li>
            ))}
          </ul>
        ) : null}

        {payload.capture_rationale !== false && (!canOpenBreakdown || requestingChanges) ? (
          <label className="block space-y-2">
            <span className="text-sm font-medium text-foreground">{canOpenBreakdown ? 'Requested changes' : 'Optional rationale'}</span>
            <textarea
              value={rationale}
              onChange={(event) => setRationale(event.target.value)}
              rows={3}
              maxLength={canOpenBreakdown ? 4000 : undefined}
              autoFocus={Boolean(canOpenBreakdown && requestingChanges)}
              className="w-full rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground shadow-sm outline-none focus:border-primary"
              placeholder={payload.rationale_placeholder || 'Add context for your decision.'}
            />
          </label>
        ) : null}

        <div className="flex flex-wrap gap-3">
          {canOpenBreakdown && (
            <Button label="View breakdown" variant="secondary" onClick={payload.openPermissionsBreakdown} />
          )}
          {actions.map((action) => (
            <Button
              key={action.id}
              label={submittingAction === action.id ? 'Submitting…' : (canOpenBreakdown && requestingChanges && action.id === 'request_changes' ? 'Send requested changes' : action.label)}
              variant={action.variant}
              disabled={Boolean(submittingAction) || Boolean(canOpenBreakdown && requestingChanges && action.id === 'request_changes' && !rationale.trim())}
              onClick={() => submit(action)}
              data-testid={`approval-action-${action.id}`}
            />
          ))}
          {onCancel && !canOpenBreakdown ? (
            <Button
              label="Cancel"
              variant="ghost"
              disabled={Boolean(submittingAction)}
              onClick={() => onCancel({ status: 'cancelled', action: 'cancel' })}
              data-testid="approval-action-cancel"
            />
          ) : null}
        </div>
      </div>
    </SurfaceCard>
  );
}
