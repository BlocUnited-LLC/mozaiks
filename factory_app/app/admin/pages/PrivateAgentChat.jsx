import { useEffect, useRef, useState } from 'react'
import { History, LockKeyhole, Plus, Send } from 'lucide-react'
import { WorkflowChat } from '@mozaiks/chat-ui'
import { Button, Modal, useMentionComposer, withMentionRows } from '@mozaiks/chat-ui/ui'
import { useOverviewReview } from './OverviewReview.jsx'
import { studioFetch } from './studioApi.js'

// A private advisor is text-only. It has no artifact canvas.
function textOnly() {}

export function advisorReady(advisor) {
  return Boolean(advisor?.workflow && advisor.appId && advisor.projectRegistryId)
}

async function readSessions(dashboardAppId, signal) {
  const response = await studioFetch('/api/studio/apps/' + encodeURIComponent(dashboardAppId) + '/advisor/sessions',
    { signal, cache: 'no-store' })
  if (!response.ok) throw new Error()
  const { sessions } = await response.json()
  if (!Array.isArray(sessions) || sessions.some(row => !row?.chat_id || typeof row.chat_id !== 'string'
    || typeof row.label !== 'string')) throw new Error()
  return sessions
}

function ChatHistory({ dashboardAppId, name, select, close }) {
  const [result, setResult] = useState(null)
  const [attempt, setAttempt] = useState(0)
  const pending = useRef(null)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    readSessions(dashboardAppId, signal)
      .then(sessions => { if (!signal.aborted) setResult({ sessions }) })
      .catch(() => { if (!signal.aborted) setResult({ error: true }) })
    return () => {
      controller.abort()
      pending.current?.abort()
    }
  }, [dashboardAppId, attempt])
  async function openSession(id) {
    if (pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setResult({ checking: true })
    try {
      // The list can stay open across a project transfer. Never start replay from a stale list.
      const sessions = await readSessions(dashboardAppId, controller.signal)
      if (!sessions.some(row => row.chat_id === id)) throw new Error()
      if (!controller.signal.aborted) select(id)
    } catch {
      if (!controller.signal.aborted) setResult({ error: true })
    } finally {
      pending.current = null
    }
  }
  return <Modal open title="Chat history" onClose={() => {
    pending.current?.abort()
    close()
  }}>
    <p className="mb-3 break-words text-sm text-muted-foreground">{name}</p>
    {!result || result.checking ? <p role="status">{result ? 'Checking access…' : 'Loading chats…'}</p>
      : result.error ? <p role="alert">Couldn’t load previous chats.{' '}
        <button type="button" className="min-h-11 text-primary underline" onClick={() => {
          setResult(null)
          setAttempt(value => value + 1)
        }}>Try again</button>
      </p>
        : !result.sessions.length ? <p>Your first message will start a saved chat.</p>
          : result.sessions.map(row => <button type="button" key={row.chat_id}
            onClick={() => openSession(row.chat_id)}
            className="block min-h-12 w-full rounded-lg px-3 py-2 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-primary">
            <span className="block truncate font-medium">{row.label}</span>
            <span className="text-xs text-muted-foreground">{new Date(row.updated_at).toLocaleDateString()}</span>
          </button>)}
  </Modal>
}

// Prompts request guidance both advisors can give using the verified project summary.
const suggestions = new Map([
  ['draft', ['Who is this for?', 'What should I build first?']],
  ['building', ['What can I simplify?', 'What should I test first?']],
  ['configuring', ['What needs setup?', 'What should I test?']],
  ['review', ['What should I review?', 'How can I test it?']],
  ['needs_revision', ['Where should I start?', 'What details would help?']],
  ['deploying', ['What should I check at launch?', 'How do I introduce it?']],
  ['active', ['How do I welcome users?', 'What could bring them back?']],
  ['archived', ['What can I reuse?', 'Is it worth restarting?']],
])

