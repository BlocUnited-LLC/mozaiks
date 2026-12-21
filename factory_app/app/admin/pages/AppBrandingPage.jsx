import { ArrowRight, BatteryFull, Signal, Wifi } from 'lucide-react'
import { useEffect, useState } from 'react'
import { useParams } from 'react-router-dom'
import { PageHeader } from '@mozaiks/chat-ui/ui'
import { WorkspaceLayout } from '@mozaiks/chat-ui/workspace'
import { LinkButton, Panel, StudioErrorState, StudioInlineEmptyState, StudioLoadingState } from '../../ui/components/StudioShared.jsx'
import SettingsRefinement, { SettingsResume } from './SettingsRefinement.jsx'
import { studioFetch } from './studioApi.js'
import { useStudioSessionKey } from './useStudioSessionKey.js'
import { getAppInitials } from './AppOverviewFrame.jsx'

const text = value => typeof value === 'string' ? value.trim() : ''
const hexColor = value => /^#(?:[\da-f]{3,4}|[\da-f]{6}|[\da-f]{8})$/i.test(text(value)) ? text(value) : ''
const fontName = value => /^[\p{L}\p{N} _-]{1,96}$/u.test(text(value)) ? text(value) : ''

// Only locally available fonts are used. Keep the saved family scoped to its specimen.
const specimen = family => family ? { '--font-sans': `"${family}", system-ui, sans-serif` } : undefined

// Show transparency in the swatches. Use solid tints behind the preview's text.
const solid = hex => hex?.slice(0, hex.length <= 5 ? 4 : 7)

function foreground(hex) {
  if (!hex) return 'var(--color-primary-foreground)'
  const rgb = hex.length === 4 ? Array.from(hex.slice(1), c => c + c) : hex.slice(1).match(/../g)
  const [red, green, blue] = rgb.map(channel => Number.parseInt(channel, 16) / 255)
    .map(value => value <= 0.04045 ? value / 12.92 : ((value + 0.055) / 1.055) ** 2.4)
  return red * 0.2126 + green * 0.7152 + blue * 0.0722 > 0.179 ? 'black' : 'white'
}

function BrandMark({ name, image, primary, label = '', onError }) {
  if (image) return <img src={image} alt={label} onError={onError} className="h-full w-full rounded-[inherit] object-contain" />
  const initials = getAppInitials(name)
  const tint = primary || 'var(--color-primary)'
  return <span aria-hidden="true"
    className="grid h-full w-full place-items-center rounded-[inherit] text-2xl font-extrabold tracking-tighter shadow-inner"
    style={{ background: `linear-gradient(145deg, color-mix(in srgb, ${tint}, white 16%), ${tint} 65%)`, color: foreground(primary) }}>
    {initials}
  </span>
}

