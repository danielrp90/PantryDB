import { useId, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, type RecipeInput, type RecipePreview } from './api';
import { RecipePreviewSheet } from './RecipeImport';

const photoTypes = ['image/jpeg', 'image/png', 'image/webp'];
const maxPhotoBytes = 10 * 1024 * 1024;

export function RecipePhotoScanner({ isActive, onSave, onOpenAiSettings }: {
  isActive: boolean; onSave: (recipe: RecipeInput) => Promise<void>; onOpenAiSettings: () => void;
}) {
  const panelId = useId();
  const camera = useRef<HTMLInputElement>(null);
  const gallery = useRef<HTMLInputElement>(null);
  const inFlight = useRef<symbol | undefined>(undefined);
  const [open, setOpen] = useState(false);
  const [image, setImage] = useState<File>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<{ message: string; aiSetup?: boolean }>();
  const [preview, setPreview] = useState<RecipePreview>();

  useLayoutEffect(() => {
    if (isActive) return () => { inFlight.current = undefined; };
    setImage(undefined);
    setLoading(false);
  }, [isActive]);

  function resetPhoto() {
    if (camera.current) camera.current.value = '';
    if (gallery.current) gallery.current.value = '';
    setImage(undefined);
  }

  function choosePhoto(picker: HTMLInputElement, otherPicker: HTMLInputElement | null) {
    if (inFlight.current) return;
    const file = picker.files?.[0];
    if (!file) {
      resetPhoto();
      return;
    }
    if (otherPicker) otherPicker.value = '';
    const message = !photoTypes.includes(file.type) ? 'Choose a JPEG, PNG, or WebP photo.'
      : file.size > maxPhotoBytes ? 'Choose a photo that is 10 MiB or smaller.' : '';
    if (message) {
      resetPhoto();
      setError({ message });
      return;
    }
    setImage(file);
    setError(undefined);
  }

  async function scan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || !image) return;
    const data = new FormData();
    data.append('image', image);
    const request = Symbol();
    inFlight.current = request;
    setLoading(true);
    setError(undefined);
    try {
      const result = await api<RecipePreview>('/recipes/scan-photo', 'POST', data);
      if (inFlight.current === request) setPreview(result);
    } catch (failure) {
      if (inFlight.current === request) {
        setError({
          message: errorMessage(failure),
          aiSetup: failure instanceof ApiError && failure.status === 503 && failure.code === 'ai_not_configured',
        });
      }
    } finally {
      if (inFlight.current === request) {
        inFlight.current = undefined;
        resetPhoto();
        setLoading(false);
      }
    }
  }

  if (!isActive) return null;

  return <>
    <section className="panel stack photo-scanner recipe-photo-scanner" aria-label="Recipe photo scanner">
      <div className="actions">
        <button aria-expanded={open} aria-controls={panelId} aria-disabled={loading}
          onClick={() => { if (!inFlight.current) setOpen(!open); }}>Scan Recipe Photo</button>
      </div>
      <div id={panelId} hidden={!open}>
        <div className="stack">
          <p className="muted">Take or choose a photo of a printed or handwritten recipe, then review it before saving.</p>
          <p className="muted">When you scan, PantryDB sends the photo to your configured AI provider
            (which may be a third-party service) to read the recipe. PantryDB does not store the photo.</p>
          <form className="stack" onSubmit={scan}>
            <label>Take recipe photo<input ref={camera} type="file" accept={photoTypes.join(',')} capture="environment"
              disabled={loading} onClick={resetPhoto} onChange={(event) => choosePhoto(event.currentTarget, gallery.current)} /></label>
            <label>Choose recipe photo from gallery<input ref={gallery} type="file" accept={photoTypes.join(',')}
              disabled={loading} onClick={resetPhoto} onChange={(event) => choosePhoto(event.currentTarget, camera.current)} /></label>
            <div className="actions"><button aria-disabled={loading || !image}>
              {loading ? 'Scanning recipe…' : 'Scan for recipe'}
            </button></div>
          </form>
          {error && <div className="notice error">
            <div role="alert"><p>{error.message}</p>
              {error.aiSetup && <p>Configure a free hosted vision provider (Gemini, Groq, or OpenRouter) in Settings → AI / Vision Provider.</p>}
            </div>
            {error.aiSetup && <div className="actions">
              <button className="secondary" onClick={onOpenAiSettings}>Open AI Settings</button>
            </div>}
          </div>}
        </div>
      </div>
    </section>
    {preview && <RecipePreviewSheet preview={preview} onSave={onSave} onDismiss={() => setPreview(undefined)} />}
  </>;
}
