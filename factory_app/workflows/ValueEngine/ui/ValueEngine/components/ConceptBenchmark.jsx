const metrics = {
  actions: 'Actions',
  reentries: 'Repeated entries',
  errors: 'Errors',
  seconds: 'Seconds',
  absolute_error: 'Absolute error',
}
const recordFixture = 'mozaiks.record-pair.v1'
const previews = {
  '@unique-create': 'Create two records',
  '@unique-search': 'Find one record and clear the search',
  '@unique-edit': 'Edit one field',
}
const input = 'block w-full min-w-0 rounded-lg border border-border bg-background p-2 text-sm font-normal text-foreground'
const label = 'block min-w-0 space-y-1.5 font-medium'
const hint = 'text-xs leading-relaxed text-muted-foreground'

function wholeNumber(value) {
  return /^\d+$/.test(value) && Number(value) <= 1000000
}

function CountInput({ title, value, onChange }) {
  return <label className={label}>{title}
    <input className={input} type="number" inputMode="numeric" min="0" max="1000000" step="1"
      value={value} onChange={event => onChange(event.target.value)} />
  </label>
}

export function benchmarkSpec(draft) {
  if (!draft?.enabled) return null
  const automatic = draft.metric === 'actions' && draft.automatic
  const task = draft.task?.trim()
  const fixture = automatic ? recordFixture : draft.fixture?.trim()
  const journey = automatic ? (draft.preview || draft.journey?.trim()) : ''
  if (!task || task.length > 500 || !fixture || fixture.length > 500 || !wholeNumber(draft.limit)
    || (!automatic && fixture === recordFixture)
    || (automatic && !Object.hasOwn(previews, journey) && (!journey || journey.length > 120
      || !/^[A-Za-z0-9][A-Za-z0-9_.-]*-(create|search|edit-[A-Za-z0-9_.-]+)$/.test(journey)))) return null
  return { schema_version: 'mozaiks.benchmark.v1', task, fixture, metric: draft.metric,
    max_value: Number(draft.limit), ...(automatic ? { journey_id: journey } : {}) }
}

export function BenchmarkEditor({ blueprint, draft, onChange, disabled }) {
  const suggestion = blueprint?.market_evidence?.benchmark_suggestion
  const fields = draft || {
    task: (suggestion?.task || blueprint?.opportunity_review?.task || blueprint?.core_jobs?.[0] || '').slice(0, 500),
    fixture: suggestion?.fixture || '',
    metric: suggestion?.metric || 'actions',
    limit: String(suggestion?.max_value ?? ''),
    automatic: false,
    preview: '@unique-create',
    journey: '',
  }
  const edit = patch => onChange({ ...fields, ...patch })
  return <fieldset disabled={disabled} className="min-w-0 space-y-3 text-sm">
    <label className="flex items-center gap-2 font-medium">
      <input type="checkbox" checked={Boolean(fields.enabled)} onChange={event => edit({ enabled: event.target.checked })} />
      {suggestion ? 'Include the suggested benchmark' : 'Set a benchmark for this concept'}
    </label>
    {fields.enabled && <div className="min-w-0 space-y-3 rounded-xl border border-border bg-card p-3">
      <p className={hint}>Approving the concept saves this target. Use the same task and inputs for both apps.
        A lower number is better, and the task must finish correctly.</p>
      <label className={label}>Task to compare
        <textarea className={input} maxLength={500} rows={2} value={fields.task}
          onChange={event => edit({ task: event.target.value })} />
      </label>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <label className={label}>Measure
          <select className={input} value={fields.metric} onChange={event => edit({ metric: event.target.value, automatic: false })}>
            {Object.entries(metrics).map(([id, title]) => <option key={id} value={id}>{title}</option>)}
          </select>
        </label>
        <CountInput title="Maximum allowed" value={fields.limit} onChange={limit => edit({ limit })} />
      </div>
      {fields.metric === 'actions' && <label className="flex items-center gap-2">
        <input type="checkbox" checked={fields.automatic} onChange={event => edit({ automatic: event.target.checked })} />
        Count actions in a Factory preview
      </label>}
      {fields.automatic ? <>
        <label className={label}>What should Factory check?
          <select className={input} value={fields.preview} onChange={event => edit({ preview: event.target.value })}>
            {Object.entries(previews).map(([id, title]) => <option key={id} value={id}>{title}</option>)}
            <option value="">I know the exact journey ID</option>
          </select>
        </label>
        {!fields.preview && <label className={label}>Public record journey ID
          <input className={input} maxLength={120} value={fields.journey} placeholder="customers-create"
            onChange={event => edit({ journey: event.target.value })} />
          <span className={hint}>Examples include customers-create, customers-search or customers-edit-name.</span>
        </label>}
        <p className={hint}>When preview checks are enabled, Factory counts actions on a scripted public page
          using two sample records. It measures only the selected step.
          Disabled checks and missing or ambiguous matches cannot verify this step.</p>
      </> : <>
        <label className={label}>Starting conditions and sample inputs
          <textarea className={input} maxLength={500} rows={2} value={fields.fixture}
            placeholder="Use the same three sample records in an empty workspace."
            onChange={event => edit({ fixture: event.target.value })} />
        </label>
        <p className={hint}>Use sample data only. Include units for any amounts. Record your result in Value Engine after approval.</p>
      </>}
      {!benchmarkSpec(fields) && <p className={hint}>Complete the task, test setup and whole-number maximum (0 to 1,000,000), or uncheck the benchmark to skip it.</p>}
    </div>}
  </fieldset>
}

