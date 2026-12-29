import { useLayoutEffect, useRef, useState } from 'react';
import { api, errorMessage, money, safeHttpsUrl, type Item, type WalmartCartSkipReason, type WalmartGroceryCartResult } from './api';

const skippedReasons: Record<WalmartCartSkipReason, string> = {
  no_walmart_item_id: 'No Walmart product match. Look this item up on Walmart.',
  invalid_quantity: 'Walmart needs a whole-number quantity from 1 to 99.',
  cart_limit: 'Adding this item would exceed Walmart’s cart limits.',
};

export function WalmartCartAction({ items }: { items: Item[] }) {
  const key = JSON.stringify(items.map(({ id, name, quantity, product_id }) => [id, name, quantity, product_id]));
  return <WalmartCartPreview key={key} items={items} />;
}

function WalmartCartPreview({ items }: { items: Item[] }) {
  const [cart, setCart] = useState<WalmartGroceryCartResult>();
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);
  const mounted = useRef(false);
  const cartUrl = safeHttpsUrl(cart?.cart_url);
  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  async function prepareCart() {
    if (pending.current) return;
    pending.current = true;
    setLoading(true);
    setCart(undefined);
    setError('');
    try {
      const result = await api<WalmartGroceryCartResult>('/integrations/walmart/cart-link/from-grocery', 'POST');
      if (mounted.current) setCart(result);
    } catch (failure) {
      if (mounted.current) setError(errorMessage(failure));
    } finally {
      pending.current = false;
      if (mounted.current) setLoading(false);
    }
  }

  const prices = new Map(items.map(({ id, price }) => [id, price]));
  return <section className="panel stack store-cart-card" aria-labelledby="walmart-cart">
    <h2 id="walmart-cart">Walmart Cart</h2>
    <p className="muted">Review which grocery items can go into your Walmart cart before opening the link.</p>
    <div className="actions"><button aria-disabled={loading} onClick={() => void prepareCart()}>
      {loading ? 'Preparing Walmart cart…' : 'Open Walmart Cart'}
    </button></div>
    {error && <p className="notice error" role="alert">{error}</p>}
    {cart && <div className="stack">
      <p className="notice" role="status">{cart.included_items.length
        ? `${cart.included_items.length} ${cart.included_items.length === 1 ? 'grocery item' : 'grocery items'} included. ${cart.skipped_items.length} skipped.`
        : 'No grocery items could be added to a Walmart cart.'}</p>
      {cart.included_items.length > 0 && <div>
        <h3>Included in the cart</h3>
        <ul className="integration-results">{cart.included_items.map((item) => {
          const price = prices.get(item.grocery_item_id);
          return <li key={item.grocery_item_id}>{item.name} · Qty {item.quantity}
            {price != null && ` · ${money(price)} each · ${money(Number(price) * item.quantity)} total`}
          </li>;
        })}</ul>
      </div>}
      {cart.skipped_items.length > 0 && <div>
        <h3>Skipped — add these manually</h3>
        <ul className="integration-results">{cart.skipped_items.map((item) =>
          <li key={item.grocery_item_id}><strong>{item.name}:</strong> {skippedReasons[item.reason]}</li>)}</ul>
      </div>}
      {cart.cart_url !== null && !cartUrl && <p className="notice error" role="alert">The Walmart cart link is not a valid HTTPS URL and can’t be opened.</p>}
      {cartUrl && <div className="actions"><a href={cartUrl} target="_blank" rel="noopener noreferrer">Continue to Walmart</a></div>}
    </div>}
  </section>;
}
