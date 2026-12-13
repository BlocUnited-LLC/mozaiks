import { useEffect, useRef, useState } from 'react';
import { studioFetch } from '../../../../app/admin/pages/studioApi.js';
import brownfieldImage from '../../../../app/brand/assets/brownfield.jpg';
import greenfieldImage from '../../../../app/brand/assets/greenfield.jpg';
import {
  TransitionChoiceCard,
  TransitionChoicePanel,
  useTransitionMotion,
} from '@mozaiks/chat-ui/platform';

const OPTION_VIEW = {
  greenfield_app: {
    label: 'Build Something New',
    description:
      'Start with a fresh concept and let Mozaiks guide it into a build-ready app plan.',
    image: greenfieldImage,
    cta: 'Start Build',
  },
  brownfield_app: {
    label: 'Existing App',
    description:
      'Bring an existing product into Mozaiks for augmentation, workflows, and generated surfaces.',
    image: brownfieldImage,
    cta: 'Start Discovery',
  },
};

const toLabel = (value) =>
  String(value || 'continue')
    .replace(/[_-]+/g, ' ')
    .replace(/\b\w/g, (m) => m.toUpperCase());

const MONETIZATION_SELECTION = {
  intent_id: 'monetization',
  mode: 'auto',
  revenue_model: 'auto',
  allowed_revenue_models: [
    'subscriptions',
    'usage_based',
    'custom',
    'hybrid',
  ],
  surfaces: ['pricing', 'checkout', 'billing', 'usage'],
  source: 'factory_app_transition',
};

function buildResolveContext(monetizationSelected) {
  if (!monetizationSelected) return { monetization_enabled: false, builder_options: {} };
  return {
    monetization_enabled: true,
    builder_options: {
      monetization: {
        enabled: true,
        mode: 'auto',
        revenue_model: 'auto',
      },
      provider_backed_capabilities: [MONETIZATION_SELECTION],
    },
  };
}

