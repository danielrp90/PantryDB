import { useLayoutEffect, useRef, useState } from 'react';
import { api, ApiError, errorMessage, money, safeAzureUrl, safeHttpsUrl, storeNames, type AzureCartPushResult, type GrocerySummary, type Item, type Provider } from './api';
import { decisionFor, type Decisions } from './CartApproval';
import { WalmartCartAction } from './WalmartCartAction';

const stores = [
  { provider: 'azure_standard', url: 'https://www.azurestandard.com/cart' },
  { provider: 'kroger', url: 'https://www.kroger.com/cart' },
  { provider: 'whole_foods', url: 'https://www.amazon.com/alm/storefront?almBrandId=VUZHIFdob2xlIEZvb2Rz' },
] as const;
const purchaseLabel = 'Mark Purchased → Move to Pantry';

type CartEntry = { item: Item; description?: string; productUrl: string | null };
const itemCount = (count: number) => `${count} ${count === 1 ? 'item' : 'items'}`;

function cartEntry(item: Item, decisions: Decisions) {
  const decision = decisionFor(item, decisions);
  const match = decision?.status === 'approved' ? decision.match : undefined;
  const productUrl = safeHttpsUrl(item.product_url);
  const host = productUrl ? new URL(productUrl).hostname : '';
  const wholeFoodsUrl = host === 'amazon.com' || host === 'www.amazon.com' ? productUrl : null;
  const provider = match?.provider ?? (wholeFoodsUrl ? 'whole_foods' : undefined);
  return { provider, entry: {
    item, description: match?.description,
    productUrl: provider === 'azure_standard' ? safeAzureUrl(productUrl)
      : provider === 'whole_foods' ? wholeFoodsUrl : null,
  } };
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
  const pushInFlight = useRef(false);
  const pushRequestId = useRef(0);
  const [pushing, setPushing] = useState(false);
  const [pushError, setPushError] = useState('');
  const [pushResult, setPushResult] = useState<AzureCartPushResult>();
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

  async function pushCart(entries: CartEntry[]) {
    if (!entries.length || pushInFlight.current) return;
    pushInFlight.current = true;
    const requestId = ++pushRequestId.current;
    setPushing(true);
    setPushError('');
    setPushResult(undefined);
    try {
      const result = await api<AzureCartPushResult>('/sync/azure-standard/cart/push', 'POST', {
        item_ids: entries.map(({ item }) => item.id),
      });
      if (mounted.current && requestId === pushRequestId.current) setPushResult(result);
    } catch (failure) {
      if (mounted.current && requestId === pushRequestId.current) {
        const detail = errorMessage(failure);
        const hint = failure instanceof ApiError && failure.status === 409 && !/already running|Settings\s*(?:->|→)\s*Azure Standard/i.test(detail)
          ? ' Sign in again in Settings → Azure Standard.' : '';
        setPushError(detail + hint);
      }
    } finally {
      if (requestId === pushRequestId.current) {
        pushInFlight.current = false;
        if (mounted.current) setPushing(false);
      }
    }
  }

  const carts: Record<Provider, CartEntry[]> = { azure_standard: [], kroger: [], whole_foods: [] };
  const pushedUrlByItemId = new Map(pushResult?.items.map(({ item_id, product_url }) => [item_id, product_url]));
  const unassigned: Item[] = [];
  for (const item of items) {
    const { provider, entry } = cartEntry(item, decisions);
    if (provider === 'azure_standard' && item.product_url == null) {
      entry.productUrl = safeAzureUrl(pushedUrlByItemId.get(item.id));
    }
    if (provider && Object.hasOwn(carts, provider)) carts[provider].push(entry);
    else unassigned.push(item);
  }

  const azureSignature = JSON.stringify(carts.azure_standard.map(({ item: { id, name, quantity, product_id } }) => [id, name, quantity, product_id]));
  useLayoutEffect(() => {
    pushRequestId.current++;
    pushInFlight.current = false;
    setPushing(false);
    setPushError('');
    setPushResult(undefined);
  }, [azureSignature]);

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
        const isAzure = provider === 'azure_standard';
        const pushedCartUrl = isAzure ? safeAzureUrl(pushResult?.cart_url) : null;
        const storeUrl = pushedCartUrl ?? safeHttpsUrl(url);
        const subtotal = entries.reduce((sum, { item }) => sum + Number(item.price ?? 0) * Number(item.quantity), 0);
        return <section key={provider} className="panel store-cart-card" aria-labelledby={`shop-${provider}`}>
          <h2 id={`shop-${provider}`}>{name} Cart</h2>
          <div className="subtotal"><span>{itemCount(entries.length)} · Estimated subtotal</span><strong>{money(subtotal)}</strong></div>
          {!entries.length && <p className="muted">No items assigned to {name}.</p>}
          {entries.some(({ item }) => item.price == null) && <p className="muted">Subtotal excludes items without a price.</p>}
          {entries.map(({ item, description, productUrl }) => <article className="cart-row" key={item.id} aria-label={item.name}>
            <h3>{item.name}</h3>
            {description && <p className="muted">{description}</p>}
            <ItemDetails item={item} />
            <div className="actions">
              {productUrl && <a href={productUrl} target="_blank" rel="noopener noreferrer"
                aria-label={`Open at ${name}: ${item.name}`}>Open at {name}</a>}
              <button className="secondary" aria-disabled={busy} aria-label={`${purchaseLabel}: ${item.name}`}
                onClick={() => void purchase(item)}>{purchaseLabel}</button>
            </div>
          </article>)}
          <div className={`actions store-cart-link${isAzure ? ' azure-cart-actions' : ''}`}>
            {isAzure && entries.length > 0 && <button type="button" aria-disabled={pushing} onClick={() => void pushCart(entries)}>
              Push to Azure Standard Cart
            </button>}
            {storeUrl && <a href={storeUrl} target="_blank" rel="noopener noreferrer">Open {name} {provider === 'whole_foods' ? 'Store' : 'Cart'}</a>}
          </div>
          {isAzure && <>
            {pushing && <p className="muted" role="status">Pushing to Azure Standard…</p>}
            {pushError && <p className="notice error" role="alert">{pushError}</p>}
            {pushResult && <div className="notice azure-cart-result">
              <p role="status">{pushResult.message}</p>
              {pushResult.items.length > 0 && <ul className="integration-results">
                {pushResult.items.map((row) => {
                  const label = row.reason === 'already_in_cart' ? 'Already in cart'
                    : row.status === 'pushed' ? 'Pushed' : row.status === 'updated' ? 'Updated' : 'Skipped';
                  return <li key={row.item_id}>{row.name ?? `Item #${row.item_id}`}: <strong className="setup-badge" data-status={label === 'Skipped' ? 'error' : 'ok'}>{label}</strong>
                    {label === 'Skipped' && row.message && ` — ${row.message}`}</li>;
                })}
              </ul>}
            </div>}
          </>}
        </section>;
      })}
      <WalmartCartAction items={items} />
    </div>
    <p className="muted shopping-note">Push approved Azure Standard items to your signed-in account cart. Kroger and Whole Foods are link-only.</p>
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
