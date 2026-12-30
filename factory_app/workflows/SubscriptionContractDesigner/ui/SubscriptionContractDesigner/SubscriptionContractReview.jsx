import { useRef, useState } from 'react';
import { Button, Metric, Panel, StatusPill } from '@mozaiks/chat-ui/ui';

function asList(value) {
  return Array.isArray(value) ? value : [];
}

function TextList({ items, empty = 'None declared.' }) {
  const values = asList(items).filter(Boolean);
  if (!values.length) {
    return <p className="text-xs text-muted-foreground">{empty}</p>;
  }
  return (
    <ul className="flex flex-col gap-1">
      {values.map((item, index) => (
        <li key={`${item}-${index}`} className="text-xs text-foreground">
          {String(item)}
        </li>
      ))}
    </ul>
  );
}

function Section({ title, children }) {
  return (
    <section className="rounded-lg border border-border/60 bg-muted/20 p-4">
      <h3 className="mb-3 text-xs font-semibold uppercase text-muted-foreground">
        {title}
      </h3>
      {children}
    </section>
  );
}

function PlanCard({ plan, includedFeatures }) {
  const features = asList(includedFeatures);
  const limits = asList(plan?.usage_limits);
  const allowances = asList(plan?.token_allowances);

  return (
    <div className="rounded-lg border border-border/60 bg-background/60 p-4">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div>
          <h4 className="text-sm font-semibold text-foreground">
            {plan?.label || plan?.plan_id || 'Plan'}
          </h4>
          {plan?.plan_id && (
            <p className="font-mono text-xs text-muted-foreground">{plan.plan_id}</p>
          )}
        </div>
        {plan?.plan_id && <StatusPill tone="default">{plan.plan_id}</StatusPill>}
      </div>

      {plan?.description && (
        <p className="mb-3 text-sm text-muted-foreground">{plan.description}</p>
      )}

      {plan?.price && (
        <div className="mb-3 text-sm text-foreground">
          <p>Recurring price: {plan.price.currency.toUpperCase()} {(plan.price.amount_cents / 100).toFixed(2)} / {plan.price.interval}</p>
          {plan.price.display && <p>Customer-facing label: {plan.price.display}</p>}
        </div>
      )}

      <div className="grid gap-3 md:grid-cols-3">
        <div>
          <p className="mb-1 text-xs font-semibold text-muted-foreground">Included features</p>
          <TextList items={features} empty="No features selected." />
        </div>
        <div>
          <p className="mb-1 text-xs font-semibold text-muted-foreground">Usage limits (display only)</p>
          {limits.length ? (
            <ul className="flex flex-col gap-1">
              {limits.map((limit, index) => (
                <li key={`${limit?.meter_id || index}`} className="text-xs text-foreground">
                  <span className="font-mono">{limit?.meter_id}</span>
                  {limit?.monthly_limit != null && `: ${limit.monthly_limit} / month`}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-muted-foreground">None declared.</p>
          )}
        </div>
        <div>
          <p className="mb-1 text-xs font-semibold text-muted-foreground">Token Allowances</p>
          {allowances.length ? (
            <ul className="flex flex-col gap-1">
              {allowances.map((allowance, index) => (
                <li key={`${allowance?.wallet_id || index}`} className="text-xs text-foreground">
                  <span className="font-mono">{allowance?.wallet_id}</span>
                  {allowance?.amount != null && `: ${allowance.amount}`}
                  {allowance?.cadence && ` / ${allowance.cadence}`}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-xs text-muted-foreground">None declared.</p>
          )}
        </div>
      </div>
    </div>
  );
}

function RationaleTable({ rows }) {
  const items = asList(rows);
  if (!items.length) {
    return <p className="text-xs text-muted-foreground">No rationale entries were provided.</p>;
  }
  return (
    <div className="flex flex-col divide-y divide-border/50 rounded-lg border border-border/50">
      {items.map((row, index) => (
        <div key={index} className="grid gap-3 p-3 md:grid-cols-[160px_1fr_1fr]">
          <div className="font-mono text-xs text-muted-foreground">
            {row?.source_context || 'source'}
          </div>
          <p className="text-xs text-foreground">{row?.signal || 'No source signal.'}</p>
          <p className="text-xs text-foreground">{row?.decision || 'No decision.'}</p>
        </div>
      ))}
    </div>
  );
}

function UpdateList({ updates }) {
  const items = asList(updates);
  if (!items.length) {
    return <p className="text-xs text-muted-foreground">No gated module actions derived.</p>;
  }
  return (
    <ul className="flex flex-col gap-2">
      {items.map((update, index) => (
        <li key={index} className="rounded-md border border-border/50 bg-background/60 p-3 text-xs">
          <span className="font-mono text-foreground">{update?.module_id}.{update?.action_id}</span>
          <span className="mx-2 text-muted-foreground">requires</span>
          <span className="font-mono text-primary">{update?.entitlement_gate || 'no gate'}</span>
        </li>
      ))}
    </ul>
  );
}

export default function SubscriptionContractReview({ payload = {}, onResponse }) {
  const [confirmed, setConfirmed] = useState(false);
  const [meteredUsage, setMeteredUsage] = useState(false);
  const [changeText, setChangeText] = useState('');
  const [submitted, setSubmitted] = useState(null);
  const [failed, setFailed] = useState(false);
  const decisionLocked = useRef(false);

  const plans = asList(payload.plans);
  const selectedFeaturesByPlan = payload.selected_features_by_plan || {};
  const tokenWallets = asList(payload.token_wallets);
  const topUps = asList(payload.top_up_products);
  const addOns = asList(payload.add_on_products);
  const usagePolicies = asList(payload.usage_charge_policies);
  const moduleUpdates = asList(payload.module_contract_updates);
  const moduleGates = moduleUpdates.filter((update) => Boolean(update?.entitlement_gate));
  const pages = asList(payload.page_surface_requirements);
  const forbiddenOutputs = asList(payload.forbidden_outputs);
  const validationNotes = asList(payload.validation_notes);
  const contractRequired = Boolean(payload.contract_required);
  const customerAiUsage = payload.customer_ai_usage;
  const locked = Boolean(submitted) || typeof onResponse !== 'function';
  const canRequestChanges = changeText.trim().length > 0 && !locked;

  const summary = payload.review_boundary?.summary || (
    'This confirms the provider-neutral subscription contract for downstream app generation.'
  );

  async function submitDecision(decision) {
    if (locked || decisionLocked.current) return;
    decisionLocked.current = true;
    setSubmitted('pending');
    setFailed(false);
    try {
      if (await onResponse(decision) === false) throw new Error('Decision rejected');
      setSubmitted(decision.approved ? 'confirmed' : 'changes_requested');
    } catch {
      decisionLocked.current = false;
      setSubmitted(null);
      setFailed(true);
    }
  }

  const feedback = failed
    ? <p role="alert">We could not confirm your decision. Check the current review before trying again.</p>
    : submitted === 'pending' && <p role="status">Sending your decision…</p>;

  function confirmContract() {
    if ((contractRequired && !confirmed) || (customerAiUsage && !meteredUsage)) return;
    return submitDecision({
      action: 'confirm',
      approved: true,
      status: 'approved',
      ...(customerAiUsage ? { customer_ai_usage_choice: 'metered' } : {}),
    });
  }

  function requestChanges(requestedChanges, customerAiUsageChoice) {
    return submitDecision({
      action: 'request_changes',
      approved: false,
      status: 'changes_requested',
      requested_changes: requestedChanges,
      ...(customerAiUsageChoice ? { customer_ai_usage_choice: customerAiUsageChoice } : {}),
    });
  }

  const changeRequestFields = (
    <>
      <textarea
        aria-label="Requested changes"
        disabled={locked}
        value={changeText}
        onChange={(event) => setChangeText(event.target.value)}
        placeholder="Describe what should change before continuing."
        rows={3}
        className="min-h-[84px] rounded-lg border border-border bg-background px-3 py-2 text-sm text-foreground outline-none focus:border-primary"
        data-testid="subscription-contract-change-request"
      />
      <Button
        variant="secondary"
        disabled={!canRequestChanges}
        onClick={() => requestChanges(changeText.trim())}
        data-testid="request-subscription-contract-changes-cta"
      >
        {submitted === 'changes_requested' ? 'Changes Requested' : 'Request Changes'}
      </Button>
    </>
  );

  if (!contractRequired) {
    return (
      <Panel className="max-w-2xl">
        <h2 className="break-words text-xl font-semibold text-foreground">
          {payload.app_name || payload.app_id || 'Generated App'}
        </h2>
        <h3 className="mt-4 text-sm font-semibold text-foreground">No subscriptions</h3>
        <p className="mt-1 text-sm text-muted-foreground">
          No subscription plans are needed for this app.
        </p>
        <div className="mt-4">
          <Button
            variant="primary"
            disabled={locked}
            onClick={confirmContract}
            data-testid="confirm-subscription-contract-cta"
          >
            {submitted === 'confirmed' ? 'Confirmed' : 'Continue'}
          </Button>
          {feedback}
        </div>
        <details className="mt-4 border-t border-border/60 pt-3">
          <summary className="cursor-pointer text-sm text-muted-foreground">Request changes</summary>
          <div className="mt-3 flex flex-col gap-3">{changeRequestFields}</div>
        </details>
        {(payload.rationale || validationNotes.length > 0 || forbiddenOutputs.length > 0) && (
          <details className="mt-3 border-t border-border/60 pt-3">
            <summary className="cursor-pointer text-sm text-muted-foreground">Technical details</summary>
            <div className="mt-3 flex flex-col gap-3 break-words">
              {payload.rationale && <p className="text-sm text-muted-foreground">{payload.rationale}</p>}
              {validationNotes.length > 0 && (
                <Section title="Validation Notes"><TextList items={validationNotes} /></Section>
              )}
              {forbiddenOutputs.length > 0 && (
                <Section title="Guardrails"><TextList items={forbiddenOutputs} /></Section>
              )}
            </div>
          </details>
        )}
      </Panel>
    );
  }

  return (
    <Panel className="max-w-5xl">
      <div className="mb-4 flex flex-wrap items-start justify-between gap-3">
        <div>
          <p className="mb-1 text-xs font-semibold uppercase text-muted-foreground">
            Subscription Plan Review
          </p>
          <h2 className="text-xl font-semibold text-foreground">
            {payload.app_name || payload.app_id || 'Generated App'}
          </h2>
          {payload.rationale && (
            <p className="mt-2 max-w-3xl text-sm text-muted-foreground">
              {payload.rationale}
            </p>
          )}
        </div>
        <StatusPill tone="warning">Contract Required</StatusPill>
      </div>

      <div className="mb-4 rounded-lg border border-warning/40 bg-warning/10 px-4 py-3 text-sm text-warning">
        {summary}
      </div>

      <div className="mb-4 grid gap-3 md:grid-cols-4">
        <Metric label="Plans" value={plans.length} />
        <Metric label="Token Wallets" value={tokenWallets.length} />
        <Metric label="Add-Ons" value={addOns.length} />
        <Metric label="Gated Actions" value={moduleGates.length} />
      </div>

        <div className="flex flex-col gap-4">
          <Section title="Subscription Plans">
            <div className="grid gap-3">
              {plans.map((plan, index) => (
                <PlanCard
                  key={plan?.plan_id || index}
                  plan={plan}
                  includedFeatures={selectedFeaturesByPlan[plan?.plan_id]}
                />
              ))}
            </div>
          </Section>

          <div className="grid gap-4 lg:grid-cols-2">
            <Section title="Token Wallets">
              {tokenWallets.length ? (
                <ul className="flex flex-col gap-2">
                  {tokenWallets.map((wallet, index) => (
                    <li key={wallet?.wallet_id || index} className="rounded-md border border-border/50 bg-background/60 p-3 text-xs">
                      <p className="font-mono text-foreground">{wallet?.wallet_id}</p>
                      <p className="text-muted-foreground">
                        {wallet?.unit || 'tokens'} / {wallet?.scope || 'user'}
                      </p>
                      {wallet?.depleted_balance?.billing_route && (
                        <p className="mt-1 text-muted-foreground">
                          Depleted route: <span className="font-mono">{wallet.depleted_balance.billing_route}</span>
                        </p>
                      )}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="text-xs text-muted-foreground">This is access-only SaaS.</p>
              )}
            </Section>

            <Section title="Top-Ups, Add-Ons, And Usage Charges">
              <p className="mb-2 text-xs font-semibold text-muted-foreground">Top-up products</p>
              {topUps.length ? (
                <ul className="mb-3 flex flex-col gap-1">
                  {topUps.map((product, index) => (
                    <li key={product?.product_id || index} className="text-xs text-foreground">
                      <span className="font-mono">{product?.product_id}</span>
                      {product?.token_amount != null && `: ${product.token_amount} tokens`}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="mb-3 text-xs text-muted-foreground">None declared.</p>
              )}
              <p className="mb-2 text-xs font-semibold text-muted-foreground">Add-on products</p>
              {addOns.length ? (
                <ul className="mb-3 flex flex-col gap-1">
                  {addOns.map((product, index) => (
                    <li key={product?.add_on_id || index} className="text-xs text-foreground">
                      <span className="font-mono">{product?.add_on_id}</span>
                      {product?.price?.display && `: ${product.price.display}`}
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="mb-3 text-xs text-muted-foreground">None declared.</p>
              )}
              <p className="mb-2 text-xs font-semibold text-muted-foreground">Usage charge policies</p>
              <TextList
                items={usagePolicies.map((policy) => `${policy?.meter_id || 'meter'}: ${policy?.basis || 'basis'}`)}
              />
            </Section>
          </div>

          <Section title="Derived Module Action Gates">
            <UpdateList updates={moduleGates} />
          </Section>

          <Section title="Traceable Plan Reasoning">
            <RationaleTable rows={payload.plan_design_rationale} />
          </Section>

          <Section title="Generated App Surfaces">
            <TextList
              items={pages.map((page) => `${page?.route || page?.page_id}: ${page?.purpose || 'usage surface'}`)}
              empty="No additional page requirements declared."
            />
          </Section>

          {payload.yaml_preview && (
            <Section title="subscriptions.yaml Preview">
              <pre className="max-h-80 overflow-auto whitespace-pre-wrap rounded-md border border-border/50 bg-background/80 p-3 font-mono text-xs text-foreground">
                {payload.yaml_preview}
              </pre>
            </Section>
          )}
        </div>

      {validationNotes.length > 0 && (
        <Section title="Validation Notes">
          <TextList items={validationNotes} />
        </Section>
      )}

      {forbiddenOutputs.length > 0 && (
        <Section title="Guardrails">
          <TextList items={forbiddenOutputs} />
        </Section>
      )}

      {customerAiUsage && (
        <Section title="Customer AI usage">
          <p className="mb-3 text-sm text-foreground">
            This plan meters app LLM usage by tokens through {customerAiUsage.wallet_label}.
          </p>
          <label className="flex items-start gap-2 text-sm text-foreground">
            <input
              type="checkbox"
              checked={meteredUsage}
              disabled={locked}
              onChange={(event) => setMeteredUsage(event.target.checked)}
            />
            Use {customerAiUsage.wallet_label} for metered AI usage
          </label>
          <Button
            variant="secondary"
            className="mt-3"
            disabled={locked}
            onClick={() => requestChanges(
              'Include customer AI usage in the plan without a metered AI wallet. Keep unrelated pricing and entitlements unchanged.',
              'included',
            )}
          >
            Request included AI usage
          </Button>
        </Section>
      )}

      <div className="mt-4 rounded-lg border border-border/60 bg-background/60 p-4">
          <label className="flex items-start gap-3 text-sm text-foreground">
            <input
              type="checkbox"
              checked={confirmed}
              disabled={locked}
              onChange={(event) => setConfirmed(event.target.checked)}
              className="mt-1 accent-primary"
              data-testid="confirm-subscription-contract-checkbox"
            />
            <span>
              {payload.customer_plans_draft
                ? 'Save these changes as my draft. I will review the impact in Customer plans before publishing.'
                : 'This subscription plan contract matches what the user wants. Confirmation does not charge anyone, assign customers, or credit tokens.'}
            </span>
          </label>

        <div className="mt-4 flex flex-col gap-3">
          <Button
            variant="primary"
            disabled={!confirmed || (customerAiUsage && !meteredUsage) || locked}
            onClick={confirmContract}
            data-testid="confirm-subscription-contract-cta"
          >
            {submitted === 'confirmed'
              ? 'Confirmed'
              : payload.review_boundary?.confirmation_label || 'Confirm Subscription Plan Contract'}
          </Button>

          {changeRequestFields}
          {feedback}
        </div>
      </div>
    </Panel>
  );
}
