import {
  designPermissionsBreakdownMessage, restoreInlineReviews, upsertInlineToolCallMessage,
} from './inlineSurfaces';

function isApproval(tool) {
  return tool?.component_type === 'ApprovalCard' || tool?.payload?.workflow_primitive === 'approval_card';
}

// One instance per embedded socket scope. React may defer transcript updates,
// so the send guards need the current waiter before the next render.
export function embeddedReviews(scope, setMessages) {
  const reviews = new Map();
  let terminal = false;
  const matches = part => Object.entries(scope).every(([key, value]) =>
    value && (part?.[key] == null || part[key] === value))
    && (part?.workflow == null || part.workflow === scope.workflow_name);
  const blocked = () => [...reviews.values()].some(review => review.available);

  function settle(id, completed = false) {
    const previous = reviews.get(id);
    if (previous?.completed) return;
    reviews.set(id, {...previous, completed, available: false});
    if (previous) setMessages(rows => rows.map(row => {
      if (row.toolCall?.tool_call_id !== id) return row;
      return completed ? {...row, tool_call_completed: true}
        : {...row, toolCall: {...row.toolCall, response_available: false}};
    }));
  }

  function suspend(ended = false) {
    terminal ||= ended;
    for (const [id, review] of reviews) if (review.available) settle(id);
  }

  function receive(row, available) {
    const tool = row.toolCall;
    const id = tool.tool_call_id;
    const reviewId = tool.payload.review_id;
    const previous = reviews.get(id);
    if (terminal || previous?.completed || (previous && previous.reviewId !== reviewId)) return 'ignored';
    if (previous && previous.available === available) return 'ignored';
    const breakdown = Boolean(designPermissionsBreakdownMessage(tool));
    if (breakdown && !previous) {
      // History and standalone replay are not ordered relative to one another.
      // ChatInterface displays only the last permissions review.
      for (const [key, prior] of reviews) {
        if (!prior.breakdown) continue;
        if (!available) return 'ignored';
        settle(key, true);
      }
    }
    reviews.set(id, {reviewId, available, breakdown});
    setMessages(rows => upsertInlineToolCallMessage(rows, {
      ...row, toolCall: {...tool, response_available: available},
    }));
    return 'review';
  }

  function boundary(frame) {
    const replay = frame.data?.ag2_resume;
    if (!replay || ![frame, frame.data, replay].every(matches) || !Array.isArray(replay.events)) return;
    // Full replay replaces availability. A partial replay can omit a live
    // waiter. Neither omission nor disconnection is evidence of completion.
    const conflicts = new Set();
    const events = replay.events.filter(event => {
      const tool = event?.metadata?.tool_call;
      const id = tool?.tool_call_id;
      if (reviews.has(id) && reviews.get(id).reviewId !== tool?.payload?.review_id) {
        conflicts.add(id);
        return false;
      }
      return [event, event?.metadata, tool, tool?.payload].every(matches)
        && (tool?.corr == null || tool.corr === id)
        && (tool?.payload?.tool_call_id == null || tool.payload.tool_call_id === id);
    });
    const scoped = {...frame, data: {...frame.data, ag2_resume: {...replay, events}}};
    const seen = new Map();
    restoreInlineReviews([], scoped, scope, seen);
    for (const [id, review] of seen) if (review.completed) settle(id, true);
    if (replay.start_index === 0) {
      for (const [id, review] of reviews) if (review.available && !seen.has(id) && !conflicts.has(id)) settle(id);
    }
    for (const row of restoreInlineReviews([], scoped, scope)) {
      receive(row, row.toolCall.response_available === true);
    }
  }

  function inline(row, raw, event) {
    const tool = row.toolCall;
    const id = tool.tool_call_id;
    if (!isApproval(tool)) return reviews.has(id) ? 'ignored' : null;
    // A standalone replay can be the first frame, before any history. It
    // carries a tool ID and workflow, but may omit socket-bound identity.
    const data = raw.data ?? raw;
    if (![raw, data, tool, tool.payload].every(matches)
      || typeof id !== 'string' || !id.trim()
      || (data.tool_call_id ?? data.corr) !== id
      || [raw.tool_call_id, raw.corr, data.corr, tool.payload.tool_call_id].some(key => key != null && key !== id)) return 'ignored';
    const replay = raw.replay === true || data.replay === true;
    if (replay && data.workflow_name !== scope.workflow_name) return 'ignored';
    if (reviews.has(id) && reviews.get(id).reviewId !== tool.payload.review_id) return 'ignored';
    if (event.tool_call_completed === true) { settle(id, true); return 'ignored'; }
    if (tool.payload.interaction_type === 'ui_surface' || event.awaiting_response !== true) return replay || reviews.has(id) ? 'ignored' : null;
    const available = replay ? data.response_available === true && raw.response_available !== false
      && (data.tool_call_status == null || data.tool_call_status === 'pending')
      : event.response_available !== false;
    return receive(row, available);
  }

  return {boundary, inline, blocked, suspend, settle, get: id => reviews.get(id)};
}
