import { useState } from 'react'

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

// The route owns selection, visibility and permissions. This component has no
// app or account dependencies and displays only the controls the route supplies.
export default function AppOverviewFrame({
  name, description, reference, logo, banner, status, actions, tools, highlights,
}) {
  return (
    <header data-studio-overview="" className="relative isolate min-w-0 overflow-hidden rounded-2xl border border-cyan-300/20 bg-slate-950 text-white [overflow-wrap:anywhere]">
      <div aria-hidden="true" className="absolute inset-0 -z-20 bg-gradient-to-br from-slate-950 via-sky-900 to-teal-600">
        <div className="absolute -right-8 -top-36 grid size-[29rem] rotate-[24deg] grid-cols-6 gap-2 opacity-40">
          {Array.from({ length: 36 }, (_, index) => <span key={index}
            className="rounded-xl border border-white/20 bg-white/10" style={{ opacity: ((index * 13) % 11) / 10 }} />)}
        </div>
        <Artwork key={banner} src={banner} data-studio-banner="" className="absolute inset-0 size-full object-cover" />
      </div>
      <div aria-hidden="true" className="absolute inset-0 -z-10 bg-gradient-to-r from-slate-950/95 via-slate-950/80 to-slate-950/40" />
      <div className="grid min-w-0 grid-cols-[auto_minmax(0,1fr)] items-start gap-x-4 gap-y-3 p-4 sm:gap-x-6 sm:px-6 sm:py-5 lg:grid-cols-[auto_minmax(0,1fr)_auto]">
        <div data-studio-logo="" aria-hidden="true"
          className="mt-1 grid size-11 place-items-center overflow-hidden rounded-full bg-sky-950 text-base font-bold text-cyan-100 ring-2 ring-cyan-300/80 ring-offset-2 ring-offset-slate-950 sm:size-20 sm:text-2xl">
          <Artwork key={logo} src={logo} fallback={getAppInitials(name)} className="size-full object-contain" />
        </div>
        <div className="min-w-0">
          {status && <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-medium text-cyan-100 sm:text-sm">{status}</div>}
          <h1 className="mt-1 text-xl font-bold leading-tight tracking-tight sm:text-3xl">{name}</h1>
          {reference && <small className="block text-slate-300">{reference}</small>}
          {description && <div className="mt-1 max-w-xl text-sm leading-snug text-slate-100">{description}</div>}
          {actions && <div className="mt-3 flex flex-wrap items-center gap-2">{actions}</div>}
        </div>
        {tools && <div className="col-span-full flex min-w-0 flex-wrap items-center gap-2 sm:col-start-2 lg:col-span-1 lg:col-start-3">{tools}</div>}
      </div>
      {highlights}
    </header>
  )
}
