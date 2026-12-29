import { useEffect, useId, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, type BulkPantryItemInput, type Item, type PhotoScanMode, type PhotoScanResponse, type ScannedItem } from './api';

type ReviewItem = ScannedItem & { id: number; selected: boolean };
const photoTypes = ['image/jpeg', 'image/png', 'image/webp'];
const maxPhotoBytes = 10 * 1024 * 1024;

export function PhotoScanner({ isActive, onSaved, onOpenSettings }: {
  isActive: boolean; onSaved: () => Promise<void>; onOpenSettings: () => void;
}) {
  const panelId = useId();
  const nextId = useRef(0);
  const pending = useRef(false);
  const camera = useRef<HTMLInputElement>(null);
  const gallery = useRef<HTMLInputElement>(null);
  const saveButton = useRef<HTMLButtonElement>(null);
  const noticeRef = useRef<HTMLParagraphElement>(null);
  const focusNotice = useRef(false);
  const [open, setOpen] = useState(false);
  const [mode, setMode] = useState<PhotoScanMode>('pantry');
  const [image, setImage] = useState<File>();
  const [rows, setRows] = useState<ReviewItem[]>();
  const [action, setAction] = useState<'scan' | 'save'>();
  const [error, setError] = useState<{ message: string; aiSetup?: boolean }>();
  const [notice, setNotice] = useState('');
  const busy = action !== undefined;
  const selectedCount = rows?.filter((row) => row.selected).length ?? 0;

  useEffect(() => {
    if (!isActive) setImage(undefined);
  }, [isActive]);

  useLayoutEffect(() => {
    if (focusNotice.current) {
      focusNotice.current = false;
      noticeRef.current?.focus();
    }
  }, [notice]);

  function choosePhoto(picker: HTMLInputElement, otherPicker: HTMLInputElement | null) {
    if (pending.current) return;
    const file = picker.files?.[0];
    if (file && otherPicker) otherPicker.value = '';
    if (file) {
      const message = !photoTypes.includes(file.type) ? 'Choose a JPEG, PNG, or WebP photo.'
        : file.size > maxPhotoBytes ? 'Choose a photo that is 10 MiB or smaller.' : '';
      if (message) {
        picker.value = '';
        setImage(undefined);
        setError({ message });
        return;
      }
      setError(undefined);
    }
    setImage(file ?? otherPicker?.files?.[0]);
  }

  function updateRow(id: number, change: Partial<ReviewItem>) {
    if (pending.current) return;
    setRows((current) => current?.map((row) => row.id === id ? { ...row, ...change } : row));
  }

  async function scan(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending.current || !image) return;
    const data = new FormData();
    data.append('image', image);
    data.append('mode', mode);
    pending.current = true;
    setAction('scan');
    setError(undefined);
    setNotice('');
    try {
      const result = await api<PhotoScanResponse>('/pantry/scan-photo', 'POST', data);
      setRows(result.items.map((item) => ({ ...item, id: ++nextId.current, selected: true })));
      if (camera.current) camera.current.value = '';
      if (gallery.current) gallery.current.value = '';
      setImage(undefined);
      if (result.items.length) setNotice('Review the suggested items before adding them to your pantry.');
    } catch (failure) {
      setError({
        message: errorMessage(failure),
        aiSetup: failure instanceof ApiError && failure.status === 503 && failure.code === 'ai_not_configured',
      });
    } finally {
      pending.current = false;
      setAction(undefined);
    }
  }

  async function save() {
    if (pending.current || !selectedCount) return;
    const items: BulkPantryItemInput[] = (rows ?? []).filter((row) => row.selected).map((row) => ({
      name: row.name.trim(),
      quantity: String(row.quantity).trim(),
      unit: row.unit?.trim() || null,
      category: row.category.trim() || 'Uncategorized',
    }));
    if (items.length > 100) {
      setError({ message: 'Select no more than 100 items to add at once.' });
      return;
    }
    if (items.some(({ name, quantity }) => !name || !Number.isFinite(Number(quantity)) || Number(quantity) <= 0)) {
      setError({ message: 'Each selected item needs a name and a quantity greater than zero.' });
      return;
    }
    pending.current = true;
    setAction('save');
    setError(undefined);
    setNotice('');
    try {
      const created = await api<Item[]>('/pantry/bulk', 'POST', { items });
      focusNotice.current = saveButton.current !== null && document.activeElement === saveButton.current;
      setRows(undefined);
      setNotice(`Added ${created.length} ${created.length === 1 ? 'item' : 'items'} to your pantry.`);
      await onSaved();
    } catch (failure) {
      setError({ message: errorMessage(failure) });
    } finally {
      pending.current = false;
      setAction(undefined);
    }
  }

  if (!isActive) return null;

  return <section className="panel stack photo-scanner" aria-label="Pantry photo scanner">
    <div className="actions">
      <button aria-expanded={open} aria-controls={panelId} aria-disabled={busy}
        onClick={() => { if (!pending.current) setOpen(!open); }}>Scan Photo</button>
    </div>
    <div id={panelId} hidden={!open}>
      <div className="stack">
        <p className="muted">Take or choose a photo of your groceries or receipt, then review the suggested items before saving.</p>
        <p className="muted">When you scan, PantryDB sends the photo to your configured AI provider
          (which may be a third-party service) to identify items. PantryDB does not store the photo.</p>
        <form className="stack" onSubmit={scan}>
          <div className="actions" role="group" aria-label="Photo type">
            <button type="button" className="secondary" aria-pressed={mode === 'pantry'} aria-disabled={busy}
              onClick={() => { if (!pending.current) setMode('pantry'); }}>Fridge / Pantry</button>
            <button type="button" className="secondary" aria-pressed={mode === 'receipt'} aria-disabled={busy}
              onClick={() => { if (!pending.current) setMode('receipt'); }}>Receipt</button>
          </div>
          <label>Take photo<input ref={camera} type="file" accept={photoTypes.join(',')} capture="environment"
            disabled={busy} onChange={(event) => choosePhoto(event.currentTarget, gallery.current)} /></label>
          <label>Choose from gallery<input ref={gallery} type="file" accept={photoTypes.join(',')}
            disabled={busy} onChange={(event) => choosePhoto(event.currentTarget, camera.current)} /></label>
          <div className="actions"><button aria-disabled={busy || !image}>
            {action === 'scan' ? 'Scanning…' : 'Scan for items'}
          </button></div>
        </form>
        {notice && <p className="notice" role="status" ref={noticeRef} tabIndex={-1}>{notice}</p>}
        {error && <div className="notice error">
          <div role="alert"><p>{error.message}</p>
            {error.aiSetup && <p>Configure a free hosted vision provider (Gemini, Groq, or OpenRouter) in Settings → AI / Vision Provider.</p>}
          </div>
          {error.aiSetup && <div className="actions">
            <button className="secondary" onClick={onOpenSettings}>Open AI Settings</button>
          </div>}
        </div>}
        {rows && <section className="stack" aria-label="Review scanned items">
          <h2>Review scanned items</h2>
          {!rows.length && <p role="status">No items to review. Add a missed item or scan another photo.</p>}
          {rows.map((row, index) => <fieldset className="photo-review-card" key={row.id}>
            <legend>Item {index + 1}</legend>
            <div className="actions photo-review-actions">
              <label><input type="checkbox" checked={row.selected} disabled={busy}
                onChange={(event) => updateRow(row.id, { selected: event.target.checked })} />Include item</label>
              <button className="quiet danger" aria-label={`Remove item ${index + 1}${row.name.trim() ? `: ${row.name.trim()}` : ''}`}
                aria-disabled={busy} onClick={() => {
                  if (!pending.current) setRows(rows.filter(({ id }) => id !== row.id));
                }}>Remove</button>
            </div>
            <div className="form-grid">
              <label>Item name<input value={row.name} maxLength={200} readOnly={busy}
                onChange={(event) => updateRow(row.id, { name: event.target.value })} /></label>
              <label>Quantity<input type="number" min="0.001" step="0.001" value={row.quantity} readOnly={busy}
                onChange={(event) => updateRow(row.id, { quantity: event.target.value })} /></label>
              <label>Unit<input value={row.unit ?? ''} maxLength={80} placeholder="e.g. 16 oz" readOnly={busy}
                onChange={(event) => updateRow(row.id, { unit: event.target.value })} /></label>
              <label>Category<input value={row.category} maxLength={120} placeholder="Uncategorized" readOnly={busy}
                onChange={(event) => updateRow(row.id, { category: event.target.value })} /></label>
            </div>
          </fieldset>)}
          <div className="actions">
            <button className="secondary" aria-disabled={busy} onClick={() => {
              if (!pending.current) setRows([...rows, { id: ++nextId.current, selected: true, name: '', quantity: '1', unit: null, category: '' }]);
            }}>Add missed item</button>
            <button ref={saveButton} aria-disabled={busy || !selectedCount} onClick={save}>
              {action === 'save' ? 'Adding to pantry…' : 'Add Selected to Pantry'}
            </button>
          </div>
        </section>}
      </div>
    </div>
  </section>;
}
