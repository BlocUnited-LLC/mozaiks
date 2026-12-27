/**
 * SectionRenderer — renders a single AppPageSection using the PrimitiveRegistry.
 *
 * Responsibilities:
 *   - Resolve section.primitive → React component via PrimitiveRegistry
 *   - Adapt declarative schema config into live primitive props
 *   - Inject live data from usePageData when api_endpoint is present
 *   - Execute declarative page actions (navigate, event, workflow, submit, delete)
 *   - Hand any control's submit action that targets the installed billing
 *     adapter's declared checkout or payments action to that adapter, and
 *     render its outcome (under the card for PricingCatalog, else the section)
 *   - Answer every failed action with a focused, on-screen ActionOutcome
 *   - Render nested schema children for container primitives
 *   - Render section.title above the primitive when present
 *   - Render an Unknown fallback when the primitive type is not registered
 */

import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { getPrimitive, getPrimitiveSchema } from './PrimitiveRegistry.js';
import { getChildSections, resolvePath } from './schemaUtils.js';
import { emitAppEvent, useAppEvent } from '../hooks/useAppEventBus.js';
import { cn } from '../lib/cn.js';
import { useWorkflowStart } from '../../hooks/useWorkflowStart.js';
import { authFetch } from '../../adapters/api.js';
import { SubscriptionReview } from '../components/SubscriptionReview.jsx';
import { subscriptionAdapter } from '../components/SubscriptionUpgrade.jsx';
import { ActionOutcome, isOutcome } from '../primitives/ActionOutcome.jsx';

function UnknownPrimitive({ type }) {
  return (
    <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-sm text-destructive">
      Unknown primitive type: <code className="font-mono">{type}</code>
    </div>
  );
}

const GAP_VALUES = {
  sm: '2',
  md: '4',
  lg: '6',
};

function isRecord(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function titleize(value) {
  return String(value)
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (match) => match.toUpperCase());
}

function interpolateString(template, context) {
  if (typeof template !== 'string') return template;
  return template.replace(/\{([^}]+)\}/g, (_, token) => {
    const resolved = resolvePath(context, token.trim());
    return resolved === undefined || resolved === null ? '' : String(resolved);
  });
}

const SINGLE_TOKEN = /^\{([^}]+)\}$/;

// A payload entry that is exactly one token, such as `{form.price_amount}` or
// `{selected_row.task_id}`, carries the resolved value with its own type: a
// number field the Form coerced stays a number and a checkbox stays a boolean,
// which is what the module action's input_schema validates. A token that
// resolves to nothing (an empty optional number the Form left out) stays
// undefined, so JSON serialization drops the key instead of posting "".
// Only a template that mixes tokens with text is a string.
function interpolateValue(value, context) {
  if (typeof value === 'string') {
    const single = value.match(SINGLE_TOKEN);
    if (single) return resolvePath(context, single[1].trim());
    return interpolateString(value, context);
  }
  if (Array.isArray(value)) return value.map((item) => interpolateValue(item, context));
  if (isRecord(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([key, item]) => [key, interpolateValue(item, context)])
    );
  }
  return value;
}

function resolveActionType(action) {
  if (!isRecord(action)) return null;
  if (typeof action.action_type === 'string' && action.action_type.trim()) return action.action_type;
  if (typeof action.event_type === 'string' && action.event_type.trim()) return 'event';
  if (typeof action.workflow_id === 'string' && action.workflow_id.trim()) return 'workflow';
  if (typeof action.href === 'string' && action.href.trim()) return 'navigate';
  return null;
}

// The billing adapter executes the module actions it declares, so a page can
// bind checkout and the payments portal declaratively and still get an outcome.
function billingDelegate(action, actionType) {
  if (actionType !== 'submit' || typeof action?.href !== 'string') return null;
  const billing = subscriptionAdapter();
  if (!billing) return null;
  if (typeof billing.startCheckout === 'function' && billing.checkoutModule && billing.checkoutAction &&
      action.href === `/api/modules/${billing.checkoutModule}/${billing.checkoutAction}`) {
    return { kind: 'checkout', billing };
  }
  if (typeof billing.openPayments === 'function' && billing.paymentsModule && billing.paymentsAction &&
      action.href === `/api/modules/${billing.paymentsModule}/${billing.paymentsAction}`) {
    return { kind: 'payments', billing };
  }
  return null;
}

