import { useEffect, useId, useRef, useState } from 'react'
import { ChevronDown } from 'lucide-react'

export function getAppInitials(name, appId) {
  const words = String(name || appId || 'App').match(/[\p{L}\p{N}]+/gu) || ['App']
  const letters = words.length > 1
    ? words.slice(0, 2).map(word => Array.from(word)[0])
    : Array.from(words[0]).slice(0, 2)
  return letters.join('').toUpperCase()
}

// Only render bounded inline raster previews. Never contact a URL supplied by an app.
function Artwork({ src, fallback = null, ...props }) {
  const [failed, setFailed] = useState(false)
  if (failed || typeof src !== 'string' || src.length > 2_000_000 ||
      !/^data:image\/(?:png|webp|jpeg);base64,[A-Za-z0-9+/]+={0,2}$/.test(src)) return fallback
  return <img {...props} alt="" src={src} onError={() => setFailed(true)} />
}

// A stable landscape for each app, drawn locally from the current theme.
function AppCover({ name }) {
  const seed = Array.from(name || 'App').reduce((n, c) => (n * 31 + c.codePointAt(0)) % 997, 0)
  const sun = 670 + seed % 220
  const ridge = 50 + seed % 90
  return <svg data-studio-cover="" className="absolute inset-y-0 right-0 h-full w-full text-primary sm:w-4/5"
    viewBox="0 0 1000 220" preserveAspectRatio="xMaxYMid slice" fill="currentColor">
    <circle cx={sun} cy="92" r="125" opacity=".06" />
    <circle cx={sun} cy="92" r="87" opacity=".1" />
    <circle cx={sun} cy="92" r="55" opacity=".65" />
    <path d={`M0 180 Q330 -20 580 130 T1000 ${ridge} V220 H0Z`} className="text-accent" opacity=".8" />
    <path d={`M0 180 Q440 255 670 ${ridge} T1100 115 V220 H0Z`} opacity=".36" />
    <path d="M0 120 C420 20 665 315 1000 76 V220 H0Z" className="text-background" opacity=".8" />
    <g fill="none" stroke="currentColor" strokeWidth="1.5" opacity=".45">
      {Array.from({ length: 9 }, (_, i) =>
        <path key={i} d={`M25 150 C450 ${ridge - i * 9} 660 ${314 + i * 8} 1030 ${67 + i * 12}`} />)}
    </g>
  </svg>
}

// The route owns selection, visibility and permissions. The frame renders the
// supplied controls without reading the app or the current account.
export default function AppOverviewFrame({
  name, description, reference, logo, banner, status, actions, tools, highlights,
}) {
  const descriptionId = useId()
  const descriptionRef = useRef(null)
  const [expanded, setExpanded] = useState(false)
  const [clipped, setClipped] = useState(false)
  useEffect(() => {
    const node = descriptionRef.current
    if (!node || expanded) return
    const measure = () => setClipped(node.scrollHeight > node.clientHeight + 1)
    const observer = new ResizeObserver(measure)
    observer.observe(node)
    measure()
    return () => observer.disconnect()
  }, [description, expanded])
  return (
    <header data-studio-overview="" className="relative isolate min-w-0 overflow-hidden rounded-2xl border border-primary/25 bg-background text-foreground [overflow-wrap:anywhere]">
      <div aria-hidden="true" className="absolute inset-0 -z-20 overflow-hidden bg-gradient-to-br from-background via-card to-primary/25">
        <Artwork key={banner} src={banner} data-studio-banner="" className="absolute inset-0 size-full object-cover"
          fallback={<AppCover name={name} />} />
      </div>
      <div aria-hidden="true" className="absolute inset-0 -z-10 bg-gradient-to-r from-background via-background/90 to-background/45 sm:via-background/70" />
      <div className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] items-center gap-x-3 gap-y-1.5 px-3 py-2.5 sm:items-start sm:gap-x-5 sm:gap-y-3 sm:px-6 sm:py-5 lg:grid-cols-[auto_minmax(0,1fr)_auto]">
        <div data-studio-logo="" aria-hidden="true"
          className="grid size-10 place-items-center overflow-hidden rounded-full bg-card text-base font-bold tracking-tight text-primary ring-2 ring-primary/75 ring-offset-2 ring-offset-background sm:row-span-3 sm:mt-1 sm:size-20 sm:text-2xl">
          <Artwork key={logo} src={logo} fallback={<span className="grid size-full place-items-center bg-gradient-to-br from-primary/25 to-transparent">{getAppInitials(name)}</span>}
            className="size-full object-contain" />
        </div>
        <div className="relative min-w-0 sm:col-start-2">
          {status && <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-medium sm:text-sm">{status}</div>}
          <div className="flex min-w-0 items-center justify-between gap-2">
            <h1 className="min-w-0 text-lg font-bold leading-tight tracking-tight sm:mt-1 sm:text-3xl">{name}</h1>
            {description && (expanded || clipped) && <button type="button" aria-label={expanded ? 'Less app details' : 'More app details'} aria-expanded={expanded} aria-controls={descriptionId}
              onClick={() => setExpanded(open => !open)}
              className="-my-2.5 inline-flex min-h-11 min-w-11 shrink-0 items-center justify-center gap-1 rounded-xl text-xs font-semibold focus-visible:outline-2 focus-visible:outline-primary sm:hidden">
              {expanded ? 'Less' : 'More'} <ChevronDown size={14} aria-hidden className={expanded ? 'rotate-180' : ''} />
            </button>}
          </div>
          {reference && <small className="block text-muted-foreground">{reference}</small>}
        </div>
        {description && <div ref={descriptionRef} id={descriptionId}
          className={`col-span-full min-w-0 max-w-xl text-xs leading-snug sm:col-span-1 sm:col-start-2 sm:-mt-2 sm:text-sm ${expanded ? '' : 'line-clamp-1 sm:line-clamp-none'}`}>
          {description}
        </div>}
        {(actions || tools) && <div className="col-span-full flex min-w-0 flex-wrap items-center justify-between gap-2 sm:col-start-2 lg:contents">
          {actions && <div className="min-w-0 sm:col-start-2">{actions}</div>}
          {tools && <div className="ml-auto flex min-w-0 flex-wrap items-center gap-1.5 rounded-xl bg-background/65 sm:gap-2 lg:col-start-3 lg:row-start-1">{tools}</div>}
        </div>}
      </div>
      {highlights}
    </header>
  )
}