function WelcomeScreen({ name, logo, primary, accent, background, light, heading, body }) {
  const tint = primary || 'var(--color-primary)'
  return (
    <figure className="relative isolate flex min-w-0 flex-col items-center justify-center gap-5 overflow-hidden rounded-3xl border border-border/60 bg-card px-3 py-6">
      <div aria-hidden="true" className="absolute inset-0 -z-10"
        style={{ background: `radial-gradient(ellipse at 30% 30%, color-mix(in srgb, ${tint} 35%, transparent), transparent 68%), radial-gradient(ellipse at 80% 80%, color-mix(in srgb, ${accent} 20%, transparent), transparent 70%)` }} />
      <div aria-hidden="true" className="absolute inset-0 -z-10 opacity-10"
        style={{ backgroundImage: 'radial-gradient(currentColor 1px, transparent 1px)', backgroundSize: '18px 18px' }} />
      <div role="img" aria-label={'Illustrative welcome screen for ' + name}
        className="relative aspect-[1/2] min-h-[23rem] w-full max-w-[13rem] rounded-[2rem] bg-linear-to-br from-foreground/80 via-muted-foreground/50 to-foreground/70 p-[2px] shadow-2xl">
        <div className="h-full rounded-[1.9rem] bg-black p-[5px]">
          <div className="relative flex h-full flex-col overflow-hidden rounded-[1.62rem] px-4 pb-4 font-sans"
            style={{ ...specimen(body), colorScheme: light ? 'light' : 'dark',
              backgroundColor: background || 'Canvas', color: background ? foreground(background) : 'CanvasText' }}>
            <div className="relative flex h-8 shrink-0 items-center justify-between px-0.5 text-[9px] font-bold">
              <span>9:41</span>
              <span className="absolute left-1/2 h-4 w-14 -translate-x-1/2 rounded-full bg-black" />
              <span className="flex items-center gap-0.5"><Signal size={10} /><Wifi size={10} /><BatteryFull size={13} /></span>
            </div>
            <div className="relative isolate grid min-h-0 flex-1 place-items-center">
              <div className="absolute -inset-10 -z-10"
                style={{ background: `radial-gradient(circle closest-side, color-mix(in srgb, ${accent} 30%, transparent), transparent)` }} />
              {[98, 138, 180].map((size, index) => <div key={size} className="absolute rounded-full border"
                style={{ width: size, height: size, borderColor: accent, opacity: 0.36 - index * 0.11 }} />)}
              <span className="relative h-[4.25rem] w-[4.25rem] rounded-[1.15rem]">
                <BrandMark name={name} image={logo} primary={primary} />
              </span>
            </div>
            <div className="relative text-center">
              <div className="text-[10px] font-medium opacity-70">Welcome to</div>
              <div className="mt-1 line-clamp-3 text-[19px] font-sans font-bold leading-tight tracking-tight [overflow-wrap:anywhere]"
                style={specimen(heading)}>{name}</div>
              <div className="mt-6 flex items-center justify-center gap-1 rounded-full py-2.5 text-[11px] font-bold"
                style={{ backgroundColor: tint, color: foreground(primary) }}>
                Get started <ArrowRight size={13} />
              </div>
              <div className="mt-3 text-[10px] font-medium opacity-80">Sign in</div>
            </div>
            <div className="mx-auto mt-5 h-[3px] w-16 shrink-0 rounded-full bg-current opacity-80" />
          </div>
        </div>
      </div>
      <figcaption className="relative text-center text-xs font-medium">Illustrative mobile preview</figcaption>
    </figure>
  )
}

