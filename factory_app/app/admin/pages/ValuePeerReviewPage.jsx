import { useEffect, useRef, useState } from 'react'
import { useLocation } from 'react-router-dom'
import { useChatUI } from '@mozaiks/chat-ui/context/ChatUIContext'
import { studioFetch } from './studioApi.js'

const tokenPattern = /^[A-Za-z0-9_-]{43}$/
const action = 'rounded-lg border border-border bg-background px-4 py-2 font-medium text-foreground disabled:opacity-50'
const field = 'block w-full rounded-lg border border-border bg-background p-3 text-sm font-normal text-foreground'

async function send(path, data, signal) {
  const response = await studioFetch(path, { method: 'POST', cache: 'no-store', signal,
    headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data) })
  if (!response.ok) throw new Error('Unavailable')
  return response.json()
}

export function InvitePeer({ scope, question, refresh }) {
  const [text, edit] = useState(question || '')
  const [invite, show] = useState(null)
  const [busy, setBusy] = useState(false)
  const [message, say] = useState('')
  const active = useRef(null)
  useEffect(() => () => active.current?.abort(), [])
  const base = '/api/studio/apps/' + encodeURIComponent(scope.dashboard_app_id) + '/documents/'
    + encodeURIComponent(scope.artifact_version_id) + '/peer-invites'

  async function update(revoke) {
    if (active.current || !text.trim()) return
    const controller = new AbortController()
    active.current = controller
    setBusy(true)
    say('')
    try {
      const data = await send(base + (revoke ? '/revoke' : ''),
        revoke ? { token: invite.token } : { question: text.trim() }, controller.signal)
      if (controller.signal.aborted) return
      if (revoke && data.success) { show(null); say('Link closed.'); return }
      if (revoke || !tokenPattern.test(data.token)) throw new Error()
      show(data)
    } catch {
      if (!controller.signal.aborted) say('Could not confirm the link. Check this concept and try again.')
    } finally {
      active.current = null
      setBusy(false)
    }
  }

  const url = invite ? window.location.origin + '/peer-review#' + invite.token : ''
  return <details className="space-y-3 rounded-xl border border-border p-4">
    <summary className="cursor-pointer font-medium">Ask a real peer</summary>
    <p>Only the question will be shared. Remove private names and details. Anyone with this link can sign in and reply once. No message is sent for you.</p>
    <label className="block space-y-1">Question for a peer
      <textarea className={field} value={text} maxLength={500} rows={3} disabled={busy || !!invite}
        onChange={e => { edit(e.target.value); say('') }} />
    </label>
    {!invite ? <button type="button" className={action} disabled={busy || !text.trim() || text.length > 500}
      onClick={() => update(false)}>Create one-time link</button> : <>
      <label className="block space-y-1">Private response link
        <input className={field} readOnly value={url} onFocus={e => e.target.select()} />
      </label>
      <p className="text-xs">Expires {new Date(invite.expires_at).toLocaleString()}. Keep this link private.</p>
      <div className="flex flex-wrap gap-2">
        <button type="button" className={action} onClick={async () => {
          try { await navigator.clipboard.writeText(url); say('Link copied.') }
          catch { say('Select and copy the response link above.') }
        }}>Copy link</button>
        <button type="button" className={action} disabled={busy} onClick={() => update(true)}>Close link</button>
        <button type="button" className={action} disabled={busy} onClick={() => {
          show(null); say('The previous link stays active until used or expired.')
        }}>Ask another peer</button>
      </div>
    </>}
    {message && <p role="status">{message}</p>}
    <button type="button" className="block font-medium text-primary underline" onClick={refresh}>Check for replies</button>
  </details>
}

function Answer({ token }) {
  const [question, setQuestion] = useState('')
  const [reply, setReply] = useState('')
  const [status, setStatus] = useState('opening')
  const sending = useRef(null)
  useEffect(() => {
    const controller = new AbortController()
    send('/api/studio/value-engine/peer-review', { token }, controller.signal).then(data => {
      if (controller.signal.aborted) return
      if (typeof data.question !== 'string' || !data.question.trim()) throw new Error()
      setQuestion(data.question)
      setStatus('ready')
    }).catch(() => { if (!controller.signal.aborted) setStatus('closed') })
    return () => { controller.abort(); sending.current?.abort() }
  }, [token])
  async function submit(event) {
    event.preventDefault()
    if (!reply.trim() || sending.current) return
    sending.current = new AbortController()
    setStatus('sending')
    try {
      const data = await send('/api/studio/value-engine/peer-reply', { token, reply: reply.trim() }, sending.current.signal)
      if (!data.success) throw new Error()
      setReply('')
      setStatus('done')
    } catch { setStatus('failed') }
    finally { sending.current = null }
  }
  if (status === 'opening') return <p role="status">Opening question…</p>
  if (status === 'closed') return <p role="alert">This link has expired, was used, or is unavailable to your account.</p>
  if (status === 'done') return <p role="status">Your response has been shared with the app owner.</p>
  return <form onSubmit={submit} className="space-y-4">
    <p className="whitespace-pre-wrap text-lg">{question}</p>
    <label className="block space-y-2">Your response
      <textarea className={field} required value={reply} disabled={status === 'sending'} rows={5} maxLength={2000}
        onChange={event => setReply(event.target.value)} />
    </label>
    <p className="text-sm text-muted-foreground">Your answer goes to the app owner and may inform AI research. Leave out personal and confidential details.</p>
    <button className={action} disabled={!reply.trim() || status === 'sending'}>Send response</button>
    {status === 'failed' && <p role="alert">Could not confirm delivery. This link accepts one reply.</p>}
  </form>
}

export default function ValuePeerReviewPage() {
  const { user } = useChatUI()
  const actor = user?.user_id || user?.id
  const token = useLocation().hash.slice(1)
  return <main className="mx-auto max-w-xl space-y-5 p-5 text-foreground [overflow-wrap:anywhere]">
    <h1 className="text-xl font-semibold">A question from an app owner</h1>
    {!actor ? <p>Sign in to respond, then reopen the private link.</p>
      : tokenPattern.test(token) ? <Answer key={JSON.stringify([actor, token])} token={token}/>
      : <p role="alert">Open the complete link from the app owner.</p>}
  </main>
}
