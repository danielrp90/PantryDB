import { useLayoutEffect, useRef, useState } from 'react';
import { money, safeHttpsUrl, storeNames, type GrocerySummary, type Item, type Provider } from './api';
import { decisionFor, type Decisions } from './CartApproval';
import { WalmartCartAction } from './WalmartCartAction';

const stores = [
  { provider: 'azure_standard', url: 'https://www.azurestandard.com/cart' },
  { provider: 'kroger', url: 'https://www.kroger.com/cart' },
  { provider: 'whole_foods', url: 'https://www.amazon.com/alm/storefront?almBrandId=VUZHIFdob2xlIEZvb2Rz' },
] as const;
const purchaseLabel = 'Mark Purchased → Move to Pantry';

type CartEntry = { item: Item; description?: string; wholeFoodsUrl: string | null };
const itemCount = (count: number) => `${count} ${count === 1 ? 'item' : 'items'}`;

function cartEntry(item: Item, decisions: Decisions) {
  const decision = decisionFor(item, decisions);
  const match = decision?.status === 'approved' ? decision.match : undefined;
  const productUrl = safeHttpsUrl(item.product_url);
  const host = productUrl ? new URL(productUrl).hostname : '';
  const wholeFoodsUrl = host === 'amazon.com' || host === 'www.amazon.com' ? productUrl : null;
  const provider = match?.provider ?? (wholeFoodsUrl ? 'whole_foods' : undefined);
  return { provider, entry: { item, description: match?.description, wholeFoodsUrl } };
}

function ItemDetails({ item }: { item: Item }) {
  return <p>Qty {item.quantity}{item.size && ` · ${item.size}`}
    {item.price == null ? ' · No price' : ` · ${money(item.price)} each · ${money(Number(item.price) * Number(item.quantity))} total`}
  </p>;
}

export function Shopping({ items, summary, decisions, busy, onPurchase, onReviewItem }: {
  items: Item[]; summary: GrocerySummary; decisions: Decisions; busy: boolean;
  onPurchase: (item: Item, onError: (error: string) => void) => Promise<boolean>;
  onReviewItem: (item: Item) => void;
}) {
  const mounted = useRef(false);
  const purchasing = useRef(false);
  const [purchaseError, setPurchaseError] = useState('');
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function purchase(item: Item) {
    if (busy || purchasing.current) return;
    purchasing.current = true;
    setPurchaseError('');
    try {
      await onPurchase(item, (error) => { if (mounted.current) setPurchaseError(error); });
    } finally {
      purchasing.current = false;
    }
  }

  const carts: Record<Provider, CartEntry[]> = { azure_standard: [], kroger: [], whole_foods: [] };
  const unassigned: Item[] = [];
  for (const item of items) {
    const { provider, entry } = cartEntry(item, decisions);
    if (provider && Object.hasOwn(carts, provider)) carts[provider].push(entry);
    else unassigned.push(item);
  }

  return <div className="shopping">
    <div className="page-heading">
      <p className="eyebrow">THE CHECKOUT</p><h1>Shopping</h1>
      <p>Review your carts by store and see what’s still on your list.</p>
    </div>
    <section className="panel summary" aria-label="Estimated grocery total">
      <div><p className="eyebrow">ESTIMATED GROCERY TOTAL</p><strong className="total">{money(summary.estimated_total)}</strong></div>
      <p>{itemCount(items.length)} on your grocery list{summary.unpriced_items > 0 && ` · ${itemCount(summary.unpriced_items)} without prices`}</p>
    </section>
    {purchaseError && <p className="notice error" role="alert">{purchaseError}</p>}
    <div className="shopping-grid">
      {stores.map(({ provider, url }) => {
        const entries = carts[provider];
        const name = storeNames[provider];
        const storeUrl = safeHttpsUrl(url);
        const subtotal = entries.reduce((sum, { item }) => sum + Number(item.price ?? 0) * Number(item.quantity), 0);
        return <section key={provider} className="panel store-cart-card" aria-labelledby={`shop-${provider}`}>
          <h2 id={`shop-${provider}`}>{name} Cart</h2>
          <div className="subtotal"><span>{itemCount(entries.length)} · Estimated subtotal</span><strong>{money(subtotal)}</strong></div>
          {!entries.length && <p className="muted">No items assigned to {name}.</p>}
          {entries.some(({ item }) => item.price == null) && <p className="muted">Subtotal excludes items without a price.</p>}
          {entries.map(({ item, description, wholeFoodsUrl }) => <article className="cart-row" key={item.id} aria-label={item.name}>
            <h3>{item.name}</h3>
            {description && <p className="muted">{description}</p>}
            <ItemDetails item={item} />
            <div className="actions">
              {provider === 'whole_foods' && wholeFoodsUrl && <a href={wholeFoodsUrl} target="_blank" rel="noopener noreferrer"
                aria-label={`Open at Whole Foods: ${item.name}`}>Open at Whole Foods</a>}
              <button className="secondary" aria-disabled={busy} aria-label={`${purchaseLabel}: ${item.name}`}
                onClick={() => void purchase(item)}>{purchaseLabel}</button>
            </div>
          </article>)}
          {storeUrl && <div className="actions store-cart-link">
            <a href={storeUrl} target="_blank" rel="noopener noreferrer">Open {name} {provider === 'whole_foods' ? 'Store' : 'Cart'}</a>
          </div>}
        </section>;
      })}
      <WalmartCartAction items={items} />
    </div>
    <p className="muted shopping-note">Store links don’t transfer items to Azure Standard, Kroger, or Whole Foods.</p>
    {unassigned.length > 0 && <section className="panel" aria-labelledby="shop-unassigned">
      <h2 id="shop-unassigned">Unassigned / Manual</h2>
      <p className="muted">These items don’t have an approved store match for Azure Standard, Kroger, or Whole Foods.</p>
      {unassigned.map((item) => <article className="list-row" key={item.id} aria-label={item.name}>
        <div><h3>{item.name}</h3><ItemDetails item={item} /></div>
        <button className="secondary" aria-label={`Review for Cart: ${item.name}`} onClick={() => onReviewItem(item)}>Review for Cart</button>
      </article>)}
    </section>}
  </div>;
}