const PAYMENTS_FAILED = { kind: 'error', message: 'Could not open payments. Nothing changed.' };
const CHECKOUT_FAILED = { kind: 'error', message: 'Checkout could not start. Nothing was charged.' };

// The plan a checkout control means: the card's own plan, a form's values or
// the action's payload, merged over the selected row.
function checkoutPlan(action, context, extraContext) {
  const row = isRecord(context.selected_row) ? context.selected_row : {};
  const source = action.payload != null
    ? interpolateValue(action.payload, context)
    : extraContext.values ?? row;
  return isRecord(source) ? { ...row, ...source } : row;
}

function normalizeColumns(columns) {
  if (!Array.isArray(columns)) return [];
  return columns
    .filter((column) => typeof column === 'string' || isRecord(column))
    .map((column) => {
      if (typeof column === 'string') {
        return {
          key: column,
          label: titleize(column),
          sortable: true,
        };
      }

      const key = column.key;
      return {
        ...column,
        key,
        label: column.label ?? titleize(key ?? 'value'),
      };
    })
    .filter((column) => typeof column.key === 'string' && column.key.trim());
}

function normalizeFormFields(fields) {
  if (!Array.isArray(fields)) return [];
  return fields
    .filter(isRecord)
    .map((field, index) => ({
      ...field,
      name: field.name ?? `field-${index + 1}`,
      type: field.type ?? 'text',
    }));
}

function buildActionContext(liveData, extraContext = {}) {
  const selectedRows = Array.isArray(extraContext.selectedRows) ? extraContext.selectedRows : [];
  const selectedRow = selectedRows[0] ?? null;
  const values = isRecord(extraContext.values) ? extraContext.values : {};

  return {
    ...(isRecord(liveData) ? liveData : {}),
    ...(isRecord(selectedRow) ? selectedRow : {}),
    row: selectedRow,
    selected_row: selectedRow,
    selected_rows: selectedRows,
    values,
    form: values,
    data: liveData ?? null,
    result: liveData ?? null,
  };
}

function materializeActions(actions, executeAction, defaultPrefix) {
  if (!Array.isArray(actions)) return [];

  return actions
    .filter(isRecord)
    .map((action, index) => {
      const id = typeof action.id === 'string' && action.id.trim()
        ? action.id
        : `${defaultPrefix}-action-${index + 1}`;
      const schemaAction = { ...action, id };
      return {
        ...schemaAction,
        onClick: () => executeAction(schemaAction),
      };
    });
}

function buildEmptyAction(config, executeAction, defaultPrefix) {
  if (!isRecord(config)) return undefined;

  const [action] = materializeActions(
    isRecord(config.action) ? [config.action] : [],
    executeAction,
    defaultPrefix,
  );

  return action;
}

function buildButtonAction(config) {
  if (!isRecord(config)) return null;
  if (isRecord(config.action)) return config.action;

  if (!config.action_type && !config.event_type && !config.workflow_id && !config.href) {
    return null;
  }

  return {
    label: config.label ?? 'Action',
    action_type: config.action_type,
    href: config.href ?? null,
    event_type: config.event_type ?? null,
    workflow_id: config.workflow_id ?? null,
    context_variables: isRecord(config.context_variables) ? config.context_variables : null,
    payload: isRecord(config.payload) ? config.payload : null,
  };
}

function resolveTableData(config, liveData) {
  if (Array.isArray(config.data)) return config.data;
  if (typeof config.data_key === 'string' && config.data_key.trim()) {
    const resolved = resolvePath(liveData, config.data_key.trim());
    return Array.isArray(resolved) ? resolved : [];
  }
  if (Array.isArray(liveData)) return liveData;
  if (isRecord(liveData)) {
    return liveData.items ?? liveData.results ?? liveData.rows ?? liveData.data ?? [];
  }
  return [];
}

function resolveArrayConfig(config, liveData, staticKey, pathKey, fallbackPaths = []) {
  if (Array.isArray(config?.[staticKey])) return config[staticKey];
  const candidatePaths = [
    typeof config?.[pathKey] === 'string' ? config[pathKey] : null,
    ...fallbackPaths,
  ].filter(Boolean);

  for (const path of candidatePaths) {
    const resolved = resolvePath(liveData, path);
    if (Array.isArray(resolved)) return resolved;
  }

  return [];
}

