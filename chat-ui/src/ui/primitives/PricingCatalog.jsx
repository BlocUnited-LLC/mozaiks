/**
 * PricingCatalog — plan and add-on cards grouped into tabs.
 *
 * Every card action answers visibly. onPlanAction / onAddOnAction may return
 * an ActionOutcome object, or a Promise of one; it renders in a result slot
 * directly under the clicked card, scrolled into view and focused. While the
 * Promise is pending the slot shows a focused, busy role=status. A rejected
 * Promise shows a focused role=alert with Retry. Returning nothing keeps the
 * earlier behaviour (the caller answers on its own, e.g. by navigating).
 *
 * Optional page copy. A group carries the same fields in snake_case
 * (entry_line, strip, faq, compare), which win for that tab; subscriptions.yaml
 * pricing_catalog groups declare them with these shapes:
 *   entryLine  { text, action?: { label, href } } — a line under the cards, e.g.
 *              a free entry point. A host may pass action.onClick instead of
 *              href; it may return an outcome.
 *   strip      string[] — short assurances shown as one line under the cards.
 *   faq        [{ question, answer }]
 *   compare    { title?, columns?: plan_id[], rows: [{ label, note?, values: { [plan_id]: true|false|string } }] }
 *              — columns default to the tab's visible plans.
 *
 * Which plans a tab shows: its plan_ids; none listed means every plan, unless
 * the group is kind: add_on or sets show_plans: false.
 */

import { useMemo, useRef, useState } from 'react';

import { ActionOutcome, SCROLL_OFFSET_STYLE, isOutcome } from './ActionOutcome.jsx';
import { Button } from './Button.jsx';
import { StatusPill } from './Surface.jsx';
import { cn } from '../lib/cn.js';
import { featureName } from '../lib/subscriptionFeatures.js';

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function isThenable(value) {
  return value !== null && (typeof value === 'object' || typeof value === 'function') &&
    typeof value.then === 'function';
}

function itemId(item) {
  return item?.id ?? item?.add_on_id ?? item?.slot_id ?? item?.plan_id ?? '';
}

function domId(value) {
  return String(value).replace(/[^A-Za-z0-9_-]/g, '-');
}

function normalizeGroups(groups, plans) {
  if (Array.isArray(groups) && groups.length > 0) {
    return groups
      .filter(isRecord)
      .map((group) => ({
        ...group,
        group_id: group.group_id ?? group.id,
        plan_ids: Array.isArray(group.plan_ids) ? group.plan_ids : [],
        add_on_ids: Array.isArray(group.add_on_ids) ? group.add_on_ids : [],
      }))
      .filter((group) => group.group_id && group.label);
  }

  return [{
    group_id: 'plans',
    label: 'Plans',
    description: 'Compare available subscription plans.',
    kind: 'subscription',
    plan_ids: Array.isArray(plans) ? plans.map((plan) => plan.plan_id).filter(Boolean) : [],
    add_on_ids: [],
  }];
}

function formatPrice(plan) {
  return plan?.price_display || plan?.pricing?.display || plan?.price?.display || 'Custom';
}

function formatInterval(plan) {
  const interval = plan?.pricing?.interval || plan?.price?.interval || '';
  if (!interval || interval === 'custom' || String(formatPrice(plan)).includes('/')) return '';
  return `/${interval}`;
}

function usageLabel(plan) {
  return (
    plan?.managed_ai?.display ||
    plan?.usage_limits?.[0]?.monthly_limit_display ||
    plan?.usage_limits?.[0]?.label ||
    ''
  );
}

function OutcomeSlot({ slot, slotKey, onNavigate, onDismiss, onRetry, onOutcome }) {
  if (!slot || slot.key !== slotKey) return null;
  return (
    <div className="mt-3" data-outcome-slot="" style={SCROLL_OFFSET_STYLE}>
      <ActionOutcome
        outcome={slot.outcome}
        onNavigate={onNavigate}
        onDismiss={onDismiss}
        onRetry={onRetry}
        onOutcome={onOutcome}
      />
    </div>
  );
}

