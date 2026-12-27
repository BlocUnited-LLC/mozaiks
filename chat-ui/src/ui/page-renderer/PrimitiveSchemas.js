/**
 * PrimitiveSchemas — JSON Schema definitions for every registered AppPageSection primitive.
 *
 * These schemas are the single source of truth for:
 *   1. Runtime dev-mode validation in SectionRenderer (warns on invalid config)
 *   2. Agent guidance injected by ui_primitives.py into AppPlanAgent / AppSchemaAgent
 *   3. companion primitive_schemas.json (generated from this file for Python consumption)
 *
 * Ownership rule: this file owns config field definitions. PrimitiveRegistry.js owns
 * component bindings. Neither owns layout or spacing — the page container and PageFrame
 * own those.
 *
 * When adding a new primitive:
 *   1. Add its schema here
 *   2. Add it to PrimitiveRegistry.js (Component + schema reference)
 *   3. Regenerate primitive_schemas.json (run: node scripts/export-primitive-schemas.js)
 */

/** The page action shape; SHARED_DEFINITIONS.action refers to this object. */
const SHARED_ACTION = {
  type: 'object',
  required: ['label', 'action_type'],
  properties: {
    id:                 { type: 'string' },
    label:              { type: 'string' },
    variant:            { type: 'string', enum: ['primary', 'secondary', 'ghost', 'destructive'] },
    action_type:        { type: 'string', enum: ['navigate', 'event', 'workflow', 'submit', 'delete'] },
    href:               { type: 'string', description: 'navigate: an app route. submit/delete: one fixed /api/modules/{module_id}/{action_id}. Not carried by event or workflow actions.' },
    event_type:         { type: 'string', description: 'event actions only: the ui.* reaction to emit.' },
    modal_id:           { type: 'string', description: 'event actions targeting ui.modal.open/close: the id of a Modal declared on this page.' },
    workflow_id:        { type: 'string', description: 'workflow actions only: the runtime workflow registry id.' },
    journey_id:         { type: 'string', pattern: '^[A-Za-z0-9_-]{1,128}$', description: 'workflow actions only: an existing workflow_sequence id containing workflow_id.' },
    context_variables:  { type: 'object', description: 'workflow actions only.' },
    payload:            { type: 'object' },
    requires_selection: { type: 'boolean', default: false },
    closes_modal:       { type: 'boolean', default: true },
  },
  allOf: [{
    if: { required: ['journey_id'] },
    then: { properties: { action_type: { const: 'workflow' } } },
  }],
};

/**
 * Pricing tab copy: the same shapes on a PricingCatalog section (every tab) and on
 * a pricing group (one tab), matching subscriptions.yaml pricing_catalog groups.
 */
const PRICING_ENTRY_LINE = {
  type: 'object',
  required: ['text'],
  properties: {
    text:   { type: 'string' },
    action: {
      type: 'object',
      required: ['label', 'href'],
      properties: {
        label: { type: 'string' },
        href:  { type: 'string', description: 'An app path starting with a single /, such as /signup.' },
      },
    },
  },
  description: 'One line under the cards, e.g. a free entry point, with an optional in-app link.',
};
const PRICING_STRIP = { type: 'array', maxItems: 4, items: { type: 'string' }, description: 'Short, true assurances shown as one line under the cards, e.g. "Cancel anytime".' };
const PRICING_FAQ = {
  type: 'array',
  maxItems: 12,
  items: {
    type: 'object',
    required: ['question', 'answer'],
    properties: { question: { type: 'string' }, answer: { type: 'string' } },
  },
};
const PRICING_COMPARE = {
  type: 'object',
  required: ['rows'],
  properties: {
    title:   { type: 'string' },
    columns: { type: 'array', items: { type: 'string' }, description: 'plan_ids in column order; defaults to the visible plans of the tab.' },
    rows: {
      type: 'array',
      minItems: 1,
      items: {
        type: 'object',
        required: ['label', 'values'],
        properties: {
          label:  { type: 'string' },
          note:   { type: 'string' },
          values: { type: 'object', description: 'plan_id -> true (included), false (not included) or short text.' },
        },
      },
    },
  },
  description: 'A "compare all features" table; only list what plans really grant.',
};

