import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { api, errorMessage, type RecipeInput, type RecipePreview } from './api';

const maxEntries = 100;

export function httpsRecipeUrl(url: string | null) {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' && !parsed.username && !parsed.password ? parsed.href : null;
  } catch {
    return null;
  }
}

type DraftRow = { id: number; value: string; original?: string };

function useDraftRows(values: Omit<DraftRow, 'id'>[]) {
  const nextId = useRef(values.length);
  const [rows, setRows] = useState(() => values.map((row, id) => ({ ...row, id })));
  return {
    rows,
    add() {
      const id = nextId.current++;
      setRows((current) => current.length < maxEntries ? [...current, { id, value: '' }] : current);
    },
    edit(id: number, value: string) {
      setRows((current) => current.map((row) => row.id === id ? { ...row, value } : row));
    },
    remove(id: number) {
      setRows((current) => current.filter((row) => row.id !== id));
    },
    values: () => rows.map(({ value }) => value.trim()).filter(Boolean),
  };
}

function focusBeforeRemovingRow(button: HTMLButtonElement) {
  const row = button.closest('.recipe-preview-row');
  const next = row?.nextElementSibling;
  const target = next?.querySelector<HTMLElement>('input, textarea')
    ?? row?.previousElementSibling?.querySelector<HTMLElement>('input, textarea')
    ?? next?.querySelector('button');
  target?.focus();
}

export function RecipePreviewSheet({ preview, onSave, onDismiss }: {
  preview: RecipePreview; onSave: (recipe: RecipeInput) => Promise<void>; onDismiss: () => void;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const headingId = useId();
  const inFlight = useRef(false);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');
  const [name, setName] = useState(preview.name);
  const [servings, setServings] = useState(preview.servings ?? '');
  const sourceUrl = httpsRecipeUrl(preview.url);
  const ingredients = useDraftRows(preview.ingredients.map(({ name, original }) => ({ value: name, original })));
  const steps = useDraftRows((preview.instructions ?? []).map((value) => ({ value })));

  useEffect(() => {
    const modal = dialog.current!;
    modal.showModal();
    return () => modal.close();
  }, []);

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    if (!name.trim()) {
      setError('Enter a recipe title.');
      return;
    }
    inFlight.current = true;
    setSaving(true);
    setError('');
    try {
      const instructions = steps.values();
      await onSave({
        name: name.trim(), source: preview.source, url: preview.url,
        ingredients: ingredients.values(), servings: servings.trim() || null,
        instructions: instructions.length ? instructions : null,
      });
      closePreview();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      inFlight.current = false;
      setSaving(false);
    }
  }

  function closePreview() {
    dialog.current?.close();
    onDismiss();
  }

  function dismiss() {
    if (!inFlight.current) closePreview();
  }

  return <dialog className="recipe-preview" ref={dialog} aria-labelledby={headingId} onCancel={(event) => {
    event.preventDefault();
    dismiss();
  }}>
    <form onSubmit={save}>
      <header className="recipe-preview-heading">
        <p className="eyebrow">{preview.source}</p>
        <h2 id={headingId}>Review recipe</h2>
        <p className="muted">Check the details before saving to your recipes.</p>
      </header>
      <div className="recipe-preview-fields stack">
        <label>Recipe title<input value={name} maxLength={200} required readOnly={saving}
          onChange={(event) => setName(event.target.value)} /></label>
        <label>Servings<input value={servings} maxLength={100} readOnly={saving}
          onChange={(event) => setServings(event.target.value)} placeholder="e.g. 4 servings" /></label>
        {preview.url && <p className="recipe-preview-source"><strong>Source URL</strong>
          {sourceUrl ? <a href={sourceUrl} target="_blank" rel="noopener noreferrer">{preview.url}</a>
            : <span>{preview.url}</span>}
        </p>}
        <fieldset className="stack">
          <legend>Ingredients</legend>
          <p className="muted">Use pantry-friendly ingredient names. The original text is shown for reference.</p>
          {ingredients.rows.map(({ id, value, original }, index) => {
            const hintId = headingId + '-ingredient-' + id;
            return <div className="recipe-preview-row" key={id}>
              <label>Ingredient {index + 1}<input value={value} maxLength={200} readOnly={saving}
                aria-describedby={original ? hintId : undefined} onChange={(event) => ingredients.edit(id, event.target.value)} /></label>
              <button type="button" className="quiet danger" aria-label={`Remove ingredient ${index + 1}`}
                disabled={saving} onClick={(event) => {
                  focusBeforeRemovingRow(event.currentTarget);
                  ingredients.remove(id);
                }}>Remove</button>
              {original && <p className="muted recipe-preview-hint" id={hintId}>{original}</p>}
            </div>;
          })}
          <div className="actions"><button type="button" className="secondary"
            disabled={saving || ingredients.rows.length >= maxEntries} onClick={ingredients.add}>Add ingredient</button></div>
        </fieldset>
        <fieldset className="stack">
          <legend>Instructions</legend>
          {!steps.rows.length && <p className="muted">No steps yet.</p>}
          {steps.rows.map(({ id, value }, index) => <div className="recipe-preview-row" key={id}>
            <label>Step {index + 1}<textarea rows={2} value={value} maxLength={2000} readOnly={saving}
              onChange={(event) => steps.edit(id, event.target.value)} /></label>
            <button type="button" className="quiet danger" aria-label={`Remove step ${index + 1}`}
              disabled={saving} onClick={(event) => {
                focusBeforeRemovingRow(event.currentTarget);
                steps.remove(id);
              }}>Remove</button>
          </div>)}
          <div className="actions"><button type="button" className="secondary"
            disabled={saving || steps.rows.length >= maxEntries} onClick={steps.add}>Add step</button></div>
        </fieldset>
      </div>
      <div className="recipe-preview-footer stack">
        {error && <p className="notice error" role="alert">{error}</p>}
        <div className="actions">
          <button type="button" className="secondary" aria-disabled={saving} onClick={dismiss}>Cancel</button>
          <button aria-disabled={saving}>{saving ? 'Saving…' : 'Save recipe'}</button>
        </div>
      </div>
    </form>
  </dialog>;
}

