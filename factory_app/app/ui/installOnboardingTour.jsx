import { useEffect, useMemo, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import onboardingConfigSource from '../config/onboarding.yaml?raw'
import { studioModuleAction } from '../admin/pages/studioApi.js'
import { OnboardingTour, parseOnboardingConfigSource } from '@mozaiks/chat-ui/ui'

let root = null
let onboardingConfig = null

async function moduleAction(moduleName, actionName, input = {}) {
  return studioModuleAction(moduleName, actionName, input)
}

function actorId(user) {
  const value = user?.id ?? user?.user_id ?? user?.sub
  return typeof value === 'string' && value.trim() ? value : null
}

function FactoryOnboardingTour({ authAdapter, config }) {
  const [snapshot, setSnapshot] = useState(null)
  const currentBinding = useRef(null)

  useEffect(() => {
    let disposed = false
    let revision = 0
    const apply = (user) => {
      if (disposed) return
      const actor = actorId(user)
      const token = authAdapter?.getAccessToken?.()
      const previous = currentBinding.current
      if (previous?.adapter === authAdapter && previous.actor === actor && previous.token === token) return
      if (previous) previous.active = false
      const binding = actor ? { adapter: authAdapter, actor, token, active: true } : null
      currentBinding.current = binding
      setSnapshot({ adapter: authAdapter, binding })
    }
    const unsubscribe = authAdapter?.onAuthStateChange?.((user) => {
      revision += 1
      apply(user)
    })
    const initialRevision = revision
    Promise.resolve().then(() => authAdapter?.getCurrentUser?.()).then((user) => {
      if (revision === initialRevision) apply(user)
    }).catch(() => {
      if (revision === initialRevision) apply(null)
    })
    return () => {
      disposed = true
      revision += 1
      if (currentBinding.current?.adapter === authAdapter) {
        currentBinding.current.active = false
        currentBinding.current = null
      }
      if (typeof unsubscribe === 'function') unsubscribe()
    }
  }, [authAdapter])

  const binding = snapshot?.adapter === authAdapter ? snapshot.binding : null
  const actions = useMemo(() => {
    if (!binding) return null
    const requireBinding = () => {
      if (!binding.active || window.mozaiksAuth !== binding.adapter) {
        throw new Error('Onboarding actor changed')
      }
    }
    const requireActor = async () => {
      requireBinding()
      const token = binding.adapter.getAccessToken?.()
      const user = await binding.adapter.getCurrentUser()
      requireBinding()
      if (actorId(user) !== binding.actor || binding.adapter.getAccessToken?.() !== token) {
        throw new Error('Onboarding actor changed')
      }
      return token
    }
    const invoke = async (actionName, input = {}) => {
      const token = await requireActor()
      requireBinding()
      // The existing action helper reads the adapter token synchronously.
      if (binding.adapter.getAccessToken?.() !== token) throw new Error('Onboarding actor changed')
      const result = await moduleAction('user_onboarding', actionName, input)
      // A final-step completion may continue into dismissal after it resolves.
      // Reject an obsolete continuation before it can use another actor's token.
      await requireActor()
      return result
    }
    return {
      loadStatus: () => invoke('get_onboarding_status'),
      completeStep: (stepId) => invoke('complete_step', { step_id: stepId }),
      dismissTour: () => invoke('dismiss_onboarding'),
    }
  }, [binding])

  if (!binding) return null
  return <OnboardingTour key={binding.actor} config={config} {...actions} />
}

export function installOnboardingTour() {
  if (typeof window === 'undefined' || typeof document === 'undefined') return
  if (!root) {
    try {
      onboardingConfig = parseOnboardingConfigSource(onboardingConfigSource) || null
    } catch (error) {
      console.warn('[factory_app/ui] Failed to parse onboarding.yaml', error)
      onboardingConfig = null
    }
    const steps = Array.isArray(onboardingConfig?.steps) ? onboardingConfig.steps : []
    if (steps.length === 0) return
    const container = document.createElement('div')
    container.setAttribute('data-mozaiks-overlay', 'onboarding-tour')
    document.body.appendChild(container)
    root = createRoot(container)
  }
  // Register does not wait for sign-in: the callback route must mount to finish it.
  // Bootstrap retry can replace the adapter while retaining this overlay root.
  root.render(<FactoryOnboardingTour authAdapter={window.mozaiksAuth} config={onboardingConfig} />)
}
