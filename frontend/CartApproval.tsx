import { useEffect, useRef, useState, type FormEvent } from 'react';
import {
  api, ApiError, errorMessage, money, safeAzureUrl, safeHttpsUrl, storeNames, unitMoney,
  type Item, type Product, type Recommendation,
} from './api';
import { suggestionUnavailableMessage } from './suggestionFeedback';

export type Decision =
  | { status: 'review' | 'skipped' }
  | { status: 'approved'; match?: Pick<Product, 'description' | 'provider'>; productId?: number | null };
type StoredDecision = Decision & { simpleId: string };
export type Decisions = Record<number, StoredDecision | undefined>;

export function decisionFor(item: Item, decisions: Decisions) {
  const decision = decisions[item.id];
  if (decision?.simpleId !== item.simple_id) return undefined;
  if (decision.status === 'approved' && (decision.match || decision.productId !== undefined)
    && decision.productId !== item.product_id) return undefined;
  return decision;
}

export function needsDecision(item: Item, decisions: Decisions) {
  const decision = decisionFor(item, decisions);
  return decision ? decision.status === 'review' : item.price == null || item.product_id == null;
}

export function useCartDecisions(account: number, items?: Item[]) {
  const key = `pantrydb.cart-decisions.${account}`;
  const [decisions, setDecisions] = useState<Decisions>(() => {
    try { return JSON.parse(localStorage.getItem(key) ?? '{}') ?? {}; }
    catch { return {}; }
  });
  useEffect(() => {
    if (!items) return;
    setDecisions((previous) => {
      const live = items.filter((item) => decisionFor(item, previous));
      return live.length === Object.keys(previous).length
        ? previous : Object.fromEntries(live.map(({ id }) => [id, previous[id]]));
    });
  }, [items]);
  useEffect(() => {
    try { localStorage.setItem(key, JSON.stringify(decisions)); }
    catch { /* Storage may be unavailable in private browsers. */ }
  }, [decisions, key]);
  return {
    decisions,
    setDecision: (item: Item, decision?: Decision) => setDecisions((previous) => {
      const next = { ...previous };
      if (decision) next[item.id] = { ...decision, simpleId: item.simple_id };
      else delete next[item.id];
      return next;
    }),
  };
}

type MatchState = {
  products: Product[]; recommendations: Recommendation[]; phase: 'idle' | 'searching' | 'ranking'; notice: string;
};
const emptyMatch: MatchState = { products: [], recommendations: [], phase: 'idle', notice: '' };
const candidateName = (product: Product) => product.description.trim().slice(0, 200);
const offer = (price: NonNullable<Product['sale_price']>, quantity?: number | null) =>
  quantity != null && quantity > 1 ? `${quantity} for ${money(price)}` : money(price);
const itemKey = (item: Item) => `${item.id}:${item.simple_id}`;
type Write = (suffix: string, method: string, body?: unknown, afterSave?: () => void) => Promise<boolean>;

