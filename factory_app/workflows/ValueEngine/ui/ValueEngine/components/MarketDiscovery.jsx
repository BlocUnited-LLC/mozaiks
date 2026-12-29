import { Component, Suspense, useRef, useState } from 'react'
import { getComponent } from '@mozaiks/chat-ui/registry/componentRegistry.js'
import { Button } from '@mozaiks/chat-ui/ui'
import ValueRecommendation from './ValueRecommendation.jsx'

const questions = {
  new_app: 'Why would someone switch to your new app?',
  existing_app: 'What could work better in your existing app?',
  feature: 'Is this feature worth adding?',
}

class EvidenceBoundary extends Component {
  state = { failed: false }
  static getDerivedStateFromError() { return { failed: true } }
  render() {
    return this.state.failed
      ? <p role="alert">Research is unavailable. You can still draft the idea.</p>
      : this.props.children
  }
}

export default function MarketDiscovery({ payload = {}, onResponse }) {
  return <Interview key={payload.review_id} scope={payload} onResponse={onResponse}/>
}

function Interview({ scope, onResponse }) {
  const review = scope.opportunity_review
  const Extension = getComponent('ValueEngineExtension')
  const pending = useRef(false)
  const [choice, choose] = useState('')
  const [showingReport, setShowingReport] = useState(false)
  const [error, fail] = useState(false)
  if (!review || !scope.review_id) return null

  async function decide(reportId) {
    if (pending.current || !onResponse) return
    pending.current = true
    choose('saving')
    fail(false)
    try {
      const action = reportId ? 'use_evidence' : 'continue'
      await onResponse({ action, review_id: scope.review_id, ...(reportId ? { report_id: reportId } : {}) })
      choose(action)
    } catch {
      pending.current = false
      choose('')
      fail(true)
    }
  }

  return <section aria-label="Compare the market" className="min-w-0 space-y-3 rounded-xl border border-border bg-card p-4 text-sm text-foreground [overflow-wrap:anywhere]">
    <p className="text-xs font-medium text-muted-foreground">{review.industry} · Before the first draft</p>
    <h3 className="text-lg font-semibold">{questions[review.decision_focus]}</h3>
    <p>{review.task}</p>
    {scope.unverified_app_context && <p className="text-muted-foreground">
      No saved app details were available. Treat assumptions about what the app does today as hypotheses to check.
    </p>}
    {!showingReport && choice !== 'use_evidence' && <ValueRecommendation concept={{ opportunity_review: review }}/>}
    <details className="space-y-2">
      <summary className="cursor-pointer font-medium">What people might use today</summary>
      {review.alternatives?.map((item, i) => <div key={i} className="border-l-2 border-border pl-3">
        <p><strong>{item.name}</strong> · {item.feature}</p>
        <p>{item.problem_served}</p>
        <p className="text-muted-foreground">Check this limit · {item.limitation}</p>
        <p className="text-xs">{({ owner_report: 'Your description', app_context: 'Saved app context' })[item.basis] || 'Unverified hypothesis'}</p>
      </div>)}
    </details>
    <details className="space-y-2">
      <summary className="cursor-pointer font-medium">Simulated peer perspectives</summary>
      {review.peer_hypotheses?.map((text, i) => <p key={i}>{text}</p>)}
      <p><strong>Ask a real user</strong> · {review.peer_question}</p>
    </details>
    {choice || !onResponse ? <p role="status">{choice === 'saving' ? 'Sending your choice…'
      : choice === 'use_evidence' ? 'Research selected for the draft.' : 'Comparison recorded.'}</p> : <>
      {Extension && <EvidenceBoundary>
        <Suspense fallback={<p role="status">Loading research options…</p>}>
          <Extension surface="discovery" scope={scope} onSelectReport={decide} onReportVisible={setShowingReport}/>
        </Suspense>
      </EvidenceBoundary>}
      <Button type="button" size="sm" variant="outline" onClick={() => decide()}>
        {Extension ? 'Continue without Boost' : 'Continue to draft'}
      </Button>
      <p className="text-xs text-muted-foreground">You’ll review the draft before anything is built.</p>
    </>}
    {error && <p role="alert">Could not send your choice. Try again.</p>}
  </section>
}
