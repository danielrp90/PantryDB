import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { api, errorMessage, type GrocerySummary, type Item, type ListName, type User } from './api';
import { SignIn, useSession } from './Auth';
import { CartApproval, needsDecision, useCartDecisions } from './CartApproval';
import { Inventory } from './Inventory';
import { Recipes } from './Meals';
import { Settings } from './Settings';
import { Shopping } from './Shopping';

const pages = ['Decisions', 'Grocery', 'Pantry', 'Recipes', 'Shopping', 'Settings'] as const;
type Page = typeof pages[number];

const navPaths: Record<Page, string> = {
  Decisions: 'M4 10h16l-2 10H6L4 10Zm3 0 3-6m7 6-3-6m-5 11 2 2 4-4',
  Grocery: 'M7 8h10l2 12H5L7 8Zm2 2V7a3 3 0 0 1 6 0v3',
  Pantry: 'M5 4h14v16H5zM5 12h14M9 8h6m-6 8h6',
  Recipes: 'M12 6v14m0-14C9 4 6 4 3 5v14c3-1 6-1 9 1 3-2 6-2 9-1V5c-3-1-6-1-9 1Z',
  Shopping: 'M2 3h3l3 12h11l3-8H6m3 12a1 1 0 1 0 0 2 1 1 0 0 0 0-2Zm9 0a1 1 0 1 0 0 2 1 1 0 0 0 0-2Z',
  Settings: 'M4 6h5m4 0h7M4 12h10m4 0h2M4 18h2m4 0h10M9 4v4m5 2v4m-8 2v4',
};

function useLists() {
  const [data, setData] = useState<{ grocery: Item[]; pantry: Item[]; summary: GrocerySummary }>();
  const [failure, setFailure] = useState('');
  const refresh = useCallback(async () => {
    try {
      const [grocery, pantry, summary] = await Promise.all([
        api<Item[]>('/grocery'), api<Item[]>('/pantry'), api<GrocerySummary>('/grocery/summary'),
      ]);
      setData({ grocery, pantry, summary });
      setFailure('');
    } catch (error) {
      setFailure(errorMessage(error));
    }
  }, []);
  useEffect(() => { void refresh(); }, [refresh]);
  return { data, failure, refresh };
}

export function App() {
  const session = useSession();
  if (session.error) return <main className="signin"><div className="signin-card">
    <h1>PantryDB</h1><p role="alert">{session.error}</p><button onClick={session.retry}>Retry</button>
  </div></main>;
  if (session.user === undefined) return <main className="signin"><p role="status">Opening the kitchen ledger…</p></main>;
  if (!session.user) return <SignIn onLogin={session.setUser} />;
  return <Kitchen key={session.user.id} user={session.user} onLogout={() => session.setUser(null)} />;
}