export function CartApproval({ items, decisions, setDecision, busy, reviewItem, write }: {
  items: Item[]; decisions: Decisions; setDecision: (item: Item, decision?: Decision) => void;
  busy: boolean; reviewItem?: number; write: Write;
}) {
  const [matches, setMatches] = useState<Record<string, MatchState | undefined>>({});
  const inFlight = useRef(new Set<string>());
  const queue = items.filter((item) => needsDecision(item, decisions));
  const approved = items.filter((item) => decisionFor(item, decisions)?.status === 'approved');
  const finding = busy || queue.some((item) => (matches[itemKey(item)] ?? emptyMatch).phase !== 'idle');
  const subtotal = approved.reduce((sum, item) => sum + Number(item.price ?? 0) * Number(item.quantity), 0);
  useEffect(() => {
    if (reviewItem !== undefined) document.getElementById(`review-item-${reviewItem}`)?.focus();
  }, [reviewItem]);

  async function findMatches(item: Item) {
    const key = itemKey(item);
    if (inFlight.current.has(key)) return;
    inFlight.current.add(key);
    try { await loadMatches(item, key); }
    finally { inFlight.current.delete(key); }
  }

  async function loadMatches(item: Item, key: string) {
    const update = (state: MatchState) => setMatches((current) => ({ ...current, [key]: state }));
    update({ ...emptyMatch, phase: 'searching' });
    let products: Product[];
    try { products = await api<Product[]>('/products/search', 'POST', { term: item.name }); }
    catch (failure) {
      update({ ...emptyMatch, notice: failure instanceof ApiError && failure.status === 503
        ? `The store catalog is unavailable. ${failure.message}`
        : errorMessage(failure) });
      return;
    }
    if (!products.length) {
      update({ ...emptyMatch, notice: 'No store matches found. You can enter a price and size manually.' });
      return;
    }
    update({ ...emptyMatch, products, phase: 'ranking' });
    const finishRanking = (state: MatchState) => setMatches((current) => ({
      ...current, [key]: current[key]?.products === products ? state : undefined,
    }));
    try {
      const candidates = [...new Set(products.map(candidateName).filter(Boolean))].slice(0, 100);
      const recommendations = candidates.length ? await api<Recommendation[]>('/suggestions/items', 'POST', {
        candidates, source: products[0].provider,
      }) : [];
      finishRanking({ ...emptyMatch, products, recommendations, notice: recommendations.length
        ? '' : 'No AI recommendations. You can still select a store match.' });
    } catch (failure) {
      finishRanking({ ...emptyMatch, products, notice: suggestionUnavailableMessage(failure, 'select a store match')
        ?? `Recommendations could not load. ${errorMessage(failure)}` });
    }
  }

  function finish(item: Item, decision?: Decision) {
    setDecision(item, decision);
    setMatches((current) => {
      const key = itemKey(item);
      const phase = current[key]?.phase;
      return { ...current, [key]: phase === 'ranking' ? { ...emptyMatch, phase } : undefined };
    });
  }

  return <>
    <div className="page-heading">
      <p className="eyebrow">THE SHOPPING COUNTER</p>
      <h1>Cart Decisions</h1>
      <p>Compare store matches and choose what goes in your PantryDB cart. Nothing is ordered from a store.</p>
    </div>
    <div className="decision-grid">
      <section aria-labelledby="pending-title">
        <div className="section-heading"><div><p className="eyebrow">YOUR CALL</p><h2 id="pending-title">Needs review</h2></div>
          <button className="secondary" disabled={!queue.length} aria-disabled={finding}
            onClick={() => { if (!finding) void Promise.all(queue.map(findMatches)); }}>Review All</button>
        </div>
        {!queue.length && <p className="empty">You’re all caught up. Send an item here from the Grocery List whenever you’d like to review it.</p>}
        {queue.map((item) => <DecisionCard key={itemKey(item)} item={item} result={matches[itemKey(item)] ?? emptyMatch}
          busy={busy} onFind={() => void findMatches(item)}
          onApprove={(fields, match) => {
            const productId = match?.product_id ?? null;
            return write('/' + item.id, 'PATCH', {
              ...fields, product_id: productId,
            }, () => finish(item, { status: 'approved', match, productId }));
          }}
          onSkip={() => finish(item, { status: 'skipped' })}
          onRemove={() => void write('/' + item.id, 'DELETE', undefined, () => finish(item))} />)}
      </section>
      <section className="panel cart-panel" aria-labelledby="approved-title">
        <p className="eyebrow">READY FOR YOUR SHOP</p><h2 id="approved-title">Approved Cart</h2>
        <div className="subtotal"><span>Subtotal</span><strong>{money(subtotal)}</strong></div>
        {!approved.length && <p className="muted">No approved items yet.</p>}
        {approved.some(({ price }) => price == null) && <p className="muted">Subtotal excludes items without a price.</p>}
        {approved.map((item) => {
          const decision = decisionFor(item, decisions);
          const match = decision?.status === 'approved' && decision.match;
          return <article className="cart-row" key={item.id} aria-label={item.name}>
            <h3>{item.name}</h3>
            {match && <p className="muted">{match.description} · {storeNames[match.provider]}</p>}
            <p>Qty {item.quantity} · {item.price == null ? 'No price' : money(Number(item.price) * Number(item.quantity))}</p>
            <button className="secondary" disabled={busy} onClick={() => void write('/' + item.id + '/check', 'POST', undefined, () => finish(item))}>
              Mark Purchased → Move to Pantry
            </button>
          </article>;
        })}
      </section>
    </div>
  </>;
}