function FirstQuestion({ name, lifecycle, onSend, disabled, mentions }) {
  const [draft, setDraft] = useState('')
  const composer = useRef(null)
  const picker = useMentionComposer({ mentions, disabled, input: composer, value: draft, change: setDraft })
  function submit(event) {
    event.preventDefault()
    if (!disabled && draft.trim() && !picker.intercept()) onSend(draft.trim())
  }
  return <form onSubmit={submit} className="min-w-0 space-y-3 p-3 sm:p-5">
    <div className="space-y-1">
      <p className="hidden font-semibold text-primary sm:block">Mozaiks</p>
      <p className="text-base leading-relaxed">How can I help with {name || 'this app'}?</p>
    </div>
    {mentions && <div role="log" aria-label="Agent messages" aria-relevant="additions">
      {withMentionRows(mentions, null)}
    </div>}
    {picker.panel}
    <div className="flex items-end gap-2">
      {picker.trigger}
      <textarea ref={composer} aria-label="Ask about this app" placeholder="Ask about this app…" rows={1}
        className="max-h-28 min-h-12 min-w-0 flex-1 resize-none rounded-xl border border-border bg-muted/40 px-3 py-3 text-base placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-primary [field-sizing:content]"
        {...picker.inputProps} value={draft} disabled={disabled || picker.pending} onChange={picker.onChange}
        onKeyDown={event => {
          if (picker.onKeyDown(event)) return
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) submit(event)
        }} />
      <Button type="submit" aria-label="Send message" disabled={disabled || picker.pending || !draft.trim()} className="h-12 min-w-12 gap-2 rounded-xl">
        <Send size={18} aria-hidden /><span className="hidden sm:inline">Send</span>
      </Button>
    </div>
    {!draft && <div className="flex flex-wrap gap-2">
      {(suggestions.get(lifecycle) || ['What’s next?', 'What could I improve?']).map(question => <button key={question}
        type="button" disabled={disabled} onClick={() => { setDraft(question); composer.current.focus() }}
        className="min-h-11 rounded-full border border-primary/30 bg-primary/5 px-3 text-sm font-medium hover:bg-primary/10 focus-visible:ring-2 focus-visible:ring-primary">
        {question}
      </button>)}
    </div>}
  </form>
}