function formatDataValue(value, format) {
  if (value === undefined || value === null || value === '') return '—';

  if (format === 'number') {
    const number = Number(value);
    return Number.isFinite(number) ? new Intl.NumberFormat().format(number) : String(value);
  }

  if (format === 'currency') {
    const number = Number(value);
    return Number.isFinite(number)
      ? new Intl.NumberFormat(undefined, {
          style: 'currency',
          currency: 'USD',
          maximumFractionDigits: number % 1 === 0 ? 0 : 2,
        }).format(number)
      : String(value);
  }

  if (format === 'percent') {
    const number = Number(value);
    if (!Number.isFinite(number)) return String(value);
    const normalized = Math.abs(number) <= 1 ? number * 100 : number;
    return `${new Intl.NumberFormat(undefined, { maximumFractionDigits: 1 }).format(normalized)}%`;
  }

  return String(value);
}

function resolveConfigValue(config, liveData, keyName, fallbackKeyName, loading = false) {
  const key = config?.[keyName];
  if (typeof key === 'string' && key.trim()) {
    const resolved = resolvePath(liveData, key.trim());
    if (resolved !== undefined && resolved !== null && resolved !== '') return resolved;
    return loading ? '...' : undefined;
  }
  return config?.[fallbackKeyName];
}

function resolveTrendDetail(config, liveData) {
  const trend = resolveConfigValue(config, liveData, 'trend_key', 'trend');
  if (trend === undefined || trend === null || trend === '') return config.detail;

  const number = Number(trend);
  const prefix = Number.isFinite(number) && number > 0 ? '+' : '';
  const formatted = `${prefix}${formatDataValue(trend, config.trend_format ?? 'percent')}`;
  return config.trend_label ? `${formatted} ${config.trend_label}` : formatted;
}

function materializeMetricConfig(config, liveData, loading = false) {
  const rawValue = resolveConfigValue(config, liveData, 'value_key', 'value', loading);
  const rawDetail = resolveConfigValue(config, liveData, 'detail_key', 'detail', loading);
  const detail = rawDetail ?? resolveTrendDetail(config, liveData);

  return {
    ...config,
    value: formatDataValue(rawValue, config.format),
    detail: detail === undefined || detail === null || detail === ''
      ? undefined
      : formatDataValue(detail, config.detail_format),
  };
}

function materializeSummaryItems(items, liveData, loading = false) {
  if (!Array.isArray(items)) return [];
  return items
    .filter(isRecord)
    .map((item) => materializeMetricConfig(item, liveData, loading));
}

/**
 * @param {object} props
 * @param {AppPageSection}   props.section    - Section definition from AppPageSchema
 * @param {object}           props.pageData   - { data, loading, error } keyed by section.id
 * @param {(id?:string)=>void} props.onRefetch - Called when the section wants to reload data
 * @param {(path:string)=>void} [props.onNavigate]
 */
