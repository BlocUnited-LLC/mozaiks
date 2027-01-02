const BOUNDARIES = new Set(['run_start', 'run_complete', 'error', 'awaiting_reply', 'resume_boundary', 'tool_call']);
const PAUSED_BOUNDARIES = new Set(['run_complete', 'error', 'awaiting_reply']);
const ACTIVE_BOUNDARIES = new Set(['run_start', 'tool_call']);

const scopeKeyFor = ({ mode, chatId, workflowName }) => (
  mode === 'workflow' && chatId && workflowName ? `${mode}:${chatId}:${workflowName}` : null
);

export const emptyChatStatusProgress = () => ({ scopeKey: null, sequence: null, progress: null, blocked: false });

// Clearing a visible stage must not allow an older transport event to revive it.
export function clearChatStatusProgress(current, scope) {
  const scopeKey = scopeKeyFor(scope);
  if (current.scopeKey !== scopeKey) return { ...emptyChatStatusProgress(), scopeKey };
  return current.progress ? { ...current, progress: null } : current;
}

export function beginChatStatusProgressTurn(current, scope) {
  const cleared = clearChatStatusProgress(current, scope);
  return cleared.blocked ? { ...cleared, blocked: false } : cleared;
}

const taskStatuses = new Set(['waiting', 'running', 'completed', 'failed', 'blocked']);

// This is a display snapshot of the scheduler's graph. Never merge rows from
// different events, or expose arbitrary worker data in the chat.
function buildTaskGraph(event) {
  const graph = event.task_graph;
  if (event.unit !== 'tasks' || typeof event.tool_name !== 'string' || !event.tool_name.trim()
      || graph?.workflow_name !== event.workflow_name || graph?.tool_name !== event.tool_name
      || graph?.stage_id !== event.stage_id
      || typeof graph?.graph_id !== 'string' || !/^[a-f0-9]{64}$/.test(graph.graph_id)
      || !Array.isArray(graph.tasks) || graph.tasks.length !== event.total || event.total > 128) return null;
  const ids = new Set();
  const tasks = [];
  let edges = 0;
  for (const row of graph.tasks) {
    const { task_id, status, depends_on } = row || {};
    if (typeof task_id !== 'string' || !/^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$/.test(task_id)
        || ids.has(task_id) || !taskStatuses.has(status) || !Array.isArray(depends_on)) return null;
    edges += depends_on.length;
    if (edges > 512 || new Set(depends_on).size !== depends_on.length || depends_on.includes(task_id)) return null;
    tasks.push({ task_id, status, depends_on });
    ids.add(task_id);
  }
  if (tasks.some(task => task.depends_on.some(id => !ids.has(id)))
      || tasks.filter(task => task.status === 'completed').length !== event.completed) return null;
  return { graph_id: graph.graph_id, tasks };
}

export function applyChatProgressEvent(current, scope, envelope) {
  const scopeKey = scopeKeyFor(scope);
  if (!scopeKey) return current;
  const event = { ...envelope?.data, ...envelope };
  const type = String(event.type || '').replace(/^chat\./, '');
  if (type !== 'tool_progress' && !BOUNDARIES.has(type)) return current;
  if (event.replay || String(event.chat_id || '') !== String(scope.chatId)) return current;
  if (event.workflow_name && event.workflow_name !== scope.workflowName) return current;

  const active = current.scopeKey === scopeKey ? current : { ...emptyChatStatusProgress(), scopeKey };
  const sequence = Number.isSafeInteger(event.sequence) && event.sequence >= 0 ? event.sequence : null;
  if (sequence !== null && active.sequence !== null && sequence <= active.sequence) return current;
  if (BOUNDARIES.has(type)) {
    const blocked = PAUSED_BOUNDARIES.has(type) || (!ACTIVE_BOUNDARIES.has(type) && active.blocked);
    return { ...active, sequence: sequence ?? active.sequence, progress: null, blocked };
  }

  // Only declared, sequenced workflow stages belong in the shared status strip.
  if (active.blocked || sequence === null || event.workflow_name !== scope.workflowName
      || typeof event.stage_id !== 'string' || !event.stage_id.trim()
      || typeof event.stage_label !== 'string' || !event.stage_label.trim()) return current;
  const completed = event.completed ?? null;
  const total = event.total ?? null;
  if (!(completed === null && total === null)
      && !(Number.isSafeInteger(completed) && Number.isSafeInteger(total)
        && completed >= 0 && total > 0 && total >= completed)) return current;

  const taskGraph = buildTaskGraph(event);
  return {
    scopeKey,
    sequence,
    blocked: false,
    progress: {
      ...(taskGraph && { taskGraph }),
      stageId: event.stage_id,
      label: event.stage_label.trim(),
      completed,
      total,
      unit: typeof event.unit === 'string' ? event.unit.trim() : '',
    },
  };
}

export function getChatStatusProgress(current, scope) {
  return current.scopeKey === scopeKeyFor(scope) ? current.progress : null;
}
