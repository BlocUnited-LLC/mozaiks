import { useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { ActionButton, LinkButton } from '../../ui/components/StudioShared.jsx'
import { studioFetch } from './studioApi.js'

export default function SavedBuildRecovery({ app, run, children }) {
  const navigate = useNavigate()
  const lifetime = useRef(null)
  const submitting = useRef(false)
  const [available, setAvailable] = useState(false)
  const [busy, setBusy] = useState(false)
  const [reviewUrl, setReviewUrl] = useState(null)
  const [error, setError] = useState(null)
  const published = Boolean(run.artifact_version_id)
  const path = `/api/apps/${encodeURIComponent(app.chat_app_id)}/chats/${encodeURIComponent(run.active_chat_id)}/recover-saved-app`

  useEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    async function checkAvailability() {
      try {
        const response = await studioFetch(path, { signal: controller.signal, cache: 'no-store' })
        const result = response.ok ? await response.json() : null
        if (!controller.signal.aborted) setAvailable(result?.available === true && (!published || result.published === true))
      } catch {
        if (!controller.signal.aborted) setAvailable(false)
      }
    }
    checkAvailability()
    return () => controller.abort()
  }, [path, published])

  async function validateSavedBuild() {
    const signal = lifetime.current?.signal
    if (!available || !signal || signal.aborted || submitting.current) return
    submitting.current = true
    setBusy(true)
    setError(null)
    try {
      const response = await studioFetch(path, { method: 'POST', signal })
      const result = await response.json().catch(() => null)
      if (signal.aborted) return
      if (!response.ok) throw new Error(typeof result?.detail === 'string' ? result.detail : 'The saved build is unavailable.')
      const matchesSelection = published
        ? result?.source_chat_id === run.active_chat_id && result?.artifact_version_id === run.artifact_version_id
        : result?.source_chat_id !== run.active_chat_id
      if (result?.target_app_id !== app.app_id || result?.build_registry_id !== app.build_registry_id
        || result?.build_id !== run.build_id || typeof result?.artifact_version_id !== 'string' || !result.artifact_version_id.trim()
        || typeof result?.source_chat_id !== 'string' || !result.source_chat_id.trim() || !matchesSelection) {
        throw new Error('Studio could not confirm a validated version for this build.')
      }
      const query = new URLSearchParams({ mode: 'workflow', workflow: 'AppGenerator', chat_id: result.source_chat_id, app_id: app.chat_app_id })
      if (published) navigate(`/chat?${query}`)
      else setReviewUrl(`/chat?${query}`)
    } catch (reason) {
      if (!signal.aborted) setError(reason.message || 'The saved build could not be validated.')
    } finally {
      submitting.current = false
      if (!signal.aborted) setBusy(false)
    }
  }

  if (!available) return children || null
  if (reviewUrl) return (
    <div className="space-y-2">
      <p role="status" className="text-sm text-foreground">The saved build passed validation.</p>
      <LinkButton to={reviewUrl}>Open saved app in chat</LinkButton>
    </div>
  )
  const actionLabel = published ? 'Open saved app in chat' : 'Validate saved build'
  const busyLabel = published ? 'Opening saved app…' : 'Validating saved files…'
  return (
    <div className="max-w-sm space-y-2">
      {!published && <p className="text-sm text-muted-foreground">Validate the files from your approved design. When they pass, Studio closes the open design step and saves the app for review.</p>}
      <ActionButton disabled={busy} onClick={validateSavedBuild}>
        {busy ? busyLabel : actionLabel}
      </ActionButton>
      {error && <p role="alert" className="mt-2 text-sm text-destructive">{error}</p>}
    </div>
  )
}
