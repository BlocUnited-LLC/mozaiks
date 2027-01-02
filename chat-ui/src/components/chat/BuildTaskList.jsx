import { FiCheckCircle, FiChevronDown, FiCircle, FiAlertCircle, FiLoader } from 'react-icons/fi';

function taskLabel(id) {
  return id.replace(/[_.-]+/g, ' ').trim().replace(/^./, letter => letter.toUpperCase());
}

const icons = { completed: FiCheckCircle, running: FiLoader, waiting: FiCircle, failed: FiAlertCircle, blocked: FiAlertCircle };

function taskStatus(task, finished) {
  if (task.status === 'waiting') {
    const waiting = task.depends_on.filter(id => !finished.has(id));
    if (waiting.length) return `Waiting for ${taskLabel(waiting[0])}${waiting.length > 1 ? ` +${waiting.length - 1}` : ''}`;
  }
  return taskLabel(task.status);
}

// A live checkpoint view only. No task selection or chat input handler.
export default function BuildTaskList({ graph }) {
  const finished = new Set(graph.tasks.filter(row => row.status === 'completed').map(row => row.task_id));

  return (
    <details className="group w-full min-w-0 border-t border-border">
      <summary className="flex cursor-pointer list-none items-center gap-2 py-2 font-medium">
        <FiChevronDown aria-hidden="true" className="shrink-0 group-open:rotate-180" />
        Build tasks
      </summary>
      <ul aria-label="Build tasks" className="max-h-[24dvh] overflow-y-auto">
        {graph.tasks.map(task => {
          const Icon = icons[task.status];
          return (
            <li key={task.task_id} className="flex items-center gap-2 py-2">
              <Icon aria-hidden="true" className="shrink-0" />
              <span className="min-w-0 flex-1 break-words">{taskLabel(task.task_id)}</span>
              <span className="max-w-[52%] break-words text-right text-muted-foreground">{taskStatus(task, finished)}</span>
            </li>
          );
        })}
      </ul>
    </details>
  );
}