/** Shared definitions referenced by multiple primitive schemas. */
const SHARED_DEFINITIONS = {
  action: SHARED_ACTION,
  columnObject: {
    type: 'object',
    required: ['key'],
    properties: {
      key:      { type: 'string' },
      label:    { type: 'string' },
      type:     { type: 'string', enum: ['text', 'number', 'date', 'badge', 'status', 'actions'] },
      sortable: { type: 'boolean' },
      width:    { type: 'string' },
    },
  },
  formField: {
    type: 'object',
    required: ['name', 'label', 'type'],
    properties: {
      name:          { type: 'string' },
      label:         { type: 'string' },
      type:          { type: 'string', enum: ['text', 'email', 'password', 'number', 'textarea', 'select', 'checkbox'] },
      required:      { type: 'boolean' },
      placeholder:   { type: 'string' },
      default_value: {
        type: ['string', 'number', 'boolean', 'null'],
        description: 'Literal per-field default; a non-null selected_row field takes precedence. No expressions or nested values.',
      },
      options: {
        type: 'array',
        items: { type: 'object', required: ['value', 'label'], properties: { value: {}, label: { type: 'string' } } },
      },
    },
  },
  childSection: {
    type: 'object',
    required: ['primitive'],
    properties: {
      id:        { type: 'string' },
      primitive: { type: 'string' },
      title:     { type: 'string' },
      config:    { type: 'object' },
    },
  },
  timelineItem: {
    type: 'object',
    required: ['label', 'status'],
    properties: {
      label:       { type: 'string' },
      status:      { type: 'string', enum: ['done', 'active', 'pending', 'error'] },
      description: { type: 'string' },
      timestamp:   { type: 'string' },
    },
  },
  stageItem: {
    type: 'object',
    required: ['label', 'status'],
    properties: {
      label:       { type: 'string' },
      status:      { type: 'string', enum: ['done', 'active', 'pending', 'error'] },
      description: { type: 'string' },
    },
  },
  fileItem: {
    type: 'object',
    required: ['name'],
    properties: {
      name:   { type: 'string' },
      type:   { type: 'string' },
      size:   { type: 'string' },
      url:    { type: 'string' },
      status: { type: 'string', enum: ['ready', 'generating', 'error'] },
    },
  },
  tableFilter: {
    type: 'object',
    required: ['label', 'value'],
    properties: {
      label:        { type: 'string' },
      value:        { type: 'string' },
      field:        { type: 'string' },
      match_values: { type: 'array', items: { type: 'string' } },
    },
  },
  summaryItem: {
    type: 'object',
    required: ['label', 'value'],
    properties: {
      id:     { type: 'string' },
      label:  { type: 'string' },
      value:  {},
      detail: { type: 'string' },
    },
  },
  segment: {
    type: 'object',
    required: ['label', 'value'],
    properties: {
      id:    { type: 'string' },
      label: { type: 'string' },
      value: { type: 'number' },
      tone:  { type: 'string', enum: ['default', 'primary', 'success', 'warning', 'destructive'] },
    },
  },
  pricingCatalogGroup: {
    type: 'object',
    required: ['group_id', 'label'],
    properties: {
      group_id:          { type: 'string' },
      label:             { type: 'string' },
      description:       { type: 'string' },
      kind:              { type: 'string', enum: ['subscription', 'service', 'add_on', 'mixed'] },
      plan_ids:          { type: 'array', items: { type: 'string' }, description: 'Plans on this tab. Empty or missing means every plan, unless kind is add_on or show_plans is false.' },
      capability_groups: { type: 'array', items: { type: 'string' } },
      add_on_ids:        { type: 'array', items: { type: 'string' } },
      show_plans:        { type: 'boolean', default: true, description: 'false: no plan cards on this tab (only its add-ons and copy); plan_ids must then be empty.' },
      entry_line:        PRICING_ENTRY_LINE,
      strip:             PRICING_STRIP,
      faq:               PRICING_FAQ,
      compare:           PRICING_COMPARE,
    },
  },
  pricingCatalogPlan: {
    type: 'object',
    required: ['plan_id', 'label'],
    properties: {
      plan_id:       { type: 'string' },
      label:         { type: 'string' },
      description:   { type: 'string' },
      price_display: { type: 'string' },
      cta_label:     { type: 'string' },
      highlights:    { type: 'array', items: { type: 'string' } },
      managed_ai:    { type: 'object' },
      usage_limits:  { type: 'array', items: { type: 'object' } },
      pricing:       { type: 'object' },
      is_default:    { type: 'boolean' },
    },
  },
  pricingCatalogAddOn: {
    type: 'object',
    required: ['label'],
    properties: {
      id:            { type: 'string' },
      add_on_id:     { type: 'string' },
      label:         { type: 'string' },
      description:   { type: 'string' },
      price_display: { type: 'string' },
      price:         { type: 'object' },
      cta_label:     { type: 'string' },
      highlights:    { type: 'array', items: { type: 'string' } },
    },
  },
};

