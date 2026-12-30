/**
 * @mozaiks/chat-ui/ui — web UI primitives layer
 *
 * Web-safe presentational primitives for Studio, app pages, and custom routes.
 */

export {
  ActionButton,
  Alert,
  AlertBanner,
  AnalyticsSummaryStrip,
  Button,
  ChatInput,
  ChatMessageBubble,
  ChatThread,
  CodeBlock,
  CollectionToolbar,
  DataTable,
  emitAppEvent,
  Empty,
  ErrorState,
  ContentRail,
  FileList,
  FocusTrap,
  Form,
  Grid,
  Image,
  ArtifactLoadingState,
  IconButton,
  InlineEmptyState,
  InsightList,
  LinkButton,
  LoadingState,
  Metric,
  MetricBridge,
  MetricSummaryStrip,
  Modal,
  PageHeader,
  Panel,
  PerformanceTileGrid,
  ProgressTracker,
  ResourceList,
  ResourceTable,
  SegmentedBar,
  SegmentedControl,
  SlideOver,
  Skeleton,
  SkipLink,
  StageFunnel,
  StatusPill,
  SummaryStrip,
  SurfaceCard,
  Timeline,
  UsageTrendPanel,
  VisuallyHidden,
} from './primitives/index.js';

export { default as OnboardingTour } from './components/OnboardingTour.jsx';
export { parseOnboardingConfigSource } from './lib/onboardingConfig.js';

export { useMentionComposer, withMentionRows } from './components/MentionComposer.jsx';
export { InAppFeedback } from './components/InAppFeedback.jsx';
export { CustomerPlansEditor } from './components/CustomerPlansEditor.jsx';
export { installSubscriptionUpgrade, subscriptionAdapter } from './components/SubscriptionUpgrade.jsx';
export { billingPortalUpgrade } from './lib/subscriptionUpgrade.js';
export { PricingCatalog } from './primitives/PricingCatalog.jsx';
export { ActionOutcome, OUTCOME_KINDS, isOutcome } from './primitives/ActionOutcome.jsx';
export { CheckoutPanel, redirectCheckout, safeCheckoutUrl } from './primitives/CheckoutPanel.jsx';
export { default as SubscriptionProfileTab, resolveProfileBilling } from '../components/profile/SubscriptionProfileTab.jsx';
