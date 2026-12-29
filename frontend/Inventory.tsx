import { useRef, useState, type FormEvent } from 'react';
import { money, safeHttpsUrl, storeNames, unitMoney, type GrocerySummary, type Item, type ItemInput, type ListName } from './api';
import { PhotoScanner } from './PhotoScanner';
import { WalmartCartAction } from './WalmartCartAction';

const productLinkLabels: Record<string, string> = {
  'amazon.com': 'Amazon Whole Foods', 'www.amazon.com': 'Amazon Whole Foods',
  'azurestandard.com': storeNames.azure_standard, 'www.azurestandard.com': storeNames.azure_standard,
};

export function ItemForm({ item, busy, onSave, onCancel }: {
  item?: Item; busy: boolean; onSave: (item: ItemInput & { product_id?: null }) => Promise<boolean>; onCancel?: () => void;
}) {
  const saving = useRef(false);
  const dirty = useRef(false);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || saving.current) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const value = (key: string) => String(fields.get(key) ?? '').trim();
    const name = value('name');
    const renamed = item !== undefined && name.toLowerCase().split(/\s+/).join(' ') !== item.simple_id;
    const price = value('price');
    const size = value('size');
    const unitPrice = value('unit_price');
    const priceChanged = (price ? Number(price) : null) !== (item?.price == null ? null : Number(item.price));
    const sizeChanged = (size || null) !== (item?.size?.trim() || null);
    const unitPriceChanged = (unitPrice ? Number(unitPrice) : null) !== (item?.unit_price == null ? null : Number(item.unit_price));
    const unlink = item?.product_id != null && (renamed || priceChanged || sizeChanged || unitPriceChanged);
    saving.current = true;
    try {
      dirty.current = false;
      const saved = await onSave({
        name, category: value('category') || 'Uncategorized', quantity: value('quantity'),
        price: price && (!renamed || priceChanged) ? price : null,
        size: size && (!renamed || sizeChanged) ? size : null,
        unit_price: unitPrice && (!renamed || unitPriceChanged) ? unitPrice : null,
        ...(unlink ? { product_id: null } : {}),
      });
      if (saved && !item && !dirty.current) form.reset();
    } finally {
      saving.current = false;
    }
  }
  return <form className="form-grid" onSubmit={submit} onInput={() => { dirty.current = true; }}>
    <label>Item name<input name="name" defaultValue={item?.name} maxLength={200} required /></label>
    <label>Category<input name="category" defaultValue={item?.category} placeholder="Uncategorized" maxLength={120} /></label>
    <label>Quantity<input name="quantity" type="number" min="0.001" step="0.001" defaultValue={item?.quantity ?? 1} required /></label>
    <label>Price<input name="price" type="number" min="0" step="0.01" defaultValue={item?.price ?? ''} /></label>
    <label>Package size<input name="size" defaultValue={item?.size ?? ''} maxLength={80} placeholder="e.g. 16 oz" /></label>
    <label>Unit price<input name="unit_price" type="number" min="0" step="0.000001" defaultValue={item?.unit_price ?? ''} /></label>
    <div className="actions">
      <button disabled={Boolean(item) && busy} aria-disabled={!item && busy}>{item ? 'Save changes' : 'Add item'}</button>
      {onCancel && <button type="button" className="quiet" onClick={onCancel}>Cancel</button>}
    </div>
  </form>;
}