export function RecipeUrlImport({ isActive, onSave }: { isActive: boolean; onSave: (recipe: RecipeInput) => Promise<void> }) {
  const errorId = useId();
  const inFlight = useRef(false);
  const [url, setUrl] = useState('');
  const [preview, setPreview] = useState<RecipePreview>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');

  async function loadPreview(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current) return;
    const trimmed = url.trim();
    if (!trimmed) {
      setError('Enter a recipe URL.');
      return;
    }
    inFlight.current = true;
    setLoading(true);
    setError('');
    try {
      setPreview(await api<RecipePreview>('/recipes/import/preview', 'POST', { url: trimmed }));
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      inFlight.current = false;
      setLoading(false);
    }
  }

  return <>
    <form className="panel stack" onSubmit={loadPreview}>
      <h2>Import from URL</h2>
      <p className="muted">Paste a recipe page to review and edit it before saving.</p>
      <label>Recipe URL<input type="url" placeholder="https://example.com/recipe" value={url} maxLength={2048}
        required readOnly={loading} aria-describedby={error ? errorId : undefined}
        onChange={(event) => { setUrl(event.target.value); setError(''); }} /></label>
      {error && <p className="notice error" role="alert" id={errorId}>{error}</p>}
      <div className="actions"><button aria-disabled={loading}>{loading ? 'Loading preview…' : 'Preview recipe'}</button></div>
    </form>
    {isActive && preview && <RecipePreviewSheet preview={preview} onDismiss={() => setPreview(undefined)} onSave={async (recipe) => {
      await onSave(recipe);
      setUrl('');
    }} />}
  </>;
}