function BrandPreview({ branding }) {
  const [failedImages, setFailedImages] = useState({})
  const failed = label => setFailedImages(current => ({ ...current, [label]: true }))
  const { assets, colors, identity, theme, fonts } = branding.theme || {}
  const name = text(identity?.app_name) || text(identity?.name) || text(theme?.branding?.app_name)
  const tagline = text(identity?.tagline)
  const details = Object.entries({
    Appearance: text(theme?.appearance), Style: text(theme?.variant), Density: text(theme?.density),
  }).filter(([, value]) => value)
  const palette = [
    ['Primary color', 'primary'], ['Secondary color', 'secondary'], ['Accent', 'accent'],
    ['Success', 'success'], ['Warning', 'warning'], ['Error', 'error'],
  ].map(([label, role]) => {
    const color = hexColor(colors?.[role]?.main) || hexColor(colors?.[role]) || hexColor(theme?.[role])
    const token = text(theme?.[role])
    if (!color && /^[a-z][a-z0-9-]{0,47}$/i.test(token)) details.push([label, token])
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
    .filter(([label, src]) => !failedImages[label] && /^data:image\/png;base64,iVBORw0KGgo[A-Za-z0-9+/]+=*$/.test(src))
  const missingLogo = (text(assets?.logo) || text(theme?.branding?.logo_url) || text(branding.preview_images?.logo)) && !images.some(([label]) => label === 'Logo')
  if (!(name || tagline || details.length || swatches.length || typography.length || images.length || missingLogo)) {
    return <StudioInlineEmptyState title="Branding details unavailable" description="No supported colors, fonts or images were saved for this app." />
  }
  const displayName = name || text(branding.app_name) || 'Your app'
  const tokens = Object.fromEntries(swatches)
  const primary = solid(tokens['Primary color'] || tokens.Accent)
  const accent = tokens.Accent || primary || 'var(--color-primary)'
  const background = solid(tokens.Background)
  const light = text(theme?.appearance).toLowerCase() === 'light'
  const type = Object.fromEntries(typography)
  const marks = Object.fromEntries(images)
  const logoLabel = marks.Logo ? 'Logo' : 'App icon'
  const logo = marks[logoLabel]
  const otherImages = images.filter(([label]) => label !== logoLabel && label !== 'Wordmark')
  return <div className="min-w-0 space-y-5">
    <div className="grid min-w-0 gap-4 lg:grid-cols-[minmax(16rem,0.85fr)_minmax(0,1.15fr)]">
      <WelcomeScreen name={displayName} logo={logo} primary={primary} accent={accent} background={background}
        light={light} heading={type.Heading} body={type.Body} />
      <div className="min-w-0 space-y-4">
        <Panel title="Brand identity">
          <div className="flex flex-wrap items-center gap-4">
            <div className="h-16 w-16 shrink-0 rounded-2xl shadow-lg ring-1 ring-border/40">
              <BrandMark name={displayName} image={logo} primary={primary} label={logoLabel} onError={() => failed(logoLabel)} />
            </div>
            <div className="min-w-0 flex-1 basis-36 [overflow-wrap:anywhere]">
              {marks.Wordmark && <img src={marks.Wordmark} alt="Wordmark" onError={() => failed('Wordmark')} className="mb-2 max-h-14 max-w-full object-contain" />}
              <div className={marks.Wordmark ? 'font-sans text-sm' : 'font-sans text-xl font-bold leading-tight tracking-tight'}
                style={specimen(type.Logo || type.Heading)}>{displayName}</div>
              {tagline && <p className="mt-2 text-sm leading-relaxed text-muted-foreground">{tagline}</p>}
            </div>
          </div>
          {!logo && !missingLogo && <p className="mt-3 text-xs text-muted-foreground">Initials stand in for a logo.</p>}
          {missingLogo && <p className="mt-3 text-sm text-muted-foreground">Logo preview unavailable. The preview supports embedded or bundled PNG, JPEG and WebP images.</p>}
          {details.length > 0 && <dl className="mt-4 flex flex-wrap gap-x-6 gap-y-3 border-t border-border/60 pt-3">
            {details.map(([label, value]) => <div key={label} className="min-w-0 [overflow-wrap:anywhere]">
              <dt className="text-xs text-muted-foreground">{label}</dt>
              <dd className="mt-0.5 text-sm font-medium">{value}</dd>
            </div>)}
          </dl>}
        </Panel>
        {swatches.length > 0 && <Panel title="Colors">
          <dl className="grid grid-cols-2 gap-3 sm:grid-cols-3">
            {swatches.map(([label, color]) => <div key={label} className="min-w-0">
              <dt className="text-xs text-muted-foreground">
                <span aria-hidden="true" className="mb-2 block h-16 rounded-xl border border-border/60" style={{ backgroundColor: color }} />
                {label}
              </dt>
              <dd className="mt-0.5 break-all font-mono text-xs font-medium">{color}</dd>
            </div>)}
          </dl>
        </Panel>}
        {typography.length > 0 && <Panel title="Typography">
          <dl className="grid gap-4 sm:grid-cols-2">
            {typography.map(([role, family]) => <div key={role} className="min-w-0 [overflow-wrap:anywhere]">
              <dt className="text-xs text-muted-foreground">{role}</dt>
              <dd className="font-sans text-lg font-semibold" style={specimen(family)}>{family}</dd>
            </div>)}
          </dl>
        </Panel>}
      </div>
    </div>
    {otherImages.length > 0 && <Panel title="Saved images">
      <div className="flex flex-wrap items-start gap-5">
        {otherImages.map(([label, src]) => <figure key={label} className="min-w-0">
          <img src={src} alt={label} onError={() => failed(label)} className="h-24 max-w-full rounded-lg border border-border/60 object-contain p-2" />
          <figcaption className="mt-1 text-sm text-muted-foreground">{label}</figcaption>
        </figure>)}
      </div>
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
  const showProject = !branding.resume && !branding.settings_refinement &&
    (branding.status === 'no_build' || branding.status === 'validation_required' || branding.settings_refinement_unavailable)
  return <div className="min-w-0 space-y-4">
    <PageHeader title="Branding" subtitle={text(branding.app_name)} className="[overflow-wrap:anywhere]" />
    {showProject && <LinkButton to={'/apps/' + encodeURIComponent(appId) + '/building'}>Open Project</LinkButton>}
    <SettingsResume resume={branding.resume} appId={appId} onReturned={() => setRevision(value => value + 1)} />
    {branding.status === 'configured' ? <>
      {branding.settings_refinement_unavailable && <p role="status" className="text-sm text-muted-foreground">{branding.settings_refinement_unavailable}</p>}
      <SettingsRefinement descriptor={branding.settings_refinement} appId={appId} />
      <BrandPreview branding={branding} />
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
