import { useEffect, useRef, useState } from 'react'
import { useWorkflowStart } from '@mozaiks/chat-ui/hooks/useWorkflowStart.js'

export function useStudioWorkflowStart(scope) {
  const workflow = useWorkflowStart()
  const [offer, setOffer] = useState(null)
  const activeScope = useRef(scope)
  activeScope.current = scope
  useEffect(() => { setOffer(null) }, [scope])
  const current = scope && offer?.scope === scope ? offer : null

  async function startWorkflow(workflowId, context, options) {
    const payload = options.trigger_payload
    const revision = options.trigger_source === 'refinement' && payload?.refinement_request && !payload.harness_action
    const newBuild = options.trigger_source === 'manual' && !options.source_chat_id && !options.retry_failed
      && ['ValueEngine', 'ExistingAppDiscovery'].includes(workflowId)
    if (!scope || (!revision && !newBuild)) return workflow.startWorkflow(workflowId, context, options)
    if (current && !current.model) return null

    let request = options
    if (current?.model) {
      request = revision ? {
        ...options,
        trigger_payload: {...payload, refinement_request: {...payload.refinement_request, refinement_model: current.model}},
      } : {...options, refinement_model: current.model}
    }

    const result = await workflow.startWorkflow(workflowId, context, {
      ...request,
      onRejected(status, detail) {
        if (activeScope.current !== scope || status !== 422 || detail?.code !== 'studio_model_choice_required') return
        if (Array.isArray(detail.models) && detail.models.length) {
          setOffer({scope, models: detail.models, model: ''})
        }
      },
    })
    if (result && activeScope.current === scope) setOffer(null)
    return result
  }

  const modelPicker = current && (
    <label className="flex items-center gap-2 text-sm">
      AI model
      <select value={current.model} onChange={event => setOffer({...current, model: event.target.value})}>
        <option value="" disabled>Choose a model</option>
        {current.models.map(model => <option key={model.id} value={model.id}>{model.label}</option>)}
      </select>
    </label>
  )
  return {startWorkflow, starting: workflow.starting, error: workflow.error, modelPicker, needsModel: Boolean(current && !current.model)}
}
