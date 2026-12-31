import { useId, useLayoutEffect, useRef, useState } from 'react'

// Only an explicit, unambiguous leading address can leave the advisor composer.
function matchAddress(options, value) {
  const input = value.trimStart().toLowerCase()
  const matches = options.filter(({ label }) => {
    const prefix = '@' + label.toLowerCase()
    return input.startsWith(prefix) && (!input[prefix.length] || /\s/.test(input[prefix.length]))
  })
  return matches.length === 1 ? matches[0] : null
}

export function useMentionComposer({ mentions, conversationId = null, disabled, input, value, change }) {
  const listId = useId()
  const [menu, setMenu] = useState(null)
  const [index, setIndex] = useState(0)
  const [notice, setNotice] = useState('')
  const [pending, setPending] = useState(false)
  const selected = useRef(null)
  const addressed = useRef(false)
  const refused = useRef(null)
  const sending = useRef(false)
  const revision = useRef(0)
  const scope = useRef(0)
  const enabled = Boolean(mentions)
  const available = enabled && !disabled

  function close() {
    revision.current++
    setMenu(null)
  }

  // A temporary lock cancels lookups. An accepted send still clears its own
  // draft unless the conversation changed or the composer unmounted.
  useLayoutEffect(() => {
    sending.current = false
    setPending(false)
    return () => { scope.current++ }
  }, [conversationId])

  useLayoutEffect(() => {
    setMenu(null)
    setNotice('')
    return () => { revision.current++ }
  }, [conversationId, available])

  async function open() {
    if (!available || sending.current) return
    const request = ++revision.current
    setNotice('')
    setIndex(0)
    setMenu({ loading: true })
    input.current?.focus()
    try {
      const result = await mentions.load()
      if (request === revision.current) setMenu(result)
    } catch {
      if (request !== revision.current) return
      close()
      setNotice('Couldn’t load agents. Try again.')
    }
  }

  const options = menu?.options || []
  const items = menu?.manage ? [...options, menu.manage] : options

  function pick(item) {
    if (!available || sending.current || !item) return
    close()
    if (item === menu.manage) {
      item.onSelect()
      return
    }
    input.current?.focus()
    if (item.disabled) {
      refused.current = { value, reason: item.disabledReason || 'This agent is unavailable.' }
      setNotice(refused.current.reason)
      return
    }
    const cursor = input.current?.selectionStart ?? value.length
    const before = value.slice(0, cursor).replace(/(^|\s)@\S*$/, '$1')
    const draft = (before + value.slice(cursor)).trimStart()
    const previous = matchAddress(options, draft)
    const text = previous ? draft.slice(previous.label.length + 1).trimStart() : draft
    refused.current = null
    selected.current = item
    addressed.current = true
    change('@' + item.label + ' ' + text)
  }

  function onChange(event) {
    const { value: next, selectionStart } = event.target
    change(next)
    refused.current = null
    setNotice('')
    addressed.current = (enabled || addressed.current) && next.trimStart().startsWith('@')
    if (selected.current && !matchAddress([selected.current], next)) selected.current = null
    if (!available || event.nativeEvent.isComposing) return
    const head = next.slice(0, selectionStart)
    if (/(^|\s)@$/.test(head)) open()
    else if (menu && !/(^|\s)@\S*$/.test(head)) close()
  }

  function onKeyDown(event) {
    if (!menu || event.nativeEvent.isComposing) return false
    if (!['ArrowDown', 'ArrowUp', 'Enter', 'Escape'].includes(event.key)) return false
    event.preventDefault()
    if (event.key === 'Escape') close()
    else if (event.key === 'Enter') pick(items[index])
    else if (items.length) setIndex((index + (event.key === 'ArrowDown' ? 1 : -1) + items.length) % items.length)
    return true
  }

  async function deliver(draft) {
    close()
    const request = revision.current
    const origin = scope.current
    sending.current = true
    setPending(true)
    setNotice('')
    try {
      // Pasted addresses need no prior picker interaction. Recheck an existing
      // choice as well, since setup can replace or revoke the connection.
      const result = await mentions.load()
      if (request !== revision.current) return
      const option = matchAddress(result.options, draft)
      if (!option || (selected.current && selected.current.id !== option.id)) {
        setNotice('Choose an available agent with @.')
        return
      }
      if (option.disabled) {
        setNotice(option.disabledReason || 'This agent is unavailable.')
        return
      }
      const text = draft.slice(option.label.length + 1).trim()
      if (!text) {
        setNotice('Add a message after the agent name.')
        return
      }
      selected.current = option
      await mentions.send({ option, text, conversationId })
      if (origin === scope.current) {
        selected.current = null
        addressed.current = false
        change('')
      }
    } catch (error) {
      if (request === revision.current) setNotice(error?.message || 'Couldn’t send. Try again.')
    } finally {
      if (origin === scope.current) {
        sending.current = false
        setPending(false)
      }
    }
  }

  // Consume synchronously, before the caller clears input or starts a workflow.
  function intercept() {
    if (sending.current) return true
    if (menu) {
      close()
      return true
    }
    if (refused.current?.value === value) {
      setNotice(refused.current.reason)
      return true
    }
    const draft = value.trim()
    if (!draft.startsWith('@') || (!enabled && !addressed.current)) return false
    if (available) deliver(draft)
    else setNotice('This agent is unavailable.')
    return true
  }

  const trigger = enabled && <button type="button" aria-label="Mention an agent"
    aria-haspopup="listbox" aria-expanded={Boolean(menu)} aria-controls={menu ? listId : undefined}
    className="min-h-11 min-w-11 rounded-xl border border-border text-lg font-semibold text-primary hover:bg-muted disabled:opacity-50"
    disabled={disabled || pending} onClick={() => menu ? close() : open()}>@</button>

  const panel = <>
    {menu && <div role="listbox" id={listId} aria-label="Agents you can mention"
      className="mb-2 max-h-52 overflow-y-auto rounded-xl border border-border bg-card p-1 text-sm">
      {menu.loading ? <p role="status">Loading agents…</p> : !items.length && <p>No agents available.</p>}
      {items.map((item, i) => <button type="button" role="option" id={listId + '-' + i}
        key={item.id || 'manage'} aria-disabled={Boolean(item.disabled)} aria-selected={index === i}
        className="block min-h-11 w-full break-words rounded-lg px-3 py-2 text-left hover:bg-muted aria-selected:bg-muted"
        onClick={() => pick(item)}>
        <span className="font-medium">{item.label}</span>
        <span className="block text-xs text-muted-foreground">{item.disabledReason || item.description}</span>
      </button>)}
    </div>}
    {notice && <p role="alert" className="mb-2 break-words text-sm">{notice}</p>}
  </>
  return { trigger, panel, pending, intercept, onChange, onKeyDown,
    inputProps: menu ? { 'aria-controls': listId, 'aria-activedescendant': items[index] ? listId + '-' + index : undefined } : {} }
}