export function SectionRenderer({
  section,
  pageData,
  onRefetch,
  onNavigate,
  className,
  inheritedData = null,
  inheritedLoading = false,
  inheritedRefreshTargetId = null,
  inheritedActionContext = null,
  inheritedModalId = null,
}) {
  const Primitive = getPrimitive(section.primitive);
  const { startWorkflow, error: workflowError, clearError: clearWorkflowError } = useWorkflowStart();
  const [modalContext, setModalContext] = useState(null);
  const [actionError, setActionError] = useState(null);
  const [sectionOutcome, setSectionOutcome] = useState(null);
  const visibleActionError = actionError || workflowError;
  // One object per message, so the error takes focus once when it appears.
  const errorOutcome = useMemo(
    () => (visibleActionError ? { kind: 'error', message: visibleActionError, retry: false } : null),
    [visibleActionError],
  );
  // One dispatch token per section. A new action, opening or closing this
  // modal, or leaving the page invalidates the pending one: its adapter call is
  // aborted through the signal and its late result is ignored, so an old click
  // can never replace a newer answer or open checkout on its own.
  const dispatch = useRef({ epoch: 0, controller: null });
  const invalidateDispatch = useCallback(() => {
    dispatch.current.epoch += 1;
    dispatch.current.controller?.abort();
    dispatch.current.controller = null;
  }, []);
  useEffect(() => invalidateDispatch, [invalidateDispatch]);
  useAppEvent('ui.modal.open', section.id, (payload) => {
    invalidateDispatch();
    setModalContext({ selectedRows: payload.selected_rows ?? [] });
    setActionError(null);
    setSectionOutcome(null);
  });

  if (!Primitive) {
    return <UnknownPrimitive type={section.primitive} />;
  }

  const config = section.config ?? {};

  // Dev-mode schema validation — warns on missing required fields or bad enum values.
  // Never throws; advisory only. Remove the env check to enable in production.
  if (process.env.NODE_ENV === 'development') {
    const schema = getPrimitiveSchema(section.primitive);
    if (schema) {
      const violations = [];
      const required = schema.required ?? [];
      for (const field of required) {
        if (config[field] === undefined || config[field] === null) {
          violations.push(`missing required field "${field}"`);
        }
      }
      const props = schema.properties ?? {};
      for (const [field, def] of Object.entries(props)) {
        const val = config[field];
        if (val === undefined || val === null) continue;
        if (def.enum && !def.enum.includes(val)) {
          violations.push(`field "${field}" value "${val}" not in allowed values: ${def.enum.join(', ')}`);
        }
        if (def.type === 'array' && !Array.isArray(val)) {
          violations.push(`field "${field}" must be an array`);
        }
        if (def.type === 'integer' && typeof val !== 'number') {
          violations.push(`field "${field}" must be a number`);
        }
      }
      if (violations.length) {
        console.warn(
          `⚠️ [SectionRenderer] Config violations for section "${section.id}" (${section.primitive}):`,
          violations
        );
      }
    }
  }
  const liveState = pageData?.[section.id];
  const hasOwnBinding = liveState !== undefined;
  const effectiveData = hasOwnBinding ? liveState.data : inheritedData;
  const effectiveLoading = hasOwnBinding ? (liveState.loading ?? false) : inheritedLoading;
  const refreshTargetId = hasOwnBinding ? section.id : inheritedRefreshTargetId;
  const componentId = section.id;
  const actionContext = modalContext ?? inheritedActionContext ?? {};
  const modalId = section.primitive === 'Modal' ? section.id : inheritedModalId;

  const refetchCurrentSection = useCallback(() => {
    if (!onRefetch || !refreshTargetId) return Promise.resolve(null);
    return onRefetch(refreshTargetId);
  }, [onRefetch, refreshTargetId]);

  // inline: the caller renders the returned outcome itself (PricingCatalog cards).
  const executeAction = useCallback(async (action, extraContext = {}, { throwErrors = false, inline = false } = {}) => {
    if (!isRecord(action)) return null;

    const actionType = resolveActionType(action);
    const context = buildActionContext(effectiveData, { ...actionContext, ...extraContext });
    invalidateDispatch();
    const controller = new AbortController();
    dispatch.current.controller = controller;
    const epoch = dispatch.current.epoch;
    const isCurrent = () => dispatch.current.epoch === epoch;
    clearWorkflowError?.();
    setActionError(null);
    setSectionOutcome(null);

    // Every control kind that targets the billing adapter's checkout or
    // payments action runs through the adapter and answers with its outcome.
    const delegate = billingDelegate(action, actionType);
    if (delegate) {
      const checkout = delegate.kind === 'checkout';
      if (!inline) {
        setSectionOutcome({ kind: 'notice', busy: true, message: checkout ? 'Opening checkout…' : 'Opening payments…' });
      }
      let outcome = null;
      try {
        if (checkout) {
          const plan = checkoutPlan(action, context, extraContext);
          // The control's own catalog revision wins over the section's data.
          const revision = Number.isSafeInteger(plan.revision) ? plan.revision : resolvePath(effectiveData, 'revision');
          outcome = plan.plan_id
            ? await delegate.billing.startCheckout({
                plan, revision: Number.isSafeInteger(revision) ? revision : undefined, scope: {},
                signal: controller.signal,
              })
            : { kind: 'error', message: 'Choose a plan first. Nothing was charged.', retry: false };
        } else {
          outcome = await delegate.billing.openPayments({
            intent: 'manage', returnUrl: window.location.href, signal: controller.signal,
          });
        }
      } catch {
        outcome = null;
      }
      // A newer action, a closed or reopened modal, or leaving the page made this stale.
      if (!isCurrent()) return null;
      if (!isOutcome(outcome)) outcome = checkout ? CHECKOUT_FAILED : PAYMENTS_FAILED;
      if (!inline) setSectionOutcome(outcome);
      return outcome;
    }

    try {
      if (actionType === 'event' && action.event_type) {
        const payload = interpolateValue(action.payload ?? {}, context);
        if (action.event_type === 'ui.modal.open') {
          payload.selected_rows = context.selected_rows;
        }
        emitAppEvent(action.event_type, payload);
        return payload;
      }

      if (actionType === 'navigate' && action.href) {
        const target = interpolateString(action.href, context);
        if (!target) return null;
        if (onNavigate) {
          onNavigate(target);
        } else {
          window.location.assign(target);
        }
        return target;
      }

      if (actionType === 'workflow' && action.workflow_id) {
        const workflowId = interpolateString(action.workflow_id, context);
        if (!workflowId) return null;
        const workflowContext = isRecord(action.context_variables)
          ? interpolateValue(action.context_variables, context)
          : {};
        // The hook navigates, or sets and logs its error, before it returns. Its
        // signal option makes a superseded start skip all of that, and the check
        // below keeps a stale result from closing a dialog.
        const started = await startWorkflow(workflowId, workflowContext, {
          trigger_source: 'page',
          action_id: action.id ?? null,
          journey_id: action.journey_id ?? null,
          signal: controller.signal,
        });
        return isCurrent() ? started : null;
      }

      if ((actionType === 'submit' || actionType === 'delete') && action.href) {
        const target = interpolateString(action.href, context);
        if (!target) return null;

        const method = actionType === 'delete' && !target.startsWith('/api/modules/') ? 'DELETE' : 'POST';
        const body = action.payload != null
          ? interpolateValue(action.payload, context)
          : extraContext.values ?? context.selected_row ?? {};

        const request = {
          method,
          headers: { 'Content-Type': 'application/json' },
        };

        if (body !== undefined && body !== null) {
          request.body = JSON.stringify(body);
        }

        const href = window.location.href;
        const trigger = document.activeElement;
        const response = await authFetch(target, request);
        // Every result passes the dispatch check before any side effect: a stale
        // one never refetches, opens the upgrade prompt, closes a dialog (which
        // would abort the newer action) or shows an outcome.
        if (!isCurrent()) return null;
        if (!response.ok) {
          if (response.status === 402 && href === window.location.href) {
            const body = await response.json().catch(() => null);
            if (!isCurrent()) return null;
            const denial = body?.detail ?? body;
            if (denial?.error_code === 'ENTITLEMENT_REQUIRED' && denial.capability_id && denial.scope_key &&
                target === '/api/modules/' + denial.module + '/' + denial.action) {
              window.dispatchEvent(new CustomEvent('mozaiks:entitlement-required', {
                detail: { href, trigger, moduleName: denial.module, actionName: denial.action,
                  capabilityId: denial.capability_id, scopeKey: denial.scope_key, scope: {} },
              }));
              return null;
            }
          }
          throw new Error(`${response.status} ${response.statusText}`);
        }

        if (inline && response.status !== 204 && response.headers.get('content-type')?.includes('json')) {
          const result = await response.json();
          if (!isCurrent()) return null;
          if (result?.success === false) {
            return { kind: 'error', message: 'This action could not be completed. Please try again.' };
          }
        }
        await onRefetch?.();
        if (!isCurrent()) return null;
        if (action.closes_modal && modalId) {
          emitAppEvent('ui.modal.close', { modal_id: modalId });
        }
        return response;
      }

      return null;
    } catch (error) {
      // A stale failure does nothing: it never replaces the answer to a newer action.
      if (!isCurrent()) return null;
      console.error(`❌ Failed to execute page action for section '${section.id}'`, error);
      if (throwErrors) throw error;
      setActionError(error.message || 'The action could not be completed. Please try again.');
      return null;
    }
  }, [effectiveData, actionContext, modalId, onNavigate, onRefetch, section.id, startWorkflow, clearWorkflowError, invalidateDispatch]);

  // PricingCatalog renders the outcome under the clicked card.
  const catalogAction = useCallback(async (action, item) => {
    const actionType = resolveActionType(action);
    const result = await executeAction(action, { selectedRows: item ? [item] : [] }, { throwErrors: true, inline: true });
    if (isOutcome(result)) return result;
    if ((actionType === 'submit' || actionType === 'delete') && result) {
      return { kind: 'notice', message: `${action.label || 'Action'}: done.` };
    }
    if (actionType === 'navigate' && !result) {
      return { kind: 'error', message: 'This option is not available right now.', retry: false };
    }
    return null;
  }, [executeAction]);

  const nestedChildren = getChildSections(section).map((child) => (
    <SectionRenderer
      key={child.id}
      section={child}
      pageData={pageData}
      onRefetch={onRefetch}
      onNavigate={onNavigate}
      inheritedData={effectiveData}
      inheritedLoading={effectiveLoading}
      inheritedRefreshTargetId={refreshTargetId}
      inheritedActionContext={actionContext}
      inheritedModalId={modalId}
    />
  ));

  let primitiveProps;

  switch (section.primitive) {
    case 'PageHeader': {
      const headerActions = materializeActions(config.actions, executeAction, section.id);
      const actionLookup = new Map(headerActions.map((action) => [action.id ?? action.label, action]));
      primitiveProps = {
        id: componentId,
        title: config.title,
        subtitle: config.subtitle,
        actions: headerActions,
        title_font: config.title_font ?? null,
        onAction: (actionId) => {
          const action = actionLookup.get(actionId);
          if (action) void executeAction(action, {});
        },
      };
      break;
    }
    case 'SummaryStrip':
      primitiveProps = {
        id: componentId,
        items: materializeSummaryItems(config.items, effectiveData, effectiveLoading),
      };
      break;
    case 'PricingCatalog': {
      const planAction = isRecord(config.plan_action) ? config.plan_action : null;
      const addOnAction = isRecord(config.add_on_action) ? config.add_on_action : null;
      const currentPlanId = resolveConfigValue(
        config,
        effectiveData,
        'current_plan_key',
        'current_plan_id',
        effectiveLoading,
      );
      const defaultGroupId = resolveConfigValue(
        config,
        effectiveData,
        'default_group_key',
        'default_group_id',
        effectiveLoading,
      ) ?? resolvePath(effectiveData, 'pricing_catalog.default_group_id');

      primitiveProps = {
        id: componentId,
        title: config.title,
        subtitle: config.subtitle,
        plans: resolveArrayConfig(config, effectiveData, 'plans', 'plans_key', ['plans']),
        groups: resolveArrayConfig(config, effectiveData, 'groups', 'groups_key', ['pricing_catalog.groups']),
        add_ons: resolveArrayConfig(config, effectiveData, 'add_ons', 'add_ons_key', [
          'add_ons',
          'addons',
          'marketplace_placements_pricing',
        ]),
        default_group_id: defaultGroupId,
        current_plan_id: currentPlanId,
        highlighted_plan_id: config.highlighted_plan_id,
        plan_action_label: config.plan_action_label,
        add_on_action_label: config.add_on_action_label,
        onPlanAction: planAction ? (plan) => catalogAction(planAction, plan) : undefined,
        onAddOnAction: addOnAction ? (addOn) => catalogAction(addOnAction, addOn) : undefined,
        onNavigate,
        entryLine: isRecord(config.entry_line) ? config.entry_line : undefined,
        strip: Array.isArray(config.strip) ? config.strip : undefined,
        faq: Array.isArray(config.faq) ? config.faq : undefined,
        compare: isRecord(config.compare) ? config.compare : undefined,
      };
      break;
    }
    case 'InlineEmptyState': {
      const action = buildEmptyAction(config, executeAction, section.id);
      primitiveProps = {
        id: componentId,
        title: config.title,
        description: config.description,
        action,
      };
      break;
    }
    case 'LoadingState':
      primitiveProps = {
        id: componentId,
        label: config.label,
      };
      break;
    case 'ErrorState': {
      const action = buildEmptyAction(config, executeAction, section.id);
      primitiveProps = {
        id: componentId,
        title: config.title,
        message: config.message,
        action,
      };
      break;
    }
    case 'Panel':
    case 'SurfaceCard':
      primitiveProps = {
        id: componentId,
        title: config.title,
        eyebrow: config.eyebrow,
        subtitle: config.subtitle,
        accent: config.accent,
        children: nestedChildren.length ? nestedChildren : undefined,
      };
      break;
    case 'StatusPill':
      primitiveProps = {
        id: componentId,
        label: config.label,
        tone: config.tone ?? 'default',
        size: config.size,
        dot: config.dot,
      };
      break;
    case 'Metric':
      primitiveProps = {
        id: componentId,
        ...materializeMetricConfig(config, effectiveData, effectiveLoading),
      };
      break;
    case 'SegmentedBar':
      primitiveProps = {
        id: componentId,
        segments: Array.isArray(config.segments) ? config.segments : [],
      };
      break;
    case 'ResourceTable':
    case 'DataTable': {
      const actions = materializeActions(config.actions, executeAction, section.id);
      const emptyAction = buildEmptyAction(config.empty, executeAction, `${section.id}-empty`);
      const actionLookup = new Map(actions.map((action) => [action.id, action]));
      if (emptyAction) {
        actionLookup.set(emptyAction.id, emptyAction);
      }

      primitiveProps = {
        id: componentId,
        columns: normalizeColumns(config.columns),
        data: config.pagination_mode === 'server' ? liveState?.rows : resolveTableData(config, effectiveData),
        selection: config.selection ?? 'none',
        pagination: config.pagination ?? true,
        pagination_mode: config.pagination_mode ?? 'client',
        page_size: config.page_size ?? 20,
        total: liveState?.total,
        query: liveState?.query,
        onQueryChange: (query) => onRefetch?.(section.id, query),
        search: config.search ?? true,
        search_placeholder: config.search_placeholder,
        search_keys: config.search_keys,
        filters: config.filters,
        default_filter: config.default_filter,
        sorts: config.sorts,
        default_sort: config.default_sort,
        actions,
        onAction: (actionId, selectedRows) => {
          const action = actionLookup.get(actionId);
          if (action) {
            void executeAction(action, { selectedRows });
          }
        },
        empty: config.empty
          ? { ...config.empty, action: emptyAction }
          : emptyAction
            ? { action: emptyAction }
            : undefined,
        loading: effectiveLoading,
        error: liveState?.error,
        onRefresh: refreshTargetId ? refetchCurrentSection : undefined,
        variant: section.primitive === 'ResourceTable' ? 'resource' : undefined,
      };
      break;
    }
    case 'Form': {
      const submitAction = isRecord(config.submit_action) ? config.submit_action : null;
      const [cancelAction] = materializeActions(
        isRecord(config.cancel_action) ? [config.cancel_action] : [],
        executeAction,
        `${section.id}-cancel`,
      );

      primitiveProps = {
        id: componentId,
        fields: normalizeFormFields(config.fields),
        initial_values: config.initial_values_key
          ? resolvePath(buildActionContext(effectiveData, actionContext), config.initial_values_key)
          : null,
        layout: config.layout ?? 'vertical',
        columns: config.columns ?? 2,
        submit_label: config.submit_label ?? 'Submit',
        onSubmit: submitAction
          ? (values) => executeAction(submitAction, { values })
          : undefined,
        onCancel: cancelAction?.onClick,
        cancel_label: config.cancel_label ?? 'Cancel',
        disabled: config.disabled ?? false,
      };
      break;
    }
    case 'Grid':
      primitiveProps = {
        columns: Number(config.columns ?? 3),
        gap: GAP_VALUES[String(config.gap)] ?? String(config.gap ?? '4'),
        children: nestedChildren,
      };
      break;
    case 'Button': {
      const action = buildButtonAction(config);
      primitiveProps = {
        label: config.label,
        variant: config.variant ?? 'primary',
        size: config.size ?? 'default',
        icon: config.icon,
        disabled: config.disabled ?? false,
        onClick: action
          ? () => {
              void executeAction(action);
            }
          : undefined,
      };
      break;
    }
    case 'Modal':
      primitiveProps = {
        id: componentId,
        title: interpolateString(config.title, buildActionContext(effectiveData, actionContext)),
        description: interpolateString(config.description, buildActionContext(effectiveData, actionContext)),
        size: config.size ?? 'medium',
        // A footer action that answers with an outcome (checkout, a refusal,
        // payments) keeps the dialog open and shows that outcome inside it.
        actions: materializeActions(config.actions, async (action) => {
          const result = await executeAction(action);
          return isOutcome(result) ? null : result;
        }, section.id),
        children: sectionOutcome ? [
          ...nestedChildren,
          <div key="action-outcome" className="mt-3">
            <ActionOutcome
              outcome={sectionOutcome}
              onNavigate={onNavigate}
              onOutcome={setSectionOutcome}
              onDismiss={() => setSectionOutcome(null)}
            />
          </div>,
        ] : nestedChildren,
        open: config.open,
        error: visibleActionError,
        onClose: () => {
          invalidateDispatch();
          setSectionOutcome(null);
        },
      };
      break;
    case 'Alert':
      primitiveProps = {
        id: componentId,
        title: interpolateString(config.title, buildActionContext(effectiveData, actionContext)),
        message: interpolateString(config.message, buildActionContext(effectiveData, actionContext)),
        variant: config.variant ?? 'default',
        dismissible: config.dismissible ?? false,
      };
      break;
    case 'Skeleton':
      primitiveProps = {
        rows: config.rows ?? 3,
        height: config.height ?? 'h-4',
      };
      break;
    case 'Empty': {
      const action = buildEmptyAction(config, executeAction, section.id);
      primitiveProps = {
        title: config.title,
        message: config.message,
        action,
        icon: config.icon,
      };
      break;
    }
    case 'Timeline':
      primitiveProps = {
        id: componentId,
        title: config.title,
        items: Array.isArray(config.items) ? config.items : [],
      };
      break;
    case 'CodeBlock':
      primitiveProps = {
        id: componentId,
        title: config.title,
        code: config.code ?? '',
        language: config.language,
        filename: config.filename,
      };
      break;
    case 'ProgressTracker':
      primitiveProps = {
        id: componentId,
        title: config.title,
        stages: Array.isArray(config.stages) ? config.stages : [],
      };
      break;
    case 'AlertBanner': {
      const bannerActions = materializeActions(config.actions, executeAction, section.id);
      primitiveProps = {
        id: componentId,
        message: config.message,
        title: config.title,
        variant: config.variant ?? 'info',
        dismissible: config.dismissible ?? false,
        actions: bannerActions,
        onAction: (actionId) => {
          const action = bannerActions.find((a) => (a.id ?? a.label) === actionId);
          if (action) void executeAction(action);
        },
      };
      break;
    }
    case 'ActionButton': {
      const buttonActions = materializeActions(config.actions, executeAction, section.id);
      const actionLookup = new Map(buttonActions.map((a) => [a.id ?? a.label, a]));
      primitiveProps = {
        id: componentId,
        title: config.title,
        layout: config.layout ?? 'row',
        actions: buttonActions,
        onAction: (actionId) => {
          const action = actionLookup.get(actionId);
          if (action) void executeAction(action, {});
        },
      };
      break;
    }
    case 'FileList':
      primitiveProps = {
        id: componentId,
        title: config.title,
        files: Array.isArray(config.files) ? config.files : [],
        onAction: (actionId, selectedRows) => void executeAction({ id: actionId }, { selectedRows }),
      };
      break;
    default:
      primitiveProps = { ...config, id: componentId };
      break;
  }

  if (section.primitive === 'Modal') return <Primitive {...primitiveProps} />;

  return (
    <div className={cn('w-full', className)}>
      {section.primitive === 'PricingCatalog' && config.subscriber_controls === true &&
        config.api_endpoint === '/api/modules/billing_portal/list_plans' && <SubscriptionReview />}
      {section.title && (
        <h2 className="mb-3 text-sm font-black uppercase tracking-widest text-muted-foreground">
          {section.title}
        </h2>
      )}
      <Primitive {...primitiveProps} />
      {(sectionOutcome || errorOutcome) ? (
        <div className="mt-2">
          <ActionOutcome
            outcome={sectionOutcome || errorOutcome}
            onNavigate={onNavigate}
            onOutcome={setSectionOutcome}
            onDismiss={() => {
              setSectionOutcome(null);
              setActionError(null);
              clearWorkflowError?.();
            }}
          />
        </div>
      ) : null}
    </div>
  );
}
