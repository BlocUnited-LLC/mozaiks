// Display advice for the current decision. The owner still controls approval.
const directions = {
  new_app: ['Test the reason to switch', 'A new app needs a benefit worth switching for.'],
  existing_app: ['Improve one part of the current app', 'Check whether the existing workflow can already handle the task.'],
  feature: ['Test the feature before adding it', 'The benefit needs to justify the extra steps.'],
}

// Check one arithmetic counterexample, never infer an assessment from prose.
// Both approaches can meet the same minimum even with the stated number of misses.
function possibleCountTie(plan) {
  const words = ['zero', 'one', 'two', 'three', 'four', 'five', 'six', 'seven', 'eight', 'nine', 'ten']
  const count = value => /^\d+$/.test(value) ? Number(value) : words.indexOf(value)
  const minima = text => {
    if (typeof text !== 'string' || text.length > 1000) return []
    const bounds = /(?:\bat least |>= ?|≥ ?)(\d{1,4}|[a-z]{1,5})\b(?:(?: (?:out )?of | ?\/ ?)(\d{1,4}|[a-z]{1,5})\b)?/g
    return [...text.toLowerCase().replace(/\s+/g, ' ').matchAll(bounds)]
  }
  const support = minima(plan?.success_criteria)
  const reconsider = minima(plan?.reconsideration_criteria)
  if (support.length !== 2 || reconsider.length !== 1) return null
  const [target, misses] = support
  const [baseline] = reconsider
  const goal = count(target[1])
  const total = count(target[2])
  const errors = count(misses[1])
  if (goal < 1 || errors < 1 || goal + errors > total || count(baseline[1]) !== goal ||
    count(baseline[2]) !== total || (misses[2] && count(misses[2]) !== total)) return null

  const after = match => match.input.slice(match.index + match[0].length).trim()
  const clauses = target.input.slice(target.index + target[0].length, misses.index).trim().split(/,? and /)
  const loss = after(misses)
  // Relative counts and per-person rates do not describe misses out of this total.
  const absoluteLoss = /^(?:errors?|failures?|miss(?:es)?|(?:incorrect|wrong|missing|missed) (?:results?|answers?|items?|cases?|choices?|entries|entry))[.!]?$/
  if (clauses.length !== 2 || !absoluteLoss.test(loss)) return null
  // Require the same baseline label before each verb and the same measured task.
  const label = text => text.trim().split(' ').slice(0, -1).join(' ')
  const subject = label(clauses[1])
  if (!subject || label(baseline.input.slice(0, baseline.index)) !== subject) return null
  const measure = after(baseline).split(/,? or /, 1)[0].replace(/[.!]$/, '')
  if (!measure || !clauses[0].startsWith(measure)) return null
  const method = clauses[0].slice(measure.length)
  if (method && !/^ (?:in|with|using|on) [\w-]+(?: [\w-]+){0,3}$/.test(method)) return null
  return `If both approaches succeed in ${goal} of ${total} cases, each can still miss ${total - goal}. Would that trigger both rules? Specify what improvement would justify switching.`
}