function Kitchen({ user, onLogout }: { user: User; onLogout: () => void }) {
  const [destination, setDestination] = useState<{ page: Page; aiSetup?: boolean } | undefined>(() => {
    const query = new URLSearchParams(window.location.search);
    return query.has('tasks') || query.has('gmail') ? { page: 'Settings' } : undefined;
  });
  const page = destination?.page ?? 'Decisions';
  const header = useRef<HTMLElement>(null);
  const workspace = useRef<HTMLElement>(null);
  const [recipesVisited, setRecipesVisited] = useState(false);
  const [reviewItem, setReviewItem] = useState<number>();
  const lists = useLists();
  const cart = useCartDecisions(user.id, lists.data?.grocery);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = lists.data?.grocery.filter((item) => needsDecision(item, cart.decisions)).length;

  useLayoutEffect(() => {
    if (!destination || reviewItem !== undefined) return;
    if (destination.aiSetup) {
      const heading = workspace.current?.querySelector<HTMLElement>('#ai-setup');
      heading?.focus({ preventScroll: true });
      heading?.scrollIntoView?.({ block: 'start' });
      return;
    }
    workspace.current?.focus({ preventScroll: true });
    header.current?.scrollIntoView?.({ block: 'start' });
  }, [destination, reviewItem]);

  async function write(path: string, method: string, body?: unknown, afterSave?: () => void, onError: (message: string) => void = setError) {
    if (busy) return false;
    setError('');
    setBusy(true);
    try {
      await api(path, method, body);
      afterSave?.();
      await lists.refresh();
      return true;
    } catch (failure) {
      onError(errorMessage(failure));
      return false;
    } finally {
      setBusy(false);
    }
  }

  function changePage(next: Page, aiSetup = false) {
    if (next === 'Recipes') setRecipesVisited(true);
    setError('');
    setReviewItem(undefined);
    setDestination({ page: next, aiSetup });
  }

  function reviewForCart(item: Item) {
    cart.setDecision(item, { status: 'review' });
    changePage('Decisions');
    setReviewItem(item.id);
  }

  function inventory(name: ListName) {
    if (!lists.data) return null;
    return <Inventory key={name} name={name} items={lists.data[name]} busy={busy} isActive={page === (name === 'pantry' ? 'Pantry' : 'Grocery')}
      refreshLists={lists.refresh} onOpenAiSettings={() => changePage('Settings', true)}
      summary={name === 'grocery' ? lists.data.summary : undefined}
      write={(suffix, method, body) => write('/' + name + suffix, method, body)}
      review={name === 'grocery' ? reviewForCart : undefined} />;
  }

  return <>
    <header className="site-header" ref={header}>
      <a href="#workspace" className="brand"><span aria-hidden="true" className="brand-mark">P</span>
        <span>PantryDB<small>THE KITCHEN LEDGER</small></span></a>
      <div className="account"><span>{user.name || user.email}</span>
        <button className="quiet" disabled={busy} onClick={() => {
          setError('');
          setBusy(true);
          api('/auth/logout', 'POST').then(onLogout).catch((failure) => {
            setError(errorMessage(failure)); setBusy(false);
          });
        }}>Sign out</button>
      </div>
    </header>
    <nav className="navigation" aria-label="Kitchen">
      {pages.map((name) => <button key={name} aria-current={page === name ? 'page' : undefined}
        aria-label={name === 'Decisions' && pending != null ? `Decisions ${pending}` : name}
        className={page === name ? 'active' : ''} onClick={() => changePage(name)}>
        <svg className="nav-icon" aria-hidden="true" viewBox="0 0 24 24" fill="none"
          stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round">
          <path d={navPaths[name]} />
        </svg>
        <span className="nav-label">{name}</span>
        {name === 'Decisions' && pending != null && (
          <span className="nav-count" aria-hidden="true">{pending > 99 ? '99+' : pending}</span>
        )}
      </button>)}
    </nav>
    <main id="workspace" className="workspace" ref={workspace} tabIndex={-1}>
      {error && <p className="notice error" role="alert">{error}</p>}
      {lists.failure && <div className="notice error" role="alert">{lists.failure} <button className="quiet" onClick={() => void lists.refresh()}>Retry lists</button></div>}
      {!lists.data && !lists.failure && ['Decisions', 'Grocery', 'Pantry', 'Shopping'].includes(page) && <p role="status">Loading your lists…</p>}
      {lists.data && <div hidden={page !== 'Decisions'}><CartApproval items={lists.data.grocery}
        decisions={cart.decisions} setDecision={cart.setDecision} busy={busy} reviewItem={reviewItem}
        write={(suffix, method, body, afterSave) => write('/grocery' + suffix, method, body, afterSave)} /></div>}
      {page === 'Grocery' && inventory('grocery')}
      {lists.data && inventory('pantry')}
      {recipesVisited && <div hidden={page !== 'Recipes'}>
        <Recipes refreshLists={lists.refresh} isActive={page === 'Recipes'} onOpenAiSettings={() => changePage('Settings', true)} />
      </div>}
      {page === 'Shopping' && lists.data && <Shopping items={lists.data.grocery} summary={lists.data.summary}
        decisions={cart.decisions} busy={busy} onReviewItem={reviewForCart}
        onPurchase={(item, onError) => write(`/grocery/${item.id}/check`, 'POST', undefined, () => cart.setDecision(item), onError)} />}
      {page === 'Settings' && <Settings refreshLists={lists.refresh} />}
    </main>
    <footer>PantryDB <span>·</span> Keep a good kitchen.</footer>
  </>;
}