export default function PrivateAgentChat({ advisor, actorId, dashboardAppId, name, lifecycle, checking, historyEnabled,
  chatAction, chatNotice, replyActions, mentions }) {
  // An explicit host selection (including a new draft) takes precedence over a tab's saved review.
  const review = useOverviewReview({ advisor, dashboardAppId, actorId,
    restoreOrigin: mentions?.initialConversationId === undefined })
  const [thread, setThread] = useState(() => review.origin ? { id: review.origin } : null)
  const [restoreId, setRestoreId] = useState(() => mentions?.initialConversationId ?? null)
  const [restoreFailed, setRestoreFailed] = useState(false)
  const [history, showHistory] = useState(false)
  const [answer, setAnswer] = useState('')
  const activeSession = useRef(null)
  const assigned = useRef(null)
  const [draftKey, setDraftKey] = useState(0)
  const historyButton = useRef(null)
  const conversation = useRef(null)
  const ready = advisorReady(advisor)
  const pendingFocus = useRef(null)

  // A host may remember a selection, but only the authenticated session
  // list can authorize replay. Never reinterpret an inaccessible ID as a draft.
  useEffect(() => {
    if (restoreId === null || restoreFailed || checking || !ready) return
    const controller = new AbortController()
    const { signal } = controller
    readSessions(dashboardAppId, signal).then(sessions => {
      if (signal.aborted) return
      if (!sessions.some(row => row.chat_id === restoreId)) {
        setRestoreFailed(true)
        return
      }
      review.select(restoreId)
      setThread({ id: restoreId })
      setRestoreId(null)
    }).catch(() => { if (!signal.aborted) setRestoreFailed(true) })
    return () => controller.abort()
  }, [dashboardAppId, restoreId, restoreFailed, ready, checking])

  // A history read can finish just before paint. Wait for React to remove the
  // dialog's focus trap and mount the selected thread before moving focus.
  useEffect(() => {
    if (history) return
    const target = pendingFocus.current === conversation ? conversation.current : pendingFocus.current
    pendingFocus.current = null
    if (target?.isConnected) (target.querySelector('textarea:enabled') || target).focus()
  }, [history, thread])

  function closeHistory() {
    pendingFocus.current = historyButton.current
    showHistory(false)
  }
  function choose(id) {
    if (id && (id === activeSession.current || id === thread?.id)) {
      closeHistory()
      return
    }
    activeSession.current = null
    assigned.current = id
    if (!id) setDraftKey(key => key + 1)
    mentions?.onConversationChange?.({ conversationId: id, adoptDraft: false })
    pendingFocus.current = conversation.current
    showHistory(false)
    setAnswer('')
    review.select(id)
    setThread(id ? { id } : null)
  }
  if (review.target) return <div className="flex min-h-[24rem] min-w-0 flex-col">
    <button type="button" className="min-h-11 self-start px-3 underline" onClick={() => {
      pendingFocus.current = conversation
      setThread({ id: review.returnToAdvisor() })
    }}>Return to Overview</button>
    <WorkflowChat key={review.target.chat_id} existingChatId={review.target.chat_id}
      workflow={review.target.workflow_id} appId={advisor.appId} userId={actorId} inputBlocked={checking}
      getAccessToken={advisor.getAccessToken} presentation="studio" />
  </div>
  if (ready && restoreId !== null) {
    if (!restoreFailed) return <p role="status" className="p-5">Checking previous chat…</p>
    return <div className="p-5">
      <p role="alert">Couldn’t reopen the previous chat.</p>
      <button type="button" className="min-h-11 text-primary underline" disabled={checking}
        onClick={() => setRestoreFailed(false)}>Try again</button>
      <button type="button" className="ml-4 min-h-11 text-primary underline" disabled={checking}
        onClick={() => { setRestoreId(null); choose(null) }}>New chat</button>
    </div>
  }
  return <>
    <div className="flex min-h-11 flex-wrap items-center justify-between gap-x-1 border-b border-border px-3 sm:min-h-14 sm:px-5">
      <span className="inline-flex items-center gap-1.5 text-sm text-muted-foreground">
        <LockKeyhole size={15} aria-hidden />Only you
      </span>
      <div className="flex flex-wrap items-center gap-1 text-sm">
        {chatAction?.(answer)}
        {ready && historyEnabled && <button ref={historyButton} type="button" aria-haspopup="dialog" aria-label="Chat history" title="Chat history"
          onClick={() => showHistory(true)} className="inline-flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg hover:bg-muted sm:px-2">
          <History size={18} aria-hidden /><span className="hidden sm:inline">History</span>
        </button>}
        {(thread || mentions?.messages?.some(row => row.conversationId === null)) &&
          <button type="button" disabled={review.awaiting} aria-label="New chat" title="New chat" onClick={() => choose(null)}
          className="inline-flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg hover:bg-muted sm:px-2">
          <Plus size={18} aria-hidden /><span className="hidden sm:inline">New chat</span>
        </button>}
      </div>
    </div>
    {chatNotice}
    {!ready ? <p role="status" className="p-5 text-muted-foreground">Chat will be available when this app is linked to a project.</p>
      : <div className={thread ? 'flex min-h-[clamp(21rem,calc(100dvh-32rem),40rem)] min-w-0 flex-col sm:min-h-[clamp(15rem,calc(100dvh-31rem),44rem)]' : undefined}>
        <div ref={conversation} tabIndex={-1} role="group" aria-label="Private chat"
          className="min-h-0 flex-[1_0_16.5rem] sm:basis-60">
          {thread ? review.canMount(thread.id) && <WorkflowChat inputBlocked={checking || review.blocked} key={thread.id || 'new'} workflow={advisor.workflow} appId={advisor.appId}
            userId={actorId} existingChatId={thread.id} freshSession={!thread.id} initialMessage={thread.message}
            initialContext={{ project_registry_id: advisor.projectRegistryId }} getAccessToken={advisor.getAccessToken}
            className="[&_.chat-feed-shell]:[--chat-feed-padding-bottom-base:0.5rem] [&_.chat-feed-shell]:[--chat-feed-padding-top-base:0.5rem] [&_.chat-feed-shell]:[--chat-bubble-stack-gap:0.5rem]"
            presentation="studio" showHeader={false} backgroundImage={null} onArtifact={textOnly}
            brandName="Mozaiks" assistantLabel="Mozaiks" composerLabel="Ask about this app"
            transcriptLabel="Private app conversation"
            mentions={mentions} onTurnSettled={review.onTurnSettled}
            onSessionChange={id => {
              activeSession.current = id
              review.onSession(id)
              if (id && assigned.current !== id) {
                const adoptDraft = !thread.id && !assigned.current
                assigned.current = id
                mentions?.onConversationChange?.({ conversationId: id, adoptDraft })
              }
            }}
            onLatestMessage={message => {
              const reply = message?.sender === 'assistant' && !message.isStreaming
                && message.agentName === (advisor.replyAgent || advisor.workflow)
                && typeof message.content === 'string' && message.content.trim()
              if (chatAction || replyActions) setAnswer(reply ? message.content : '')
            }} />
            : <FirstQuestion key={draftKey} mentions={mentions} name={name} lifecycle={lifecycle} disabled={checking} onSend={message => setThread({ message })} />}
        </div>
        {review.controls}
        {answer && replyActions?.(answer)}
      </div>}
    {history && ready && historyEnabled && !checking &&
      <ChatHistory {...{ dashboardAppId, name }} select={choose} close={closeHistory} />}
  </>
}