function PlanCard({ plan, currentPlanId, highlightedPlanId, actionLabel, onAction, busy, children }) {
  const isCurrent = plan.plan_id && plan.plan_id === currentPlanId;
  const isHighlighted = plan.plan_id && plan.plan_id === highlightedPlanId;
  const features = (Array.isArray(plan.capabilities) ? plan.capabilities : [])
    .filter(key => typeof key === 'string' && /^feature\.module\.[^.]+\.[^.]+$/.test(key))
    .map(featureName);
  const highlights = Array.isArray(plan.highlights) ? plan.highlights.slice(0, 4) : [];
  const benefits = [...new Set([...highlights, ...features])];
  const label = actionLabel || plan.cta_label || (isCurrent ? 'Current plan' : `Choose ${plan.label}`);
  const disabled = isCurrent || plan.disabled === true;
  const reasonId = `plan-reason-${domId(plan.plan_id)}`;
  const reason = disabled
    ? plan.disabled_reason || (isCurrent ? 'This is your current plan.' : plan.cta_label || 'Not available right now.')
    : plan.notice || '';

  return (
    <article
      data-plan-id={plan.plan_id}
      className={cn(
        'flex min-h-[25rem] flex-col rounded-xl border bg-card/32 p-5 shadow-sm shadow-black/5',
        isHighlighted ? 'border-primary/55 ring-1 ring-primary/25' : 'border-border/45',
      )}
    >
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="text-xl font-semibold text-foreground">{plan.label}</h3>
          {plan.description ? (
            <p className="mt-2 text-sm leading-6 text-muted-foreground">{plan.description}</p>
          ) : null}
        </div>
        {isCurrent ? <StatusPill tone="success">Current</StatusPill> : null}
      </div>

      <div className="mt-5 flex items-end gap-1">
        <span className="break-words text-2xl font-bold text-foreground">{formatPrice(plan)}</span>
        {formatInterval(plan) ? (
          <span className="pb-1 text-sm text-muted-foreground">{formatInterval(plan)}</span>
        ) : null}
      </div>

      {usageLabel(plan) ? (
        <div className="mt-4 rounded-lg border border-primary/25 bg-primary/8 px-3 py-2 text-sm font-semibold text-primary">
          {usageLabel(plan)}
        </div>
      ) : null}

      {benefits.length > 0 ? (
        <ul className="mt-5 space-y-2">
          {benefits.map((highlight) => (
            <li key={highlight} className="flex items-start gap-2 text-sm leading-5 text-muted-foreground">
              <span className="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-primary/80" />
              <span className="min-w-0 break-words">{highlight}</span>
            </li>
          ))}
        </ul>
      ) : null}

      {onAction ? (
        <div className="mt-auto pt-5">
          {reason ? <p id={reasonId} className="mb-2 text-sm text-muted-foreground">{reason}</p> : null}
          <Button
            className="h-auto w-full whitespace-normal"
            variant={isHighlighted ? 'primary' : 'secondary'}
            disabled={disabled}
            aria-describedby={reason ? reasonId : undefined}
            aria-busy={busy ? 'true' : undefined}
            onClick={(event) => onAction(plan, event.currentTarget)}
          >
            {label}
          </Button>
          {children}
        </div>
      ) : null}
    </article>
  );
}

function AddOnCard({ addOn, actionLabel, onAction, busy, children }) {
  const highlights = Array.isArray(addOn.highlights) ? addOn.highlights.slice(0, 3) : [];
  const price = addOn?.price?.display || addOn?.price_display || addOn?.display_price || '';
  const disabled = addOn.disabled === true;
  const reasonId = `add-on-reason-${domId(itemId(addOn))}`;
  const reason = disabled ? addOn.disabled_reason || addOn.cta_label || 'Not available right now.' : addOn.notice || '';

  return (
    <article data-add-on-id={itemId(addOn)} className="flex min-h-[16rem] flex-col rounded-xl border border-border/45 bg-card/32 p-5 shadow-sm shadow-black/5">
      <div className="flex items-start justify-between gap-3">
        <div>
          <h3 className="text-lg font-semibold text-foreground">{addOn.label}</h3>
          {addOn.description ? (
            <p className="mt-2 text-sm leading-6 text-muted-foreground">{addOn.description}</p>
          ) : null}
        </div>
        {price ? <div className="shrink-0 text-right text-xl font-bold text-foreground">{price}</div> : null}
      </div>

      {highlights.length > 0 ? (
        <ul className="mt-5 space-y-2">
          {highlights.map((highlight) => (
            <li key={highlight} className="flex items-start gap-2 text-sm leading-5 text-muted-foreground">
              <span className="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-primary/80" />
              <span>{highlight}</span>
            </li>
          ))}
        </ul>
      ) : null}

      {onAction ? (
        <div className="mt-auto pt-5">
          {reason ? <p id={reasonId} className="mb-2 text-sm text-muted-foreground">{reason}</p> : null}
          <Button
            className="w-full"
            variant="secondary"
            disabled={disabled}
            aria-describedby={reason ? reasonId : undefined}
            aria-busy={busy ? 'true' : undefined}
            onClick={(event) => onAction(addOn, event.currentTarget)}
          >
            {actionLabel || addOn.cta_label || 'View option'}
          </Button>
          {children}
        </div>
      ) : null}
    </article>
  );
}