export default function AppTypeSelector({ transition, onResolve, overlayTitleId, overlayDescriptionId }) {
  const options = Array.isArray(transition?.options) ? transition.options : [];
  const [monetizationSelected, setMonetizationSelected] = useState(transition?.context?.monetization_enabled === true);
  const [opening, setOpening] = useState(false);
  const [error, setError] = useState(null);
  const [models, setModels] = useState([]);
  const [catalogStatus, setCatalogStatus] = useState('loading');
  const [catalogAttempt, setCatalogAttempt] = useState(0);
  const [refinementModel, setRefinementModel] = useState('');
  const openingRef = useRef(false);
  const registryRef = useRef(transition?.context?.build_registry_id || null);
  const motion = useTransitionMotion();
  const resolveContext = buildResolveContext(monetizationSelected);
  const selectedModel = catalogStatus === 'ready'
    ? models.find(model => model.id === refinementModel)
    : null;
  useEffect(() => {
    const controller = new AbortController();
    studioFetch('/api/studio/refinement/models', { signal: controller.signal })
      .then(response => {
        if (!response.ok) throw new Error('Model catalog unavailable');
        return response.json();
      })
      .then(policy => {
        if (controller.signal.aborted) return;
        if (!Array.isArray(policy?.models) || policy.models.some(model =>
          typeof model?.id !== 'string' || !model.id || typeof model.label !== 'string' || !model.label
        )) throw new Error('Invalid model catalog');
        const available = policy.models;
        setModels(available);
        setRefinementModel(available.some(model => model.id === policy.default)
          ? policy.default : '');
        setCatalogStatus('ready');
      })
      .catch(() => {
        if (!controller.signal.aborted) setCatalogStatus('error');
      });
    return () => controller.abort();
  }, [catalogAttempt]);
  const startJourney = async (optionId) => {
    if (openingRef.current || !selectedModel) return;
    openingRef.current = true;
    setOpening(true);
    setError(null);
    try {
      if (!registryRef.current) {
        const response = await studioFetch('/api/studio/apps', {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({}),
        });
        const result = await response.json();
        if (!response.ok || !result?.app?.build_registry_id) {
          throw new Error(result?.detail || 'Your app workspace could not be created. Please try again.');
        }
        registryRef.current = result.app.build_registry_id;
      }
      await onResolve(optionId, resolveContext, {
        build_registry_id: registryRef.current,
        refinement_model: selectedModel.id,
      });
    } catch (err) {
      setError(err.message || 'Your app could not be opened. Please try again.');
    } finally {
      openingRef.current = false;
      setOpening(false);
    }
  };

  return (
    <TransitionChoicePanel
      eyebrow="Start Here"
      title="Choose Your App Journey"
      subtitle="Start a fresh build or bring an existing app into Mozaiks for augmentation and generation."
      overlayTitleId={overlayTitleId}
      overlayDescriptionId={overlayDescriptionId}
      entered={motion.entered}
      prefersReducedMotion={motion.prefersReducedMotion}
    >
      {/* Own flex line: the inner box is capped at max-w-3xl, so the row itself
          must span 100% or a choice card wraps up beside it. alignSelf keeps the
          panel's align-items:stretch from inflating it to card height. */}
      <div className="w-full" style={{ flexBasis: '100%', alignSelf: 'flex-start' }}>
      <div className="mx-auto flex w-full max-w-3xl items-center justify-between gap-4 rounded-xl border border-border/70 bg-card/80 px-4 py-3 text-left">
        <div>
          <p className="text-sm font-semibold text-foreground">Build with monetization</p>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">
            Include checkout and billing surfaces when this app is generated.
          </p>
        </div>
        <button
          type="button"
          role="switch"
          aria-label="Build with monetization"
          disabled={opening}
          aria-checked={monetizationSelected}
          onClick={() => setMonetizationSelected((value) => !value)}
          className={[
            'relative inline-flex h-8 w-14 shrink-0 items-center rounded-full border transition-colors focus:outline-none focus:ring-2 focus:ring-primary/60 focus:ring-offset-2 focus:ring-offset-background',
            monetizationSelected
              ? 'border-primary bg-primary'
              : 'border-border bg-muted',
          ].join(' ')}
        >
          <span
            className={[
              'inline-block h-6 w-6 rounded-full bg-background shadow transition-transform',
              monetizationSelected ? 'translate-x-6' : 'translate-x-1',
            ].join(' ')}
          />
        </button>
      </div>
      </div>
      {catalogStatus === 'loading' && (
        <p role="status" className="w-full text-sm text-muted-foreground">Loading AI models…</p>
      )}
      {catalogStatus === 'error' && (
        <div className="w-full text-sm">
          <p role="alert">Could not load AI models.</p>
          <button
            type="button"
            className="mt-2 rounded-md border border-border px-3 py-2"
            onClick={() => {
              setCatalogStatus('loading');
              setCatalogAttempt(attempt => attempt + 1);
            }}
          >
            Retry
          </button>
        </div>
      )}
      {catalogStatus === 'ready' && models.length === 0 && (
        <p role="status" className="w-full text-sm text-muted-foreground">
          No AI models are available. Configure an allowed provider to continue.
          {' '}For supported Gemini calls, use a key from an eligible{' '}
          <a className="underline" href="https://aistudio.google.com/projects" target="_blank" rel="noreferrer">
            Google AI Studio Free Tier project
          </a>.
        </p>
      )}
      {selectedModel && models.length === 1 && (
        <p className="w-full text-sm text-foreground">AI model: {selectedModel.label}</p>
      )}
      {catalogStatus === 'ready' && (models.length > 1 || (models.length === 1 && !selectedModel)) && (
        <label className="mx-auto flex w-full max-w-3xl items-center justify-between gap-4 text-sm text-foreground">
          <span>AI model</span>
          <select
            aria-label="AI model"
            className="rounded-md border border-border bg-background px-3 py-2 text-sm text-foreground"
            disabled={opening}
            value={refinementModel}
            onChange={event => setRefinementModel(event.target.value)}
          >
            {!selectedModel && <option value="" disabled>Choose a model</option>}
            {models.map(model => <option key={model.id} value={model.id}>{model.label}</option>)}
          </select>
        </label>
      )}
      {catalogStatus === 'ready' && models.length > 0 && !selectedModel && (
        <p role="status" className="w-full text-sm text-muted-foreground">
          Choose an available AI model to continue.
        </p>
      )}
      {selectedModel?.id === 'gemini' && (
        <p className="w-full text-xs text-muted-foreground">
          Try supported Gemini calls with a Free Tier key. Your free quota depends on the project and model.
          A full build may exceed it. Use a paid project only if you accept the charges.
        </p>
      )}
      {error && <p role="alert" className="w-full text-sm text-destructive">{error}</p>}
      {opening && <p role="status" className="w-full text-sm text-muted-foreground">Opening your app workspace…</p>}
      {options.map((option, index) => {
            const meta = OPTION_VIEW[option.id] || {
              label: toLabel(option.id),
              description: '',
              image: null,
              cta: 'Continue',
            };
            return (
              <TransitionChoiceCard
                key={option.id}
                optionId={option.id}
                label={meta.label}
                description={meta.description}
                image={meta.image}
                cta={meta.cta || 'Continue'}
                badge={meta.badge || ''}
                helperText={meta.helperText || ''}
                disabled={opening || !selectedModel || meta.disabled === true}
                onResolve={startJourney}
                entered={motion.entered}
                prefersReducedMotion={motion.prefersReducedMotion}
                delayMs={120 + index * 80}
              />
            );
          })}
    </TransitionChoicePanel>
  );
}
