import { useEffect, useRef, useState } from 'react'
import { Button } from '../primitives/Button.jsx'
import { featureName } from '../lib/subscriptionFeatures.js'

const field = 'w-full min-w-0 rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground'
const card = 'space-y-4 rounded-xl border border-border bg-card p-4 text-foreground sm:p-5'
const caption = 'text-sm text-muted-foreground'

function price(plan) {
  if (!plan) return 'Unavailable'
  if (!plan.price) return 'No recurring price'
  const { currency, amount_cents, interval } = plan.price
  return `${currency.toUpperCase()} ${(amount_cents / 100).toFixed(2)} / ${interval}`
}

function PriceFields({ plan, onChange }) {
  const [amount, setAmount] = useState(() => plan.price.amount_cents ? (plan.price.amount_cents / 100).toFixed(2) : '')
  const update = patch => onChange({ ...plan.price, ...patch, display: null })
  return <div className="flex flex-wrap items-end gap-2">
    <label className="min-w-28 flex-1 text-sm">Price ({plan.price.currency.toUpperCase()})
      <input className={field} aria-label={`Price for ${plan.label}`} type="number" min="0.01" max="999999.99"
        step="0.01" required inputMode="decimal" value={amount} onChange={event => {
          const input = event.target
          setAmount(input.value)
          update({ amount_cents: input.validity.valid ? Math.round(Number(input.value) * 100) : 0 })
        }} />
    </label>
    <label className="text-sm">Every
      <select className={field} aria-label={`Billing interval for ${plan.label}`} value={plan.price.interval}
        onChange={event => update({ interval: event.target.value })}>
        {['day', 'week', 'month', 'year'].map(interval => <option key={interval}>{interval}</option>)}
      </select>
    </label>
  </div>
}

function Changes({ preview }) {
  return <section className={card} aria-label="Change preview">
    <h3 className="font-semibold">Change preview</h3>
    <p>New purchases use the published terms immediately. {preview.affected} existing subscriptions affected.</p>
    <p className={caption}>{preview.transition
      ? 'Existing subscribers move at an eligible renewal after required notice and consent. Deferred changes stay on their old terms.'
      : 'Existing subscribers keep their price, features, limits and allowances while active. Customers on the default plan without a subscription use the new access rules immediately.'}</p>
    <ul className="divide-y divide-border">
      {preview.changes.map(({ plan_id, before, after, replacement }) => {
        const previous = before?.capabilities || []
        const next = after?.capabilities || []
        const added = next.filter(key => !previous.includes(key))
        const removed = previous.filter(key => !next.includes(key))
        return <li key={plan_id} className="space-y-1 py-3 text-sm">
          <strong>{after?.label || before.label}</strong>
          <p>{before ? price(before) : 'New plan'} → {after ? price(after) : 'Retired from new sales'}</p>
          {replacement && <p>Replacement plan · {replacement}</p>}
          {added.length > 0 && <p>Added · {added.map(featureName).join(', ')}</p>}
          {removed.length > 0 && <p>Removed · {removed.map(featureName).join(', ')}</p>}
        </li>
      })}
    </ul>
    {preview.transition && preview.recipients?.length > 0 && <details>
      <summary className="cursor-pointer text-sm font-medium">Review recipients and renewal dates</summary>
      <ul className="divide-y divide-border">
        {preview.recipients.map((person, index) => <li className="py-2 text-sm" key={index}>
          <strong>{person.label}</strong> · {person.status?.replaceAll('_', ' ')}
          {person.before && <p>{person.before} → {person.after || 'Keep existing terms'}</p>}
          <p>Renewal {person.renewal_at} · Decision by {person.deadline} · First affected charge {person.first_charge_at || 'deferred'}</p>
        </li>)}
      </ul>
    </details>}
  </section>
}