type ApprovalFields = Partial<Pick<Item, 'price' | 'size' | 'unit_price' | 'category'>>;
function DecisionCard({ item, result, busy, onFind, onApprove, onSkip, onRemove }: {
  item: Item; result: MatchState; busy: boolean; onFind: () => void;
  onApprove: (fields: ApprovalFields, match?: Product) => Promise<boolean>; onSkip: () => void; onRemove: () => void;
}) {
  const [selection, setSelection] = useState('');
  const [manual, setManual] = useState(false);
  const actionsDisabled = busy || result.phase === 'searching';
  const finding = busy || result.phase !== 'idle';
  const keyFor = (product: Product) => product.provider + ':' + product.provider_product_id;
  const rank = (product: Product) => result.recommendations.findIndex(({ item: name }) => name === candidateName(product));
  const products = [...result.products].sort((a, b) => (rank(a) === -1 ? Infinity : rank(a)) - (rank(b) === -1 ? Infinity : rank(b)));
  const selected = products.find((product) => keyFor(product) === selection);

  function approveManual(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const value = (key: string) => String(fields.get(key) ?? '').trim() || null;
    void onApprove({ price: value('price'), size: value('size'), unit_price: value('unit_price') });
  }

  return <article id={`review-item-${item.id}`} tabIndex={-1} className="panel decision-card" aria-label={item.name}>
    <div className="section-heading">
      <div><p className="eyebrow">{item.category} · QTY {item.quantity}</p><h3>{item.name}</h3></div>
      <button className="secondary" aria-label={`Find Store Matches for ${item.name}`} aria-disabled={finding}
        onClick={() => { if (!finding) onFind(); }}>Find Store Matches</button>
    </div>
    {result.phase !== 'idle' && <p className="notice" role="status">{result.phase !== 'searching'
      ? 'Ranking store matches… The local model can take a minute or two.'
      : 'Looking up store matches…'}</p>}
    {result.notice && <p className="notice" role="status">{result.notice}</p>}
    {!!products.length && <fieldset>
      <legend>Choose a store product</legend>
      <div className="products">{products.map((product) => {
        const recommendation = result.recommendations[rank(product)];
        const wholeFoods = product.provider === 'whole_foods';
        const productUrl = product.provider === 'azure_standard' ? safeAzureUrl(product.product_url)
          : wholeFoods ? safeHttpsUrl(product.product_url) : null;
        const store = storeNames[product.provider];
        return <div className="product-card" key={keyFor(product)}>
          <label className="product">
            <input type="radio" name={`product-${item.id}`} checked={selection === keyFor(product)}
              onChange={() => { setSelection(keyFor(product)); setManual(false); }} />
            <span>
              <span className="product-title">{product.description}</span>
              {wholeFoods && product.brand && <span className="muted">{product.brand}</span>}
              <span className="pills"><span>{storeNames[product.provider]}</span><span>{product.stock_status.replaceAll('_', ' ')}</span>
                {recommendation && <span className="recommended">AI Recommended</span>}</span>
              {wholeFoods && <>
                {product.regular_price != null && <span className="product-price">Regular: {money(product.regular_price)}</span>}
                {product.sale_price != null && <span className="product-price">Sale: {offer(product.sale_price, product.sale_quantity)}</span>}
                {product.prime_price != null && <span className="product-price">Prime: {offer(product.prime_price, product.prime_quantity)}</span>}
              </>}
              <span className="product-price">{product.price == null ? 'No price' : `${wholeFoods ? 'Single-item: ' : ''}${money(product.price)}`}
                {product.size && ` · ${product.size}`}{product.unit_price != null && ` · ${unitMoney(product.unit_price)}${product.size_unit ? '/' + product.size_unit : ' unit price'}`}
              </span>
              {recommendation?.reason && <span className="muted">{recommendation.reason}</span>}
            </span>
          </label>
          {productUrl && <a className="catalog-link product-link" href={productUrl}
            target="_blank" rel="noopener noreferrer" aria-label={`Open at ${store}: ${product.description} (match for ${item.name})`}>
            Open at {store}
          </a>}
        </div>;
      })}</div>
    </fieldset>}
    {manual && <form className="form-grid" onSubmit={approveManual}>
      <label>Manual price<input name="price" type="number" min="0" step="0.01" defaultValue={item.price ?? ''} /></label>
      <label>Package size<input name="size" maxLength={80} defaultValue={item.size ?? ''} /></label>
      <label>Manual unit price<input name="unit_price" type="number" min="0" step="0.000001" defaultValue={item.unit_price ?? ''} /></label>
      <div className="actions"><button disabled={actionsDisabled}>Approve for Cart</button></div>
    </form>}
    <div className="actions decision-actions">
      {!manual && <button disabled={actionsDisabled || !selected} onClick={() => {
        if (selected) void onApprove({ price: selected.price, size: selected.size, unit_price: selected.unit_price, category: selected.category }, selected);
      }}>Approve for Cart</button>}
      <button className="quiet" disabled={actionsDisabled} onClick={() => setManual(!manual)}>{manual ? 'Close manual entry' : 'Enter price / size manually'}</button>
      <button className="quiet" disabled={actionsDisabled} onClick={onSkip}>Skip / Keep Manual</button>
      <button className="danger quiet" disabled={actionsDisabled} onClick={onRemove}>Remove</button>
    </div>
  </article>;
}