// Merge only at display time. External text must never enter workflow history,
// structured output rendering, tool handling or advisor reply callbacks.
export function withMentionRows(mentions, conversationId, messages = [], rendered = []) {
  if (!mentions?.messages?.length) return rendered
  const rows = mentions.messages.filter(row => row.conversationId === conversationId)
    .sort((a, b) => Date.parse(a.timestamp) - Date.parse(b.timestamp))
  const result = []
  let next = 0
  function append(row) {
    const sender = row.role === 'user' ? 'user' : 'agent'
    result.push(<div key={'mention-' + row.id} data-mention-role={sender} className="message-container flex min-w-0 justify-start px-0">
      <div className={sender + '-message message min-w-0'}>
        <div className="flex min-w-0 flex-col">
          <div className={'message-header ' + (sender === 'user' ? 'justify-end' : 'justify-start')}>
            <span className={'msg-sender-chip ' + sender}>{sender === 'user' ? 'You → ' : ''}{row.agentName}</span>
          </div>
          <div className="message-body w-full whitespace-pre-wrap [overflow-wrap:anywhere]">{row.content}</div>
          {row.pending && <p role="status" className="text-sm text-muted-foreground">Waiting for a reply…</p>}
        </div>
      </div>
    </div>)
  }
  rendered.forEach((element, i) => {
    const timestamp = Date.parse(messages[i]?.timestamp)
    while (next < rows.length && Date.parse(rows[next].timestamp) < timestamp) append(rows[next++])
    result.push(element)
  })
  while (next < rows.length) append(rows[next++])
  return result
}