/** Mount once per authenticated owner and app. The host resolves the seller and selected build. */
export function CustomerPlansEditor({ request, onChat, chatLabel }) {
  const [state, setState] = useState(null)
  const [plans, setPlans] = useState([])
  const [loadId, setLoadId] = useState(0)
  const [replacements, setReplacements] = useState({})
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [notice, setNotice] = useState('')
  const [transition, setTransition] = useState(false)
  const [confirmed, setConfirmed] = useState(false)
  const [prompt, setPrompt] = useState('')
  const [resumeFailed, setResumeFailed] = useState(false)
  const [adding, setAdding] = useState(false)
  const [newPlan, setNewPlan] = useState({ label: '', plan_id: '' })
  const flight = useRef(null)
  const form = useRef(null)
  const firstRequest = useRef(request)

  function load(next) {
    // Local discard restores the saved price even when the catalog version is unchanged.
    setLoadId(id => id + 1)
    setState(next)
    setPlans(next.draft || next.live)
    setReplacements(next.replacements || {})
    setTransition(Boolean(next.preview?.transition))
    setConfirmed(false)
    setAdding(false)
    setResumeFailed(false)
  }

  async function run(action) {
    if (flight.current) return
    const token = Symbol()
    flight.current = token
    setBusy(true)
    setError('')
    setNotice('')
    try {
      const result = await action()
      if (result && token === flight.current) {
        load(result)
        if (state && result.revision !== state.revision) setNotice('Customer plans published.')
        else if (result.draft && !result.preview) setNotice('Draft saved. Live terms are unchanged.')
      }
    } catch (err) {
      if (token === flight.current) setError(err.message || 'Could not update Customer plans.')
    } finally {
      if (token === flight.current) {
        flight.current = null
        setBusy(false)
      }
    }
  }

  useEffect(() => {
    run(() => firstRequest.current('GET'))
    return () => { flight.current = null }
  }, [])

  const alert = error && <div role="alert" className="flex flex-wrap items-center gap-2 text-destructive">
    {error}<Button variant="outline" disabled={busy} onClick={() => run(() => request('GET'))}>Reload saved plans</Button>
  </div>
  if (!state) return alert || <p role="status">Loading customer plans…</p>

  const current = state.draft || state.live
  const dirty = JSON.stringify(plans) !== JSON.stringify(current) ||
    JSON.stringify(replacements) !== JSON.stringify(state.replacements)
  const resuming = Boolean(state.chat_id && !dirty)
  const chatRequest = resuming && !resumeFailed ? '' : prompt.trim()
  async function openChat(saved) {
    try {
      await onChat(saved, chatRequest)
    } catch (err) {
      if (resuming) setResumeFailed(true)
      throw err
    }
  }
  const preview = !dirty && state.preview?.transition === transition ? state.preview : null
  const retired = state.live.filter(item => !plans.some(plan => item.plan_id === plan.plan_id))
  const pending = ['syncing', 'pending', 'failed'].includes(state.sync.status)
  const send = (action, args = {}) => request('POST', { version: state.version, action, ...args })
  const live = key => state.live.find(plan => plan.plan_id === key)
  const update = (id, patch) => setPlans(rows => rows.map(plan => plan.plan_id === id ? { ...plan, ...patch } : plan))
  const save = () => send('save', { plans, replacements })
  const submit = callback => {
    if (!form.current.reportValidity()) return
    run(async () => {
      const saved = dirty ? await save() : state
      if (dirty && flight.current) load(saved)
      if (flight.current) return callback(saved)
    })
  }
  const add = () => {
    const id = newPlan.plan_id.trim()
    if (!id.match(/^[a-z0-9_-]{1,64}$/) || !newPlan.label.trim() || [...plans, ...state.live].some(plan => plan.plan_id === id)) {
      setError('Use a unique lowercase plan ID and a name.')
      return
    }
    const currency = plans.find(item => item.price)?.price.currency || 'usd'
    setPlans([...plans, { label: newPlan.label.trim(), plan_id: id, capabilities: [], price: { currency, interval: 'month', amount_cents: 0 } }])
    setNewPlan({ label: '', plan_id: '' })
    setAdding(false)
    setError('')
  }
  return <div className="min-w-0 space-y-5" aria-busy={busy}>
    <div role="status" className={caption}>
      Live revision {state.revision} · {dirty ? 'Unsaved changes' : state.draft ? 'Draft saved' : 'Up to date'}
      {pending && <p>Sync {state.sync.status}. The prior catalog stays live until sync finishes.</p>}
      {state.sync.message && <p>{state.sync.message}</p>}
      {notice && <p>{notice}</p>}
    </div>
    <fieldset disabled={busy || pending} className="min-w-0 space-y-5">
      <form ref={form} onSubmit={event => event.preventDefault()} className="space-y-5">
        <section className={card}>
          <h3 className="font-semibold">Plan features</h3>
          <p className={caption}>Changes stay in your draft until you publish. Account access, billing and protected actions stay available.</p>
          {state.features.length ? <div tabIndex={0} role="region" aria-label="Plan comparison" className="overflow-x-auto">
            <table className="w-full text-sm">
              <caption className="sr-only">Feature access by plan. Changed cells show the live setting.</caption>
              <thead><tr><th className="py-3 text-left" scope="col">Feature</th>
                {plans.map(plan => <th scope="col" className="min-w-28 px-3" key={plan.plan_id}>{plan.label}</th>)}
              </tr></thead>
              <tbody>{state.features.map(key => <tr className="border-t border-border" key={key}>
                <th scope="row" className="min-w-36 py-3 text-left font-medium">{featureName(key)}</th>
                {plans.map(plan => {
                  const checked = plan.capabilities.includes(key)
                  const prior = live(plan.plan_id)?.capabilities.includes(key)
                  return <td key={plan.plan_id} className="px-2 text-center">
                    <label className="inline-flex min-h-11 min-w-11 flex-col items-center justify-center gap-1 py-2">
                      <input type="checkbox" className="size-5 accent-primary" checked={checked}
                        aria-label={`${featureName(key)} on ${plan.label}`}
                        onChange={() => update(plan.plan_id, { capabilities: checked
                          ? plan.capabilities.filter(item => item !== key) : [...plan.capabilities, key].sort() })} />
                      {prior !== checked && <span className="text-xs text-muted-foreground">{prior == null ? 'New' : prior ? 'Live · on' : 'Live · off'}</span>}
                    </label>
                  </td>
                })}
              </tr>)}</tbody>
            </table>
          </div> : <p className={caption}>This build has no configurable module features. Use app refinement to add a feature.</p>}
        </section>
        <section className={card}>
          <h3 className="font-semibold">Prices and availability</h3>
          <div className="grid gap-4 md:grid-cols-2">
            {plans.map(plan => <div className="min-w-0 space-y-3 rounded-lg border border-border p-3" key={plan.plan_id}>
              <strong>{plan.label}</strong>
              {plan.description && <p className="text-sm">{plan.description}</p>}
              <p className={caption}>{live(plan.plan_id) ? 'Live · ' + price(live(plan.plan_id)) : 'New plan'}</p>
              {plan.plan_id === state.default_plan_id ? <p className={caption}>Default plan · protected</p> : <>
                {plan.price && <PriceFields key={loadId} plan={plan} onChange={value => update(plan.plan_id, { price: value })} />}
                <Button variant="outline" size="sm" onClick={() => {
                  setPlans(plans.filter(item => item.plan_id !== plan.plan_id))
                  setReplacements(Object.fromEntries(Object.entries(replacements).filter(([, target]) => target !== plan.plan_id)))
                }}>{live(plan.plan_id) ? 'Retire from new sales' : 'Remove draft plan'}</Button>
              </>}
            </div>)}
          </div>
        </section>
      </form>
      {retired.map(plan => <div key={plan.plan_id} className={card}>
        <strong>{plan.label} · retiring from new sales</strong>
        <label className="block text-sm">Replacement plan
          <select className={field} value={replacements[plan.plan_id] || ''} onChange={event => {
            const next = { ...replacements }
            if (event.target.value) next[plan.plan_id] = event.target.value
            else delete next[plan.plan_id]
            setReplacements(next)
          }}>
            <option value="">Keep existing subscriptions</option>
            {plans.map(item => <option key={item.plan_id} value={item.plan_id}>{item.label} · {price(item)}</option>)}
          </select>
        </label>
        <Button variant="outline" onClick={() => {
          setPlans([...plans, plan])
          setReplacements(Object.fromEntries(Object.entries(replacements).filter(([key]) => key !== plan.plan_id)))
        }}>Undo retirement</Button>
      </div>)}
      {!adding ? <Button variant="outline" onClick={() => setAdding(true)}>Add a plan</Button> :
        <div className={card}>
          <label className="block text-sm">Plan name<input value={newPlan.label} className={field} maxLength={100}
            onChange={event => setNewPlan({ ...newPlan, label: event.target.value })} /></label>
          <label className="block text-sm">Plan ID<input value={newPlan.plan_id} className={field} maxLength={64}
            onChange={event => setNewPlan({ ...newPlan, plan_id: event.target.value })} /></label>
          <div className="flex gap-2"><Button onClick={add}>Add to draft</Button>
            <Button variant="outline" onClick={() => setAdding(false)}>Cancel</Button></div>
        </div>}
      {onChat && <div className={card}>
        <h3 className="font-semibold">Subscription chat</h3>
        {resuming && resumeFailed && <p className={caption}>
          Retry to resume. If the previous chat ended, enter a new request to start another chat with these plans.
        </p>}
        {(!resuming || resumeFailed) && <label className="block text-sm">What would you like to change?
          <textarea className={field} rows={2} maxLength={3000} value={prompt} onChange={event => setPrompt(event.target.value)} />
        </label>}
        <p className={caption}>The chat uses this draft. You can review and publish the changes here.</p>
        <Button variant="outline" disabled={!resuming && !chatRequest} onClick={() => submit(openChat)}>
          {dirty ? 'Save draft and open subscription chat' : resuming && !chatRequest ? 'Resume subscription chat' : chatLabel || 'Open subscription chat'}
        </Button>
      </div>}
      {state.can_transition && (dirty || state.draft) && <label className="flex items-start gap-2 text-sm">
        <input type="checkbox" checked={transition} onChange={event => { setTransition(event.target.checked); setConfirmed(false) }} />
        Move existing subscribers at their next eligible renewal. Leave unchecked to grandfather existing subscribers.
      </label>}
      <div className="flex flex-wrap gap-2">
        {dirty && <Button variant="outline" onClick={() => submit(saved => saved)}>Save draft</Button>}
        {(dirty || state.draft) && <Button onClick={() => submit(saved =>
          request('POST', { action: 'preview', version: saved.version, transition }))}>Preview changes</Button>}
        {(dirty || state.draft) && <Button variant="outline" onClick={() =>
          run(() => state.draft ? send('discard') : state)}>Discard changes</Button>}
      </div>
      {!dirty && !state.draft && state.history.length > 0 && <details>
        <summary className="cursor-pointer">Revision history</summary>
        {[...state.history].reverse().map(item => <div key={item.revision} className="flex flex-wrap items-center justify-between gap-2 py-2">
          <span className={caption}>Revision {item.revision} · replaced {new Date(item.published_at).toLocaleString()}</span>
          <Button variant="outline" size="sm" onClick={() => run(() => send('rollback', { revision: item.revision }))}>Restore as draft</Button>
        </div>)}
      </details>}
    </fieldset>
    {state.sync.status === 'failed' && state.draft && <section aria-label="Recover unpublished draft" className={card}>
      <p>Your draft is still saved. Refresh the subscriber impact before editing or publishing again, or discard the unpublished draft.</p>
      <div className="flex flex-wrap gap-2">
        <Button variant="outline" disabled={busy} onClick={() =>
          run(() => send('preview', { transition }))}>Refresh change preview</Button>
        <Button variant="outline" disabled={busy} onClick={() =>
          run(() => send('discard'))}>Discard unpublished draft</Button>
      </div>
    </section>}
    {preview && <>
      <Changes preview={preview} />
      {preview.transition && <label className="flex items-start gap-2 text-sm">
        <input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />
        I reviewed affected subscribers, dates and replacement terms. Confirm the renewal transition.
      </label>}
      <Button disabled={busy || (preview.transition && !confirmed)} onClick={() =>
        run(() => send('publish', { preview_id: preview.preview_id, confirm_transition: confirmed }))}>
        {pending ? 'Retry sync' : 'Publish customer plans'}
      </Button>
    </>}
    {alert}
  </div>
}
