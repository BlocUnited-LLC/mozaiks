import { useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import { PageHeader } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import { Panel, StudioErrorState, StudioInlineEmptyState, StudioLoadingState } from '../../ui/components/StudioShared.jsx'
import SettingsRefinement, { SettingsResume } from './SettingsRefinement.jsx'
import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'

const text = value => typeof value === 'string' ? value.trim() : ''
const hexColor = value => /^#(?:[\da-f]{3,4}|[\da-f]{6}|[\da-f]{8})$/i.test(text(value)) ? text(value) : ''
const fontName = value => /^[\p{L}\p{N} _-]{1,96}$/u.test(text(value)) ? text(value) : ''

function BrandPreview({ branding }) {
  const { assets, colors, identity, theme, fonts } = branding.theme || {}
  const name = text(identity?.app_name) || text(identity?.name) || text(theme?.branding?.app_name)
  const fields = Object.entries({
    'App name': name, Tagline: text(identity?.tagline),
    Appearance: text(theme?.appearance), Style: text(theme?.variant), Density: text(theme?.density),
  }).filter(([, value]) => value)
  const palette = [
    ['Primary color', 'primary'], ['Secondary color', 'secondary'], ['Accent', 'accent'],
    ['Success', 'success'], ['Warning', 'warning'], ['Error', 'error'],
  ].map(([label, role]) => {
    const color = hexColor(colors?.[role]?.main) || hexColor(colors?.[role]) || hexColor(theme?.[role])
    const token = text(theme?.[role])
    if (!color && /^[a-z][a-z0-9-]{0,47}$/i.test(token)) fields.push([label, token])
    return [label, color]
  })
  palette.push(
    ['Background', hexColor(colors?.background?.base)], ['Surface', hexColor(colors?.background?.surface)],
    ['Border', hexColor(colors?.border?.subtle)], ['Text', hexColor(colors?.text?.primary)],
    ['Secondary text', hexColor(colors?.text?.secondary)], ['On accent', hexColor(colors?.text?.onAccent)],
  )
  const swatches = palette.filter(([, value]) => value)
  const typography = [
    ['Heading', fontName(fonts?.heading?.family) || fontName(theme?.font_heading)],
    ['Body', fontName(fonts?.body?.family) || fontName(theme?.font)],
    ['Logo', fontName(fonts?.logo?.family)],
  ].filter(([, value]) => value)
  const images = Object.entries({
    logo: 'Logo', wordmark: 'Wordmark', favicon: 'App icon', banner: 'Banner', chatbackgroundImage: 'Chat background',
  }).map(([role, label]) => [label, text(branding.preview_images?.[role])])
    .filter(([, src]) => /^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]+=*$/.test(src))
  const missingLogo = (text(assets?.logo) || text(theme?.branding?.logo_url)) && !images.some(([label]) => label === 'Logo')
  if (!(fields.length || swatches.length || typography.length || images.length || missingLogo)) {
    return <StudioInlineEmptyState title="Branding details unavailable" description="No supported colors, fonts or images were saved for this app." />
  }
  return <div className="space-y-4">
    {Boolean(fields.length || images.length || missingLogo) && <Panel title="Brand identity">
      <div className="flex flex-wrap items-start gap-5">
        {images.map(([label, src]) => <figure key={label} className="min-w-0">
          <img src={src} alt={label} className="h-24 max-w-full rounded-lg border border-border/60 object-contain p-2" />
          <figcaption className="mt-1 text-sm text-muted-foreground">{label}</figcaption>
        </figure>)}
        {fields.length > 0 && <dl className="grid min-w-0 grow basis-64 gap-3 sm:grid-cols-2">
          {fields.map(([label, value]) => <div key={label} className="min-w-0 break-words">
            <dt className="text-sm text-muted-foreground">{label}</dt><dd>{value}</dd>
          </div>)}
        </dl>}
      </div>
      {missingLogo && <p className="mt-2 text-sm text-muted-foreground">Logo preview unavailable. The preview supports embedded or bundled PNG, JPEG and WebP images.</p>}
    </Panel>}
    {swatches.length > 0 && <Panel title="Colors">
      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3 xl:grid-cols-6">
        {swatches.map(([label, color]) => <div key={label}>
          <dt className="text-sm text-muted-foreground">
            <span aria-hidden="true" className="mb-2 block h-12 rounded-lg border border-border/60" style={{ backgroundColor: color }} />
            {label}
          </dt>
          <dd className="font-mono text-sm">{color}</dd>
        </div>)}
      </dl>
    </Panel>}
    {typography.length > 0 && <Panel title="Typography" subtitle="Font samples use the fonts available on this device.">
      <dl className="grid gap-4 sm:grid-cols-3">
        {typography.map(([role, family]) => <div key={role} className="min-w-0 break-words">
          <dt className="text-sm text-muted-foreground">{role}</dt>
          <dd><span aria-hidden="true" className="block text-2xl" style={{ fontFamily: family }}>Aa 123</span><span>{family}</span></dd>
        </div>)}
      </dl>
    </Panel>}
  </div>
}

function SelectedAppBranding({ appId }) {
  const [branding, setBranding] = useState(null)
  const [error, setError] = useState(null)
  const [revision, setRevision] = useState(0)
  useEffect(() => {
    const controller = new AbortController()
    setBranding(null); setError(null)
    async function load() {
      const response = await studioFetch('/api/studio/apps/' + encodeURIComponent(appId) + '/branding', { signal: controller.signal })
      if (!response.ok) throw new Error('Branding for this app is unavailable to this account.')
      const body = await response.json()
      if (body.dashboard_app_id !== appId) throw new Error('The branding response does not match this app.')
      if (!controller.signal.aborted) setBranding(body)
    }
    load().catch(err => { if (!controller.signal.aborted) setError(err.message) })
    return () => controller.abort()
  }, [appId, revision])
  if (error) return <StudioErrorState title="Branding unavailable" message={error} />
  if (!branding) return <StudioLoadingState label="Loading app branding." />
  const captured = branding.status === 'no_build' && branding.theme && !branding.resume
  return <div className="space-y-6">
    <PageHeader title="Branding" subtitle={'Branding for ' + branding.app_name + '.'} />
    <SettingsResume resume={branding.resume} appId={appId} onReturned={() => setRevision(value => value + 1)} />
    {branding.status === 'configured' ? <>
      <BrandPreview branding={branding} />
      {branding.settings_refinement_unavailable && <p role="status" className="text-sm text-muted-foreground">{branding.settings_refinement_unavailable}</p>}
      <SettingsRefinement descriptor={branding.settings_refinement} appId={appId} />
    </> : captured ? <>
      <p role="status" className="text-sm text-muted-foreground">Saved Look &amp; feel preview. You can edit branding after the first build passes validation.</p>
      <BrandPreview branding={branding} />
    </> : !branding.resume && (branding.status === 'no_build'
      ? <StudioInlineEmptyState title="No branding saved yet" description="Save your Look &amp; feel to preview your app’s colors, typography and logo here." />
      : <StudioInlineEmptyState title="No editable Factory build" description="Branding edits become available when this app has a validated saved Factory build." />)}
  </div>
}

export default function AppBrandingPage() {
  const { appId } = useParams()
  const sessionKey = useStudioSessionKey()
  return <WorkspaceLayout><SelectedAppBranding key={JSON.stringify([appId, sessionKey])} appId={appId} /></WorkspaceLayout>
}