function compareCell(value) {
  if (value === true) return <span><span aria-hidden="true">✓</span><span className="sr-only">Included</span></span>;
  if (value === false || value === null || value === undefined || value === '') {
    return <span><span aria-hidden="true">—</span><span className="sr-only">Not included</span></span>;
  }
  return String(value);
}

function CompareTable({ compare, plans }) {
  if (!isRecord(compare) || !Array.isArray(compare.rows) || compare.rows.length === 0) return null;
  const byId = new Map(plans.map((plan) => [plan.plan_id, plan]));
  const columns = (Array.isArray(compare.columns) && compare.columns.length ? compare.columns : plans.map((plan) => plan.plan_id))
    .filter((planId) => byId.has(planId));
  if (columns.length === 0) return null;
  return (
    <div className="overflow-x-auto rounded-xl border border-border/40">
      <table className="w-full min-w-[32rem] text-left text-sm">
        <caption className="px-4 pt-3 text-left text-base font-semibold text-foreground">
          {compare.title || 'Compare all features'}
        </caption>
        <thead>
          <tr>
            <th scope="col" className="px-4 py-2 font-semibold text-muted-foreground">Feature</th>
            {columns.map((planId) => (
              <th key={planId} scope="col" className="px-4 py-2 font-semibold text-foreground">{byId.get(planId).label}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {compare.rows.filter((row) => isRecord(row) && row.label).map((row) => (
            <tr key={row.label} className="border-t border-border/30">
              <th scope="row" className="px-4 py-2 font-medium text-foreground">
                {row.label}
                {row.note ? <span className="block text-xs font-normal text-muted-foreground">{row.note}</span> : null}
              </th>
              {columns.map((planId) => (
                <td key={planId} className="px-4 py-2 text-muted-foreground">{compareCell(row.values?.[planId])}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function Faq({ faq }) {
  const items = Array.isArray(faq) ? faq.filter((item) => isRecord(item) && item.question && item.answer) : [];
  if (items.length === 0) return null;
  return (
    <section aria-label="Frequently asked questions" className="space-y-2">
      <h3 className="text-base font-semibold text-foreground">Frequently asked questions</h3>
      {items.map((item) => (
        <details key={item.question} className="rounded-lg border border-border/40 px-4 py-3">
          <summary className="cursor-pointer text-sm font-semibold text-foreground">{item.question}</summary>
          <p className="mt-2 text-sm leading-6 text-muted-foreground">{item.answer}</p>
        </details>
      ))}
    </section>
  );
}

export function PricingCatalog({
  id,
  title,
  subtitle,
  plans = [],
  groups = [],
  add_ons = [],
  default_group_id,
  current_plan_id,
  highlighted_plan_id,
  plan_action_label,
  add_on_action_label,
  onPlanAction,
  onAddOnAction,
  onNavigate,
  pendingLabel = 'Working on it…',
  entryLine,
  strip,
  faq,
  compare,
}) {
  const normalizedPlans = Array.isArray(plans) ? plans.filter(isRecord) : [];
  const normalizedAddOns = Array.isArray(add_ons) ? add_ons.filter(isRecord) : [];
  const normalizedGroups = useMemo(
    () => normalizeGroups(groups, normalizedPlans),
    [groups, normalizedPlans],
  );
  const initialGroupId = default_group_id || normalizedGroups[0]?.group_id || 'plans';
  const [activeGroupId, setActiveGroupId] = useState(initialGroupId);
  const [slot, setSlot] = useState(null);
  const run = useRef(0);
  const tabsId = domId(id || 'pricing-catalog');
  const activeGroup = normalizedGroups.find((group) => group.group_id === activeGroupId) || normalizedGroups[0];
  const planIdSet = new Set(activeGroup?.plan_ids || []);
  const addOnIdSet = new Set(activeGroup?.add_on_ids || []);
  // The one rule shared with subscriptions.yaml and the live catalog publisher:
  // the listed plan_ids; none listed means every plan, unless the tab is an
  // add-on tab or sets show_plans: false.
  const showsPlans = activeGroup?.kind !== 'add_on' && activeGroup?.show_plans !== false;
  const visiblePlans = planIdSet.size
    ? normalizedPlans.filter((plan) => planIdSet.has(plan.plan_id))
    : showsPlans
      ? normalizedPlans
      : [];
  const visibleAddOns = addOnIdSet.size
    ? normalizedAddOns.filter((addOn) => addOnIdSet.has(itemId(addOn)))
    : activeGroup?.kind === 'add_on'
      ? normalizedAddOns
      : [];
  const tabEntryLine = activeGroup?.entry_line ?? entryLine;
  const tabStrip = activeGroup?.strip ?? strip;
  const tabFaq = activeGroup?.faq ?? faq;
  const tabCompare = activeGroup?.compare ?? compare;
  const stripItems = (Array.isArray(tabStrip) ? tabStrip : typeof tabStrip === 'string' ? [tabStrip] : [])
    .filter((item) => typeof item === 'string' && item.trim());

  if (normalizedPlans.length === 0 && normalizedAddOns.length === 0 && !tabEntryLine) return null;

  function show(key, outcome, trigger) {
    setSlot(outcome ? { key, outcome, trigger } : null);
  }

  function restoreFocus(trigger) {
    if (trigger && trigger.isConnected && !trigger.disabled) trigger.focus();
  }

  // One handler for every card: the result always lands under the card clicked.
  function answer(key, action, item, trigger) {
    if (!action) return;
    const current = ++run.current;
    let result;
    try {
      result = action(item);
    } catch {
      show(key, { kind: 'error', message: 'Something went wrong. Try again.' }, trigger);
      return;
    }
    if (isOutcome(result)) {
      show(key, result, trigger);
      return;
    }
    if (!isThenable(result)) return;
    show(key, { kind: 'notice', message: pendingLabel, busy: true }, trigger);
    result.then(
      (outcome) => {
        if (run.current !== current) return;
        if (isOutcome(outcome)) {
          show(key, outcome, trigger);
        } else {
          setSlot(null);
          restoreFocus(trigger);
        }
      },
      () => {
        if (run.current !== current) return;
        show(key, { kind: 'error', message: 'Something went wrong. Try again.' }, trigger);
      },
    );
  }

  function slotProps(key, action, item) {
    const current = run.current;
    return {
      slot,
      slotKey: key,
      onNavigate,
      onOutcome: (next) => {
        if (current === run.current) show(key, next, slot?.trigger);
      },
      onRetry: action ? () => answer(key, action, item, slot?.trigger) : undefined,
      onDismiss: () => {
        const trigger = slot?.trigger;
        run.current += 1;
        setSlot(null);
        requestAnimationFrame(() => restoreFocus(trigger));
      },
    };
  }

  function selectGroup(groupId) {
    run.current += 1;
    setSlot(null);
    setActiveGroupId(groupId);
  }

  function onTabKeyDown(event, index) {
    const keys = { ArrowRight: 1, ArrowLeft: -1 };
    if (!(event.key in keys)) return;
    event.preventDefault();
    const next = normalizedGroups[(index + keys[event.key] + normalizedGroups.length) % normalizedGroups.length];
    selectGroup(next.group_id);
    event.currentTarget.parentElement
      ?.querySelector(`[data-group-id="${CSS.escape(next.group_id)}"]`)
      ?.focus();
  }

  const entryAction = isRecord(tabEntryLine?.action) && tabEntryLine.action.label ? tabEntryLine.action : null;
  const entryText = typeof tabEntryLine === 'string' ? tabEntryLine : tabEntryLine?.text;
  const multipleGroups = normalizedGroups.length > 1;
  const panelId = `${tabsId}-panel`;

  return (
    <section className="space-y-5">
      {(title || subtitle) ? (
        <div className="max-w-3xl">
          {title ? <h2 className="text-2xl font-semibold text-foreground">{title}</h2> : null}
          {subtitle ? <p className="mt-2 text-sm leading-6 text-muted-foreground">{subtitle}</p> : null}
        </div>
      ) : null}

      {multipleGroups ? (
        <div role="tablist" aria-label="Plan families" className="flex flex-wrap gap-2 rounded-xl border border-border/40 bg-card/20 p-1.5">
          {normalizedGroups.map((group, index) => {
            const active = group.group_id === activeGroup.group_id;
            return (
              <button
                key={group.group_id}
                id={`${tabsId}-tab-${domId(group.group_id)}`}
                data-group-id={group.group_id}
                type="button"
                role="tab"
                aria-selected={active ? 'true' : 'false'}
                aria-controls={panelId}
                tabIndex={active ? 0 : -1}
                onClick={() => selectGroup(group.group_id)}
                onKeyDown={(event) => onTabKeyDown(event, index)}
                className={cn(
                  'rounded-lg px-4 py-2 text-sm font-semibold transition',
                  active
                    ? 'bg-primary text-primary-foreground shadow-sm shadow-primary/20'
                    : 'text-muted-foreground hover:bg-card/45 hover:text-foreground',
                )}
              >
                {group.label}
              </button>
            );
          })}
        </div>
      ) : null}

      <div
        id={panelId}
        role={multipleGroups ? 'tabpanel' : undefined}
        aria-labelledby={multipleGroups ? `${tabsId}-tab-${domId(activeGroup.group_id)}` : undefined}
        className="space-y-5"
      >
        {activeGroup?.description ? (
          <p className="text-sm leading-6 text-muted-foreground">{activeGroup.description}</p>
        ) : null}

        {visiblePlans.length > 0 ? (
          <div className="grid gap-4 [grid-template-columns:repeat(auto-fit,minmax(min(100%,15rem),1fr))]">
            {visiblePlans.map((plan) => {
              const key = `plan:${plan.plan_id}`;
              return (
                <PlanCard
                  key={plan.plan_id}
                  plan={plan}
                  currentPlanId={current_plan_id}
                  highlightedPlanId={highlighted_plan_id}
                  actionLabel={plan_action_label}
                  busy={slot?.key === key && slot.outcome?.busy === true}
                  onAction={onPlanAction ? (item, trigger) => answer(key, onPlanAction, item, trigger) : undefined}
                >
                  <OutcomeSlot {...slotProps(key, onPlanAction, plan)} />
                </PlanCard>
              );
            })}
          </div>
        ) : null}

        {visibleAddOns.length > 0 ? (
          <div className="grid gap-4 md:grid-cols-2">
            {visibleAddOns.map((addOn) => {
              const key = `add_on:${itemId(addOn)}`;
              return (
                <AddOnCard
                  key={itemId(addOn)}
                  addOn={addOn}
                  actionLabel={add_on_action_label}
                  busy={slot?.key === key && slot.outcome?.busy === true}
                  onAction={onAddOnAction ? (item, trigger) => answer(key, onAddOnAction, item, trigger) : undefined}
                >
                  <OutcomeSlot {...slotProps(key, onAddOnAction, addOn)} />
                </AddOnCard>
              );
            })}
          </div>
        ) : null}

        {entryText || entryAction ? (
          <div data-pricing-entry-line="" className="rounded-xl border border-border/40 px-4 py-3 text-sm text-muted-foreground">
            <div className="flex flex-wrap items-center gap-3">
              {entryText ? <span>{entryText}</span> : null}
              {entryAction ? (
                entryAction.href && !entryAction.onClick ? (
                  <a
                    href={entryAction.href}
                    className="font-semibold text-primary underline"
                    onClick={(event) => {
                      if (onNavigate && entryAction.href.startsWith('/') && !entryAction.href.startsWith('//')) {
                        event.preventDefault();
                        onNavigate(entryAction.href);
                      }
                    }}
                  >
                    {entryAction.label}
                  </a>
                ) : (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={(event) => answer('entry', entryAction.onClick, undefined, event.currentTarget)}
                  >
                    {entryAction.label}
                  </Button>
                )
              ) : null}
            </div>
            <OutcomeSlot {...slotProps('entry', entryAction?.onClick, undefined)} />
          </div>
        ) : null}

        {stripItems.length > 0 ? (
          <p data-pricing-strip="" className="text-sm text-muted-foreground">
            {stripItems.map((item, index) => (
              <span key={item}>
                {index > 0 ? <span aria-hidden="true"> · </span> : null}
                {item}
              </span>
            ))}
          </p>
        ) : null}

        <CompareTable compare={tabCompare} plans={visiblePlans} />
        <Faq faq={tabFaq} />
      </div>
    </section>
  );
}

export default PricingCatalog;
