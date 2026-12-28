import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import {
  allStoreNames, api, errorMessage, money,
  type Recipe, type RecipeMissingToCartRequest, type RecipeMissingToCartResult, type StoreName,
} from './api';

const stores = Object.keys(allStoreNames) as StoreName[];
const syncLabels: Record<RecipeMissingToCartResult['google_tasks_sync']['status'], string> = {
  synced: 'Synced', not_configured: 'Not configured', skipped: 'Skipped', failed: 'Failed',
};

function toggle<T>(entries: T[], entry: T): T[] {
  return entries.includes(entry) ? entries.filter((value) => value !== entry) : [...entries, entry];
}

function safeHttpsUrl(url: string): string | null {
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' ? parsed.toString() : null;
  } catch {
    return null;
  }
}

function ShoppingResults({ result }: { result: RecipeMissingToCartResult }) {
  const { added_to_grocery: added, already_in_grocery: existing, google_tasks_sync: sync } = result;
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => { heading.current?.focus(); }, []);
  return <div className="stack">
    <h3 ref={heading} tabIndex={-1}>Shopping results</h3>
    <div className="shop-result-card stack">
      <p><strong>Added to Grocery List: {added.length}</strong>{added.length > 0 && ` — ${added.join(', ')}`}</p>
      <p><strong>Already in Grocery List: {existing.length}</strong>{existing.length > 0 && ` — ${existing.join(', ')}`}</p>
      <p><strong>Google Tasks: {syncLabels[sync.status]}</strong>{sync.message && ` — ${sync.message}`}</p>
    </div>
    {result.selected_ingredients.length === 0 && <p className="muted">None of the selected ingredients are still missing.</p>}
    {result.stores.map((store) => <section key={store.store} className="shop-result-card stack">
      <h3>{store.display_name}</h3>
      {store.warning && <p className="notice">{store.warning}</p>}
      {store.action_type === 'cart_deep_link'
        ? <CartLink url={store.cart_url} />
        : store.items.length > 0
          ? <ul className="shop-store-items">
            {store.items.map((item) => {
              const url = safeHttpsUrl(item.item_url);
              return <li key={item.ingredient}>
                {url ? <a href={url} target="_blank" rel="noopener noreferrer">{item.description ?? `Search for ${item.ingredient}`}</a>
                  : <span>{item.description ?? item.ingredient}</span>}
                {(item.price != null || item.size) && <p className="muted">
                  {[item.price == null ? null : money(item.price), item.size].filter(Boolean).join(' · ')}
                </p>}
              </li>;
            })}
          </ul>
          : <p className="muted">No items to shop for at this store.</p>}
    </section>)}
  </div>;
}

function CartLink({ url }: { url: string }) {
  const href = safeHttpsUrl(url);
  return href ? <div className="actions"><a href={href} target="_blank" rel="noopener noreferrer">Open Cart</a></div>
    : <p className="muted">Cart link unavailable.</p>;
}

export function ShopMissing({ recipe, refreshLists, onDismiss }: {
  recipe: Recipe; refreshLists: () => Promise<void>; onDismiss: () => void;
}) {
  const [ingredients, setIngredients] = useState(recipe.missing_ingredients);
  const [selectedStores, setSelectedStores] = useState(stores);
  const [addToGrocery, setAddToGrocery] = useState(true);
  const [syncTasks, setSyncTasks] = useState(true);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState<RecipeMissingToCartResult>();
  const inFlight = useRef(false);
  const dialog = useRef<HTMLDialogElement>(null);
  const alert = useRef<HTMLParagraphElement>(null);
  const title = useId();
  useEffect(() => {
    const sheet = dialog.current;
    sheet?.showModal();
    return () => { sheet?.close(); };
  }, []);
  useEffect(() => {
    if (error) alert.current?.scrollIntoView?.({ block: 'center' });
  }, [error]);

  function dismiss() {
    dialog.current?.close();
    onDismiss();
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (inFlight.current || !ingredients.length) return;
    inFlight.current = true;
    setSubmitting(true);
    setError('');
    const payload: RecipeMissingToCartRequest = {
      selected_ingredients: recipe.missing_ingredients.filter((ingredient) => ingredients.includes(ingredient)),
      add_to_grocery_list: addToGrocery,
      sync_google_tasks: syncTasks,
      stores: stores.filter((store) => selectedStores.includes(store)),
    };
    try {
      const response = recipe.id == null
        ? await api<RecipeMissingToCartResult>('/recipes/missing-to-cart', 'POST', { ...payload, ingredients: recipe.ingredients })
        : await api<RecipeMissingToCartResult>(`/recipes/${recipe.id}/missing-to-cart`, 'POST', payload);
      setResult(response);
      if (response.added_to_grocery.length) await refreshLists();
    } catch (failure) {
      setError(errorMessage(failure));
    } finally {
      inFlight.current = false;
      setSubmitting(false);
    }
  }

  return <dialog ref={dialog} className="shop-sheet" aria-modal="true" aria-labelledby={title} onCancel={(event) => {
    event.preventDefault();
    dismiss();
  }}>
    <div className="shop-sheet-heading">
      <h2 id={title}>Shop Missing</h2>
      <button type="button" className="quiet" onClick={dismiss}>Close</button>
    </div>
    <div className="shop-sheet-body stack">
      <p className="shop-recipe-name">{recipe.name}</p>
      {result ? <ShoppingResults result={result} /> : <form className="stack" onSubmit={submit}>
        <div>
          <strong>Already in pantry</strong>
          {recipe.found_ingredients.length > 0
            ? <ul className="pills found">{recipe.found_ingredients.map((ingredient) => <li key={ingredient}>{ingredient}</li>)}</ul>
            : <p className="muted">None of this recipe’s ingredients are on hand.</p>}
        </div>
        <fieldset>
          <legend>Missing ingredients</legend>
          {recipe.missing_ingredients.length > 0
            ? recipe.missing_ingredients.map((ingredient) => <label className="shop-check" key={ingredient}>
              <input type="checkbox" checked={ingredients.includes(ingredient)} onChange={() => setIngredients((current) => toggle(current, ingredient))} />
              {ingredient}
            </label>)
            : <p className="muted">{recipe.ingredients.length ? 'No missing ingredients.' : 'No ingredients listed.'}</p>}
        </fieldset>
        {recipe.missing_ingredients.length > 0 && <>
          <fieldset>
            <legend>Shopping options</legend>
            <label className="shop-check"><input type="checkbox" checked={addToGrocery} onChange={(event) => setAddToGrocery(event.target.checked)} />Add to Grocery List</label>
            <label className="shop-check"><input type="checkbox" checked={syncTasks} onChange={(event) => setSyncTasks(event.target.checked)} />Sync to Google Tasks</label>
          </fieldset>
          <fieldset>
            <legend>Stores</legend>
            <div className="shop-chips">{stores.map((store) => <button type="button" key={store}
              aria-pressed={selectedStores.includes(store)} onClick={() => setSelectedStores((current) => toggle(current, store))}>
              {allStoreNames[store]}
            </button>)}</div>
          </fieldset>
          {!ingredients.length && <p className="muted">Select at least one missing ingredient.</p>}
          {error && <p ref={alert} className="notice error" role="alert">{error}</p>}
          <button aria-disabled={submitting || !ingredients.length}>{submitting ? 'Preparing shopping results…' : 'Add Missing to List & Carts'}</button>
        </>}
      </form>}
    </div>
  </dialog>;
}
