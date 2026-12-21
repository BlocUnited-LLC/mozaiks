import { useEffect, useRef, useState } from 'react'
import { History, LockKeyhole, Plus, Send } from 'lucide-react'
import { WorkflowChat } from '@mozaiks/chat-ui'
import { Button, Modal } from '@mozaiks/chat-ui/ui'
import { studioFetch } from './studioApi.js'

// A private advisor is text-only. It has no artifact canvas.
function textOnly() {}

function ChatHistory({ dashboardAppId, name, select, close }) {
  const [result, setResult] = useState(null)
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    studioFetch('/api/studio/apps/' + encodeURIComponent(dashboardAppId) + '/advisor/sessions', { signal, cache: 'no-store' })
      .then(async response => {
        if (!response.ok) throw new Error()
        const { sessions } = await response.json()
        if (!Array.isArray(sessions) || sessions.some(row => !row?.chat_id || typeof row.chat_id !== 'string'
          || typeof row.label !== 'string')) throw new Error()
        if (!signal.aborted) setResult({ sessions })
      })
      .catch(() => { if (!signal.aborted) setResult({ error: true }) })
    return () => controller.abort()
  }, [dashboardAppId, attempt])
  return <Modal open title="Chat history" onClose={close}>
    <p className="mb-3 break-words text-sm text-muted-foreground">{name}</p>
    {!result ? <p role="status">Loading chats…</p>
      : result.error ? <p role="alert">Couldn’t load previous chats.{' '}
        <button type="button" className="min-h-11 text-primary underline" onClick={() => {
          setResult(null)
          setAttempt(value => value + 1)
        }}>Try again</button>
      </p>
        : !result.sessions.length ? <p>Your first message will start a saved chat.</p>
          : result.sessions.map(row => <button type="button" key={row.chat_id}
            onClick={() => select(row.chat_id)}
            className="block min-h-12 w-full rounded-lg px-3 py-2 text-left hover:bg-muted focus-visible:ring-2 focus-visible:ring-primary">
            <span className="block truncate font-medium">{row.label}</span>
            <span className="text-xs text-muted-foreground">{new Date(row.updated_at).toLocaleDateString()}</span>
          </button>)}
  </Modal>
}

function FirstQuestion({ name, onSend, disabled }) {
  const [draft, setDraft] = useState('')
  const composer = useRef(null)
  function submit(event) {
    event.preventDefault()
    if (!disabled && draft.trim()) onSend(draft.trim())
  }
  return <form onSubmit={submit} className="flex h-full min-w-0 flex-col justify-between">
    <div className="flex min-h-0 flex-1 overflow-y-auto px-3 py-3 sm:px-6">
      <div className="my-auto max-w-xl space-y-3">
        <p className="font-semibold text-primary">Mozaiks</p>
        <p className="text-base leading-relaxed">What would you like to know about {name || 'this app'}?</p>
        {!draft && <div className="flex flex-wrap gap-2">
          {['What’s next?', 'What could I improve?'].map(question => <button key={question}
            type="button" disabled={disabled} onClick={() => { setDraft(question); composer.current.focus() }}
            className="min-h-11 rounded-full border border-primary/30 bg-primary/5 px-3 text-sm font-medium hover:bg-primary/10 focus-visible:ring-2 focus-visible:ring-primary">
            {question}
          </button>)}
        </div>}
      </div>
    </div>
    <div className="flex items-end gap-2 border-t border-border p-2 sm:p-4">
      <textarea ref={composer} aria-label="Ask about this app" placeholder="Ask about this app…" rows={1}
        className="max-h-28 min-h-12 min-w-0 flex-1 resize-none rounded-xl border border-border bg-muted/40 px-3 py-3 text-base placeholder:text-muted-foreground focus-visible:ring-2 focus-visible:ring-primary [field-sizing:content]"
        value={draft} disabled={disabled} onChange={event => setDraft(event.target.value)}
        onKeyDown={event => {
          if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) submit(event)
        }} />
      <Button type="submit" aria-label="Send message" disabled={disabled || !draft.trim()} className="h-12 min-w-12 gap-2 rounded-xl">
        <Send size={18} aria-hidden /><span className="hidden sm:inline">Send</span>
      </Button>
    </div>
  </form>
}

export default function PrivateAgentChat({ advisor, actorId, dashboardAppId, name, checking, historyEnabled,
  chatAction, chatNotice, replyActions }) {
  const [thread, setThread] = useState(null)
  const [history, showHistory] = useState(false)
  const [answer, setAnswer] = useState('')
  const ready = Boolean(advisor?.workflow && advisor.appId && advisor.projectRegistryId)
  function choose(id) {
    showHistory(false)
    if (id && id === thread?.id) return
    setAnswer('')
    setThread(id ? { id } : null)
  }
  return <>
    <div className="flex min-h-14 flex-wrap items-center justify-between gap-x-1 border-b border-border px-3 sm:px-5">
      <span className="inline-flex items-center gap-1.5 text-sm text-muted-foreground">
        <LockKeyhole size={15} aria-hidden />Only you
      </span>
      <div className="flex flex-wrap items-center gap-1 text-sm">
        {chatAction?.(answer)}
        {ready && historyEnabled && <button type="button" aria-haspopup="dialog" aria-label="Chat history" title="Chat history"
          onClick={() => showHistory(true)} className="inline-flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg hover:bg-muted sm:px-2">
          <History size={18} aria-hidden /><span className="hidden sm:inline">History</span>
        </button>}
        {thread && <button type="button" aria-label="New chat" title="New chat" onClick={() => choose(null)}
          className="inline-flex min-h-11 min-w-11 items-center justify-center gap-2 rounded-lg hover:bg-muted sm:px-2">
          <Plus size={18} aria-hidden /><span className="hidden sm:inline">New chat</span>
        </button>}
      </div>
    </div>
    {chatNotice}
    {!ready ? <p role="status" className="p-5 text-muted-foreground">Chat will be available when this app is linked to a project.</p>
      : <div className="h-[clamp(15rem,calc(100dvh-33rem),40rem)] min-w-0 sm:h-[clamp(20rem,calc(100dvh-30rem),44rem)]">
        {thread ? <WorkflowChat key={thread.id || 'new'} workflow={advisor.workflow} appId={advisor.appId}
          userId={actorId} existingChatId={thread.id} freshSession={!thread.id} initialMessage={thread.message}
          initialContext={{ project_registry_id: advisor.projectRegistryId }} getAccessToken={advisor.getAccessToken}
          presentation="studio" showHeader={false} backgroundImage={null} onArtifact={textOnly}
          brandName="Mozaiks" assistantLabel="Mozaiks" composerLabel="Ask about this app"
          transcriptLabel="Private app conversation"
          onLatestMessage={message => {
            if (!chatAction && !replyActions) return
            const reply = message?.sender === 'assistant' && !message.isStreaming
              && message.agentName === (advisor.replyAgent || advisor.workflow)
              && typeof message.content === 'string' && message.content.trim()
            setAnswer(reply ? message.content : '')
          }} />
          : <FirstQuestion name={name} disabled={checking} onSend={message => setThread({ message })} />}
      </div>}
    {answer && replyActions?.(answer)}
    {history && !checking && <ChatHistory {...{ dashboardAppId, name }} select={choose} close={() => showHistory(false)} />}
  </>
}