/** Per-primitive config schemas. Keys match PrimitiveRegistry names exactly. */
export const PRIMITIVE_SCHEMAS = {
  PageHeader: {
    type: 'object',
    required: ['title'],
    properties: {
      title:      { type: 'string' },
      subtitle:   { type: 'string' },
      actions:    { type: 'array', items: SHARED_DEFINITIONS.action },
      title_font: { type: 'string', enum: ['body', 'heading'] },
    },
  },

  ResourceTable: {
    type: 'object',
    required: ['columns'],
    properties: {
      columns: {
        type: 'array',
        minItems: 1,
        items: { oneOf: [{ type: 'string' }, SHARED_DEFINITIONS.columnObject] },
      },
      api_endpoint:       { type: 'string' },
      data:               { type: 'array' },
      data_key:           { type: 'string' },
      selection:          { type: 'string', enum: ['none', 'single', 'multi'], default: 'none' },
      search:             { type: 'boolean', default: true },
      search_placeholder: { type: 'string' },
      pagination_mode:    { type: 'string', enum: ['client'], default: 'client', description: 'Server paging is not supported here. Use DataTable for paged endpoints; resource filters/sorts are not server query inputs.' },
      search_keys:        { type: 'array', items: { type: 'string' }, description: 'Row keys searched within loaded rows only. Omitted/null uses all column keys; [] searches no fields. Set explicit keys to exclude other columns, such as notes. Does not fetch server rows.' },
      filters:            { type: 'array', items: SHARED_DEFINITIONS.tableFilter },
      default_sort:       { type: 'string' },
      actions:            { type: 'array', items: SHARED_DEFINITIONS.action },
      empty: {
        type: 'object',
        properties: {
          title:         { type: 'string' },
          message:       { type: 'string' },
          error_title:   { type: 'string' },
          error_message: { type: 'string' },
          retry_label:   { type: 'string' },
          action:        SHARED_DEFINITIONS.action,
        },
      },
    },
  },

  SummaryStrip: {
    type: 'object',
    required: ['items'],
    properties: {
      api_endpoint: { type: 'string', description: 'Endpoint returning live summary values selected by value_key.' },
      items: { type: 'array', minItems: 1, maxItems: 4, items: SHARED_DEFINITIONS.summaryItem },
    },
  },

  PricingCatalog: {
    type: 'object',
    properties: {
      subscriber_controls: { type: 'boolean', description: 'Show authenticated renewal decisions in the billing_portal catalog.' },
      title:               { type: 'string' },
      subtitle:            { type: 'string' },
      api_endpoint:        { type: 'string', description: 'Optional endpoint returning plans, pricing_catalog, and add-on data.' },
      plans_key:           { type: 'string', description: 'Path to plan array in endpoint response.' },
      groups_key:          { type: 'string', description: 'Path to pricing group array in endpoint response.' },
      add_ons_key:         { type: 'string', description: 'Path to add-on array in endpoint response.' },
      default_group_id:    { type: 'string' },
      default_group_key:   { type: 'string', description: 'Path to default group id in endpoint response.' },
      current_plan_key:    { type: 'string', description: 'Path to current plan id in endpoint response.' },
      highlighted_plan_id: { type: 'string' },
      plan_action_label:   { type: 'string' },
      add_on_action_label: { type: 'string' },
      plans:               { type: 'array', items: SHARED_DEFINITIONS.pricingCatalogPlan },
      groups:              { type: 'array', items: SHARED_DEFINITIONS.pricingCatalogGroup },
      add_ons:             { type: 'array', items: SHARED_DEFINITIONS.pricingCatalogAddOn },
      plan_action:         { ...SHARED_DEFINITIONS.action, description: 'Runs on the button of a card with that plan as selected_row. A submit to the checkout action of the installed billing adapter (billing_portal.start_subscription_checkout) starts checkout and shows its result under the card.' },
      add_on_action:       SHARED_DEFINITIONS.action,
      entry_line:          PRICING_ENTRY_LINE,
      strip:               PRICING_STRIP,
      faq:                 PRICING_FAQ,
      compare:             PRICING_COMPARE,
    },
  },

  InlineEmptyState: {
    type: 'object',
    required: ['title'],
    properties: {
      title:       { type: 'string' },
      description: { type: 'string' },
      action:      SHARED_DEFINITIONS.action,
    },
  },

  LoadingState: {
    type: 'object',
    properties: {
      label: { type: 'string' },
    },
  },

  ErrorState: {
    type: 'object',
    required: ['message'],
    properties: {
      title:   { type: 'string' },
      message: { type: 'string' },
      action:  SHARED_DEFINITIONS.action,
    },
  },

  Panel: {
    type: 'object',
    properties: {
      title:    { type: 'string' },
      eyebrow:  { type: 'string' },
      subtitle: { type: 'string' },
    },
  },

  SurfaceCard: {
    type: 'object',
    properties: {
      title:    { type: 'string' },
      eyebrow:  { type: 'string' },
      subtitle: { type: 'string' },
      accent:   { type: 'boolean' },
    },
  },

  StatusPill: {
    type: 'object',
    required: ['label'],
    properties: {
      label: { type: 'string' },
      tone:  { type: 'string', enum: ['default', 'muted', 'info', 'primary', 'success', 'warning', 'destructive'] },
      size:  { type: 'string', enum: ['sm', 'md'] },
      dot:   { type: 'boolean' },
    },
  },

  Metric: {
    type: 'object',
    required: ['label'],
    properties: {
      api_endpoint: { type: 'string' },
      label:         { type: 'string' },
      value:         {},
      value_key:     { type: 'string' },
      detail:        { type: 'string' },
      detail_key:    { type: 'string' },
      trend:         {},
      trend_key:     { type: 'string' },
      format:        { type: 'string', enum: ['number', 'currency', 'percent'] },
      detail_format: { type: 'string', enum: ['number', 'currency', 'percent'] },
      trend_format:  { type: 'string', enum: ['number', 'currency', 'percent'] },
      trend_label:   { type: 'string' },
    },
  },

  SegmentedBar: {
    type: 'object',
    required: ['segments'],
    properties: {
      segments: { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.segment },
    },
  },

  DataTable: {
    type: 'object',
    required: ['columns'],
    properties: {
      columns: {
        type: 'array',
        minItems: 1,
        items: { oneOf: [{ type: 'string' }, SHARED_DEFINITIONS.columnObject] },
        description: 'Column definitions. Each entry is a string key or a column config object.',
      },
      api_endpoint: { type: 'string', description: 'Backend endpoint to fetch rows from.' },
      data:         { type: 'array', description: 'Static row data (alternative to api_endpoint).' },
      data_key:     { type: 'string', description: 'Response path containing rows. Required in server mode.' },
      selection:    { type: 'string', enum: ['none', 'single', 'multi'], default: 'none' },
      pagination:   { type: 'boolean', default: true },
      pagination_mode: { type: 'string', enum: ['client', 'server'], default: 'client', description: 'Select server for paged list endpoints. Requires pagination=true, an explicit module api_endpoint, data_key, total_key, and page_size (1-100). Sends canonical page/page_size/search GET inputs; server owns literal search, stable order and total. No local filtering/slicing or interactive sorting in server mode.' },
      total_key:    { type: 'string', description: 'Required in server mode: response path containing a nonnegative integer count of all matching owned rows before pagination. Omit in client mode; never infer it from page length.' },
      page_size:    { type: 'integer', minimum: 1, default: 20, description: 'Positive integer. Explicit 1-100 is required for server mode.' },
      search:       { type: 'boolean', default: true },
      search_keys:  { type: 'array', items: { type: 'string' }, description: 'Client mode row keys searched within loaded rows only. Omitted/null uses all column keys; [] searches no fields. Server mode does not apply these keys or send them: the module must implement the requested literal search fields across its full owned dataset.' },
      actions:      { type: 'array', items: SHARED_DEFINITIONS.action },
      empty: {
        type: 'object',
        properties: {
          title:   { type: 'string' },
          message: { type: 'string' },
          action:  SHARED_DEFINITIONS.action,
        },
      },
    },
  },

  Form: {
    type: 'object',
    required: ['fields'],
    properties: {
      initial_values_key: { type: 'string', enum: ['selected_row'], description: 'Prefill editable fields from the record passed to the containing modal.' },
      fields:        { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.formField, description: 'Declare requested create-form defaults with fields[].default_value: string, number, boolean, or null. Non-null selected_row values override defaults, including false, 0, and empty strings. Null/omitted defaults use the primitive empty value. No top-level defaults, expressions, objects, or arrays.' },
      layout:        { type: 'string', enum: ['vertical', 'horizontal', 'grid'], default: 'vertical' },
      columns:       { type: 'integer', minimum: 1, default: 2 },
      submit_label:  { type: 'string', default: 'Submit' },
      submit_action: SHARED_DEFINITIONS.action,
      cancel_action: SHARED_DEFINITIONS.action,
      cancel_label:  { type: 'string', default: 'Cancel' },
      disabled:      { type: 'boolean', default: false },
    },
  },

  Grid: {
    type: 'object',
    required: ['columns', 'children'],
    properties: {
      columns:      { type: 'integer', minimum: 1, maximum: 6, description: 'Number of grid columns.' },
      gap:          { type: 'string', enum: ['sm', 'md', 'lg', '1', '2', '3', '4', '6', '8'], default: '4' },
      api_endpoint: { type: 'string', description: 'Optional shared data endpoint for child primitive binding.' },
      children:     { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.childSection },
    },
  },

  Button: {
    type: 'object',
    required: ['label'],
    properties: {
      label:    { type: 'string' },
      variant:  { type: 'string', enum: ['primary', 'secondary', 'ghost', 'destructive'], default: 'primary' },
      size:     { type: 'string', enum: ['sm', 'default', 'lg'], default: 'default' },
      icon:     { type: 'string' },
      disabled: { type: 'boolean', default: false },
      action:   SHARED_DEFINITIONS.action,
    },
  },

  Modal: {
    type: 'object',
    properties: {
      title:       { type: 'string' },
      description: { type: 'string' },
      size:        { type: 'string', enum: ['small', 'medium', 'large', 'full'], default: 'medium' },
      actions:     { type: 'array', items: SHARED_DEFINITIONS.action },
      children:    { type: 'array', items: SHARED_DEFINITIONS.childSection },
    },
  },

  Alert: {
    type: 'object',
    required: ['message'],
    properties: {
      title:       { type: 'string' },
      message:     { type: 'string' },
      variant:     { type: 'string', enum: ['default', 'info', 'success', 'warning', 'destructive'], default: 'default' },
      dismissible: { type: 'boolean', default: false },
    },
  },

  Image: {
    type: 'object',
    required: ['asset_id'],
    properties: {
      asset_id: { type: 'string' },
      alt:      { type: 'string' },
      caption:  { type: 'string' },
      variant:  { type: 'string', enum: ['inline', 'banner'], default: 'inline' },
    },
  },

  Skeleton: {
    type: 'object',
    properties: {
      rows:   { type: 'integer', minimum: 1 },
      height: { type: 'string' },
    },
  },

  Empty: {
    type: 'object',
    properties: {
      title:   { type: 'string' },
      message: { type: 'string' },
      action:  SHARED_DEFINITIONS.action,
      icon:    { type: 'string' },
    },
  },

  Timeline: {
    type: 'object',
    required: ['items'],
    properties: {
      title: { type: 'string' },
      items: { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.timelineItem },
    },
  },

  CodeBlock: {
    type: 'object',
    required: ['code'],
    properties: {
      title:    { type: 'string' },
      code:     { type: 'string' },
      language: { type: 'string' },
      filename: { type: 'string' },
    },
  },

  ProgressTracker: {
    type: 'object',
    required: ['stages'],
    properties: {
      title:  { type: 'string' },
      stages: { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.stageItem },
    },
  },

  AlertBanner: {
    type: 'object',
    required: ['message'],
    properties: {
      title:       { type: 'string' },
      message:     { type: 'string' },
      variant:     { type: 'string', enum: ['info', 'success', 'warning', 'destructive'] },
      dismissible: { type: 'boolean' },
      actions:     { type: 'array', items: SHARED_DEFINITIONS.action },
    },
  },

  ActionButton: {
    type: 'object',
    required: ['actions'],
    properties: {
      title:   { type: 'string' },
      layout:  { type: 'string', enum: ['row', 'column'], default: 'row' },
      actions: {
        type: 'array',
        minItems: 1,
        items: {
          type: 'object',
          required: ['label'],
          properties: {
            id:      { type: 'string' },
            label:   { type: 'string' },
            variant: { type: 'string' },
            action:  SHARED_DEFINITIONS.action,
          },
        },
      },
    },
  },

  FileList: {
    type: 'object',
    required: ['files'],
    properties: {
      title: { type: 'string' },
      files: { type: 'array', minItems: 1, items: SHARED_DEFINITIONS.fileItem },
    },
  },
};