export function BenchmarkSummary({ spec }) {
  return <section aria-label="Approved benchmark" className="space-y-1 rounded-lg border border-border p-3 text-sm [overflow-wrap:anywhere]">
    <h4 className="font-medium">Approved benchmark</h4>
    <p>{spec.task}</p>
    <p>{metrics[spec.metric]} · {spec.max_value} maximum · Must finish correctly</p>
    <p className={hint}>{spec.journey_id ? 'Optional preview check with two synthetic records · ' +
      (previews[spec.journey_id] || spec.journey_id) : spec.fixture}</p>
  </section>
}

export function ownerMeasurement(draft, protocol) {
  if (!protocol || !draft || draft.protocol_id !== protocol || !wholeNumber(draft.value)
    || !['yes', 'no'].includes(draft.correct)) return null
  return { protocol_id: protocol, value: Number(draft.value), correct: draft.correct === 'yes' }
}

export function MeasurementEditor({ scope, draft, onChange, disabled }) {
  const edit = patch => onChange({ ...draft, ...patch })
  return <fieldset className="min-w-0 space-y-2" disabled={disabled}>
    <label className="flex items-center gap-2 font-medium">
      <input type="checkbox" checked={Boolean(draft)} onChange={event => onChange(event.target.checked
        ? { protocol_id: scope.benchmark_protocol_id, value: '', correct: '' } : undefined)} />
      Add my measurement to this observation
    </label>
    {draft && <>
      <div className="grid grid-cols-1 gap-3 sm:grid-cols-2">
        <CountInput title={metrics[scope.concept.benchmark.metric]} value={draft.value} onChange={value => edit({ value })} />
        <label className={label}>Did the task finish correctly?
          <select className={input} value={draft.correct} onChange={event => edit({ correct: event.target.value })}>
            <option value="">Choose an outcome</option>
            <option value="yes">Yes</option><option value="no">No</option>
          </select>
        </label>
      </div>
      <p className={hint}>Use the approved test setup and a whole number from 0 to 1,000,000. Describe what you tried in the note above.</p>
    </>}
  </fieldset>
}

export function OwnerResult({ result }) {
  return <p className="text-sm">Your measurement · {metrics[result.metric]} · {result.value}
    {' · '}{result.target === 'met' ? 'Target met' : 'Target missed'}
    {!result.correct && ' · Task did not finish correctly'}</p>
}