export function Inventory({ name, items, summary, busy, isActive, write, review, refreshLists, onOpenAiSettings }: {
  name: ListName; items: Item[]; summary?: GrocerySummary; busy: boolean; isActive: boolean;
  write: (suffix: string, method: string, body?: unknown) => Promise<boolean>;
  review?: (item: Item) => void;
  refreshLists: () => Promise<void>; onOpenAiSettings: () => void;
}) {
  const [query, setQuery] = useState('');
  const [editing, setEditing] = useState<number>();
  const grocery = name === 'grocery';
  const filtered = items.filter((item) => `${item.name} ${item.category}`.toLowerCase().includes(query.trim().toLowerCase()));
  const categories = new Map<string, Item[]>();
  for (const item of filtered) categories.set(item.category, [...(categories.get(item.category) ?? []), item]);

  return <>
    {isActive && <div className="page-heading">
      <p className="eyebrow">{grocery ? 'THE SHOPPING LIST' : 'THE CUPBOARD'}</p>
      <h1>{grocery ? 'Grocery List' : 'Pantry Inventory'}</h1>
      <p>{grocery ? 'Keep track of what you need and what it might cost.' : 'See what’s on hand and send running-low items to the grocery list.'}</p>
    </div>}
    {summary && <section className="panel summary" aria-label="Grocery cost estimate">
      <div><p className="eyebrow">ESTIMATED TOTAL</p><strong className="total">{money(summary.estimated_total)}</strong></div>
      <div><p>{summary.unpriced_items} unpriced {summary.unpriced_items === 1 ? 'item' : 'items'}</p>
        <ul className="pills">{Object.entries(summary.categories).map(([category, cost]) => <li key={category}>{category} · {money(cost)}</li>)}</ul>
      </div>
    </section>}
    {!grocery && <PhotoScanner isActive={isActive} onSaved={refreshLists} onOpenSettings={onOpenAiSettings} />}
    {isActive && <>
    {grocery && <WalmartCartAction items={items} />}
    <section className="panel"><h2>Add to {grocery ? 'grocery' : 'pantry'}</h2>
      <ItemForm busy={busy} onSave={(item) => write('', 'POST', item)} />
    </section>
    {!grocery && <label className="filter">Search pantry<input type="search" value={query} onChange={(event) => setQuery(event.target.value)} /></label>}
    {!categories.size && <p className="empty">{items.length ? 'No items match your search.' : 'This list is empty.'}</p>}
    {[...categories].sort(([a], [b]) => a.localeCompare(b)).map(([category, entries]) => <section className="panel" key={category}>
      <h2>{category}</h2>
      {entries.map((item) => {
        const productUrl = safeHttpsUrl(item.product_url);
        const store = productUrl ? productLinkLabels[new URL(productUrl).hostname] : undefined;
        return <article className="list-row" key={item.id} aria-label={item.name}>
          <div><h3>{item.name}</h3><p className="muted">Qty {item.quantity}{item.size ? ` · ${item.size}` : ''}{item.price != null ? ` · ${money(item.price)} each` : ' · No price'}{item.unit_price != null ? ` · ${unitMoney(item.unit_price)} unit price` : ''}</p>
            {productUrl && store && <a className="catalog-link" href={productUrl} target="_blank" rel="noopener noreferrer"
              aria-label={`Open ${item.name} at ${store}`}>{store}</a>}
          </div>
          {editing === item.id ? <ItemForm item={item} busy={busy} onCancel={() => setEditing(undefined)} onSave={async (update) => {
            const saved = await write('/' + item.id, 'PATCH', update);
            if (saved) setEditing(undefined);
            return saved;
          }} /> : <div className="actions">
            {review && <button className="secondary" disabled={busy} onClick={() => review(item)}>Review for Cart</button>}
            <button className="secondary" disabled={busy} onClick={() => void write('/' + item.id + '/check', 'POST')}>
              {grocery ? 'Check off → Pantry' : 'Running Low → Grocery'}
            </button>
            {grocery && <button className="quiet" disabled={busy} onClick={() => void write('/' + item.id + '/enrich', 'POST')}>Enrich</button>}
            <button className="quiet" disabled={busy} onClick={() => setEditing(item.id)}>Edit</button>
            <button className="danger quiet" disabled={busy} onClick={() => void write('/' + item.id, 'DELETE')}>Delete</button>
          </div>}
        </article>;
      })}
    </section>)}
    </>}
  </>;
}
