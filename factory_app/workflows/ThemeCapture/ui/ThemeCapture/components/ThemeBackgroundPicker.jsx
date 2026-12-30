import { useEffect, useId, useRef, useState } from 'react';
import { useOptionalChatUI } from '@mozaiks/chat-ui';
import { appApi, authFetch } from '@mozaiks/chat-ui/adapters/api.js';
import { workflowSurfaceStyles } from '@mozaiks/chat-ui/platform/workflowSurfaceStyles.js';

const imageTypes = new Set(['image/png', 'image/jpeg', 'image/webp']);
const fileAccept = [...imageTypes].join(',');
const modeLabels = {
  keep: 'Keep current',
  solid: 'Solid color',
  logo: 'Logo watermark',
  upload: 'Upload image',
  generate: 'Generate artwork',
};

function useImagePreview(file, previewPath, adapterConfig) {
  const source = file || previewPath;
  const [preview, setPreview] = useState(null);

  useEffect(() => {
    if (!source) return;
    const controller = new AbortController();
    let url;

    async function load() {
      try {
        let image = file;
        if (!image) {
          // Only load the generated asset from the runtime's authenticated media endpoint.
          if (!/^\/api\/media\/assets\/[\w.-]+\/[\w.-]+\/content$/.test(previewPath) || previewPath.includes('..')) {
            throw new Error();
          }
          const result = await authFetch(previewPath, { signal: controller.signal }, adapterConfig);
          if (!result.ok) throw new Error();
          image = await result.blob();
          if (!imageTypes.has(image.type)) throw new Error();
        }
        if (controller.signal.aborted) return;
        url = URL.createObjectURL(image);
        setPreview({ source, url });
      } catch {
        if (!controller.signal.aborted) setPreview({ source, error: 'The image preview could not be loaded.' });
      }
    }

    load();
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [source, file, previewPath, adapterConfig]);

  if (!source) return {};
  return preview?.source === source ? preview : { loading: true };
}

function useSubmission(onResponse) {
  const lock = useRef(false);
  const [state, setState] = useState({ busy: false, submitted: false, error: '' });

  async function submit(response, prepare = async () => response) {
    if (!onResponse || lock.current) return;
    lock.current = true;
    setState({ busy: true, submitted: false, error: '' });
    let submitted = false;
    let error = '';
    try {
      const choice = await prepare();
      if (choice) {
        await onResponse(choice);
        submitted = true;
      }
    } catch {
      error = 'The background choice could not be submitted. Try again.';
    } finally {
      lock.current = submitted;
      setState({ busy: false, submitted, error });
    }
  }

  return { ...state, submit };
}

function BackgroundSample({ backgroundColor, mode, preview }) {
  const watermark = mode === 'logo';
  return (
    <div className="relative isolate flex min-h-32 items-end overflow-hidden rounded-xl border border-border p-3"
      style={{ backgroundColor }} aria-label="Chat background preview">
      {preview?.url && (
        <img src={preview.url} alt="" className={watermark
          ? 'pointer-events-none absolute inset-0 -z-10 m-auto h-1/2 w-1/2 object-contain opacity-20'
          : 'pointer-events-none absolute inset-0 -z-10 h-full w-full object-cover'} />
      )}
      {watermark && !preview?.url && (
        <span className="pointer-events-none absolute inset-0 -z-10 grid place-items-center text-2xl font-semibold text-muted-foreground/60">
          Logo watermark
        </span>
      )}
      <span className="max-w-full rounded-lg border border-border bg-card px-3 py-2 text-sm text-foreground">
        {mode === 'keep' ? 'Your saved background will be kept.' : 'Chat background preview'}
      </span>
    </div>
  );
}

function GeneratedBackgroundReview({ payload, onResponse, adapterConfig }) {
  const preview = useImagePreview(null, payload.generated_image?.url, adapterConfig);
  const submission = useSubmission(onResponse);
  const disabled = !onResponse || submission.busy || submission.submitted;
  const error = preview.error || submission.error || (!payload.generated_image?.url && 'The image preview is unavailable.');

  return (
    <section className="min-w-0 space-y-4 p-4 sm:p-5" aria-label="Generated background">
      <h3 className="text-lg font-semibold text-foreground">Generated background</h3>
      <BackgroundSample backgroundColor={payload.background_color} mode="generated" preview={preview} />
      {preview.loading && <p role="status" className={workflowSurfaceStyles.assistiveText}>Loading artwork…</p>}
      {error && <p role="alert" className={workflowSurfaceStyles.errorText}>{error}</p>}
      {submission.submitted ? <p role="status" className={workflowSurfaceStyles.assistiveText}>Choice submitted.</p> : (
        <div className="flex flex-col gap-2 sm:flex-row">
          <button type="button" className={workflowSurfaceStyles.secondaryButton} disabled={disabled}
            onClick={() => submission.submit({ mode: 'back' })}>Choose another</button>
          <button type="button" className={workflowSurfaceStyles.primaryButton} disabled={disabled || !preview.url}
            onClick={() => submission.submit({ mode: 'generated' })}>Use image</button>
        </div>
      )}
    </section>
  );
}

function BackgroundOptions({ payload, onResponse, api }) {
  const id = useId();
  const raster = payload.raster_available === true;
  const options = Object.entries(modeLabels).filter(([value]) => {
    if (value === 'keep') return payload.can_keep;
    return raster || value === 'solid' || (value === 'logo' && payload.has_logo);
  });
  const defaultMode = payload.can_keep ? 'keep' : 'solid';
  const [selectedMode, setMode] = useState(defaultMode);
  const mode = options.some(([value]) => value === selectedMode) ? selectedMode : defaultMode;
  const [file, setFile] = useState(null);
  const [prompt, setPrompt] = useState('');
  const [fileError, setFileError] = useState('');
  const uploaded = useRef(null);
  const submission = useSubmission(onResponse);
  const needsFile = mode === 'upload' || (mode === 'logo' && !payload.has_logo);
  const preview = useImagePreview(needsFile ? file : null);
  const error = fileError || submission.error || payload.error;
  const disabled = !onResponse || submission.busy || submission.submitted;
  const canUpload = raster && Boolean(api?.uploadFile && payload.app_id && payload.user_id && payload.chat_id);
  const canGenerate = raster && payload.can_generate === true;

  function changeFile(event) {
    const selected = event.currentTarget.files?.[0] || null;
    if (selected && !imageTypes.has(selected.type)) {
      setFileError('Choose a PNG, JPEG, or WebP image.');
      setFile(null);
      event.currentTarget.value = '';
      return;
    }
    setFileError('');
    setFile(selected);
  }

  function save(event) {
    event.preventDefault();
    if (disabled || (needsFile && (!file || !canUpload)) || (mode === 'generate' && !canGenerate)) return;
    setFileError('');
    submission.submit({ mode }, async () => {
      if (needsFile) {
        if (uploaded.current?.file !== file) {
          let result;
          try {
            result = await api.uploadFile(file, payload.app_id, payload.user_id, { chatId: payload.chat_id });
          } catch {
            result = null;
          }
          const attachmentId = result?.success && result.attachment?.attachment_id;
          if (typeof attachmentId !== 'string' || !attachmentId) {
            setFileError('The image could not be uploaded. Try again.');
            return null;
          }
          uploaded.current = { file, attachmentId };
        }
        return { mode, attachment_id: uploaded.current.attachmentId };
      }
      if (mode === 'generate' && prompt.trim()) return { mode, prompt: prompt.trim() };
      return { mode };
    });
  }

  return (
    <form className="min-w-0 space-y-4 p-4 sm:p-5" onSubmit={save} aria-label="Chat background">
      <fieldset disabled={disabled} className="min-w-0 space-y-3">
        <legend className="text-lg font-semibold text-foreground">Chat background</legend>
        <div className="grid grid-cols-2 gap-2">
          {options.map(([value, label]) => (
            <label key={value} className="flex min-w-0 items-center gap-2 rounded-lg border border-border px-3 py-2.5 text-sm text-foreground has-checked:border-primary has-checked:bg-muted/50 has-disabled:opacity-60">
              <input type="radio" name={id} value={value} checked={mode === value} disabled={value === 'generate' && !canGenerate} onChange={() => {
                setFileError('');
                setMode(value);
              }} className="shrink-0 accent-primary" />
              <span>{label}</span>
            </label>
          ))}
        </div>
        {!raster && !payload.error && (
          <p className={workflowSurfaceStyles.assistiveText}>Image uploads and artwork generation are unavailable.</p>
        )}
        {raster && !canGenerate && (
          <p className={workflowSurfaceStyles.assistiveText}>Artwork generation requires an image-capable model.</p>
        )}
        {needsFile && (
          <label className="inline-flex cursor-pointer items-center rounded-lg border border-border px-3 py-2 text-sm text-foreground focus-within:outline focus-within:outline-2 focus-within:outline-primary">
            <span>{mode === 'logo' ? 'Choose a logo' : 'Choose a background image'}</span>
            <input type="file" accept={fileAccept} onChange={changeFile} disabled={!canUpload}
              className="sr-only" />
          </label>
        )}
        {needsFile && file && <p className="break-all text-xs text-muted-foreground">{file.name}</p>}
        {needsFile && !canUpload && <p className={workflowSurfaceStyles.assistiveText}>Image upload is unavailable in this chat.</p>}
        {mode === 'generate' && (
          <label className="block space-y-2 text-sm text-foreground">
            <span>Artwork direction (optional)</span>
            <textarea rows={2} maxLength={500} value={prompt} onChange={event => setPrompt(event.target.value)}
              placeholder="Soft blue gradients and a little texture"
              className="block w-full resize-y rounded-lg border border-border bg-background px-3 py-2" />
          </label>
        )}
      </fieldset>
      <BackgroundSample backgroundColor={payload.background_color} mode={mode} preview={preview} />
      {error && <p role="alert" className={workflowSurfaceStyles.errorText}>{error}</p>}
      {submission.submitted ? <p role="status" className={workflowSurfaceStyles.assistiveText}>Choice submitted.</p> : (
        <button type="submit" className={`w-full ${workflowSurfaceStyles.primaryButton}`}
          disabled={disabled || (needsFile && (!file || !canUpload)) || (mode === 'generate' && !canGenerate)}>
          {submission.busy ? 'Submitting…' : mode === 'generate' ? 'Generate artwork' : 'Continue'}
        </button>
      )}
    </form>
  );
}

export default function ThemeBackgroundPicker({ payload = {}, onResponse }) {
  const chat = useOptionalChatUI();
  const api = chat?.api || appApi;
  return (
    <div className={workflowSurfaceStyles.panel}>
      {payload.raster_available === true && payload.generated_image
        ? <GeneratedBackgroundReview payload={payload} onResponse={onResponse} adapterConfig={api.config} />
        : <BackgroundOptions payload={payload} onResponse={onResponse} api={api} />}
    </div>
  );
}