function guidance(concept, scope) {
  const review = concept.opportunity_review || {}
  const comparison = concept.comparison || {}
  const plan = concept.validation_plan || {}
  const market = concept.market_evidence?.market_decision
  const check = review.next_check || plan.experiment || comparison.outcome_measure
  const baseline = market?.baseline || comparison.current_approach || review.alternatives?.[0]?.name
  const [title, reason] = directions[review.decision_focus] || ['Test the smallest useful difference', 'Check what people use today.']
  const step = scope?.next_step
  // Owner assessments come from the existing validation service. Never infer
  // support from a quoted opinion, a plan, a market listing or an approval.
  const measurements = scope?.benchmark_protocol_id ? scope.observations?.filter(row =>
    row.kind !== 'peer_reply' && row.benchmark_result?.protocol_id === scope.benchmark_protocol_id) : []
  if (measurements?.some(row => row.benchmark_result.correct === false)) {
    return ['Fix the failed task first', 'At least one trial finished incorrectly. A faster wrong result cannot justify switching.',
      scope.concept?.benchmark?.task || review.task, 'Repeat this task']
  }
  if (step === 'reconsider') {
    return ['Keep the current approach for now', 'Your observations favor the current approach. Revisit this only if you find a need it still misses.',
      review.peer_question || comparison.limitation || baseline, review.peer_question ? 'Ask a user' : 'Recheck']
  }
  if (measurements?.some(row => row.benchmark_result.target === 'missed')) {
    return ['Recheck the missed target', 'At least one trial fell short of the agreed target. Compare the conditions before expanding the idea.',
      scope.concept?.benchmark?.task || check, 'Retest']
  }
  if (step === 'supported') {
    return ['Worth pursuing on a small scale', 'Your own observations support this change. Try it with a few intended users before expanding.',
      comparison.proposed_difference || review.task || plan.experiment, 'Start with']
  }
  if (step === 'mixed' || step === 'inconclusive' || step === 'interpret') {
    const reasons = {
      mixed: 'Your observations disagree. Check which users benefited and repeat the test for those who didn’t.',
      inconclusive: 'The outcome is still unclear. Repeat the comparison under the same conditions.',
      interpret: 'You have observations to assess. Compare them with the result you said would justify a change.',
    }
    return ['Hold off on expanding the idea', reasons[step], plan.success_criteria || check, plan.success_criteria ? 'Look for' : 'Next step']
  }
  if (market?.decision === 'try_existing') {
    return [`Try ${market.baseline} first`, 'Your selected research suggests this option may already cover the task. If it does, reuse it and skip the extra build.',
      review.task || check, 'Try this task']
  }
  if (!baseline && !check && !review.task) {
    return ['Start with one real example', 'There’s too little information to judge the benefit yet.',
      'What did someone try last time, and where did it get difficult?', 'Ask']
  }
  if (market?.decision === 'verify') {
    return ['Check the gap before building', `Your research leaves a question about ${baseline}. Check what people still struggle with today.`,
      review.peer_question || check || review.task, review.peer_question ? 'Ask a user' : 'Next step']
  }
  if (market?.decision === 'compare') {
    return [`Compare with ${baseline}`, review.switching_reason || reason, check || review.task, 'Try the same task both ways']
  }
  if (['app_context', 'owner_report'].includes(comparison.basis) && baseline && concept.unique_differentiators?.length === 0) {
    return [comparison.basis === 'app_context' ? 'Try the current app first' : 'Try the existing approach first',
      'There’s no clear advantage to building yet. If the current approach handles this task, keep it.',
      baseline, 'Try this first']
  }
  const tentative = comparison.basis ? comparison.basis === 'hypothesis'
    : !review.alternatives?.some(item => ['owner_report', 'app_context'].includes(item.basis))
  if (tentative) {
    const question = { new_app: 'Check why someone would switch', existing_app: 'Find the friction in the current app',
      feature: 'Check whether the feature is worth the extra step' }
    const gap = review.unmet_need || comparison.limitation
    return [question[review.decision_focus] || 'Check the problem before building', gap ? `Possible gap · ${gap}` : reason,
      check || review.peer_question || review.task || baseline, check ? 'Try the same task both ways' : 'Check first']
  }
  return [title, review.switching_reason || comparison.limitation || reason,
    check || review.task || baseline, 'Try the same task both ways']
}

export default function ValueRecommendation({ concept, scope, historical = false, compact = false }) {
  if (!concept || historical || scope?.can_record === false || ['changes_requested', 'cancelled'].includes(concept.status)) return null
  const [title, reason, action, label] = guidance(concept, scope)
  const plan = concept.validation_plan
  const tie = possibleCountTie(plan)
  const stoppingRule = scope?.next_step === 'supported' || !scope?.next_step || scope.next_step === 'run_test'
    ? plan?.reconsideration_criteria : null
  const details = <>
    <p>{reason}</p>
    {action && <p><strong>{label}</strong> · {action}</p>}
    {stoppingRule && <p className="text-muted-foreground"><strong>When to rethink it</strong> · {stoppingRule}</p>}
  </>
  const warning = tie && <p role="note" className="text-sm leading-relaxed text-foreground">
    <strong>Check the test criteria.</strong> {tie}
  </p>
  if (compact) return <>
    {warning}
    <details className="min-w-0 space-y-2 text-sm leading-relaxed [overflow-wrap:anywhere]">
      <summary className="cursor-pointer font-medium text-primary" aria-live="polite">Recommendation · {title}</summary>
      {details}
    </details>
  </>
  return <section aria-label="Value Engine recommendation" aria-live="polite"
    className="min-w-0 space-y-1.5 rounded-xl border border-primary/25 bg-primary/5 p-4 text-sm leading-relaxed text-foreground [overflow-wrap:anywhere]">
    <p className="text-xs font-medium text-muted-foreground">Recommendation</p>
    <h3 className="text-base font-semibold">{title}</h3>
    {warning}
    {details}
  </section>
}
