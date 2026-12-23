import { useCallback, useEffect, useState } from 'react';
import { api, errorMessage, type GrocerySummary, type Item, type ListName, type User } from './api';
import { SignIn, useSession } from './Auth';
import { CartApproval, needsDecision, useCartDecisions } from './CartApproval';
import { Inventory } from './Inventory';
import { Meals, Recipes } from './Meals';
import { Settings } from './Settings';

const pages = ['Decisions', 'Grocery', 'Pantry', 'Recipes', 'Meal Planner', 'Settings'] as const;
type Page = typeof pages[number];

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
  const [page, setPage] = useState<Page>('Decisions');
  const [recipeSuggestionsPending, setRecipeSuggestionsPending] = useState(false);
  const [scheduleRecipe, setScheduleRecipe] = useState<number>();
  const [reviewItem, setReviewItem] = useState<number>();
  const lists = useLists();
  const cart = useCartDecisions(user.id, lists.data?.grocery);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = lists.data?.grocery.filter((item) => needsDecision(item, cart.decisions)).length;

  async function write(path: string, method: string, body?: unknown, afterSave?: () => void) {
    if (busy) return false;
    setError('');
    setBusy(true);
    try {
      await api(path, method, body);
      afterSave?.();
      await lists.refresh();
      return true;
    } catch (failure) {
      setError(errorMessage(failure));
      return false;
    } finally {
      setBusy(false);
    }
  }

  function changePage(next: Page) {
    setError('');
    setScheduleRecipe(undefined);
    setReviewItem(undefined);
    setPage(next);
  }

  function inventory(name: ListName) {
    if (!lists.data) return null;
    return <Inventory key={name} name={name} items={lists.data[name]} busy={busy}
      summary={name === 'grocery' ? lists.data.summary : undefined}
      write={(suffix, method, body) => write('/' + name + suffix, method, body)}
      review={name === 'grocery' ? (item) => {
        cart.setDecision(item, { status: 'review' });
        changePage('Decisions');
        setReviewItem(item.id);
      } : undefined} />;
  }

  return <>
    <header className="site-header">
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
        className={page === name ? 'active' : ''} onClick={() => changePage(name)}>
        {name}{name === 'Decisions' && pending != null && <span className="nav-count">{pending}</span>}
      </button>)}
    </nav>
    <main id="workspace" className="workspace">
      {error && <p className="notice error" role="alert">{error}</p>}
      {lists.failure && <div className="notice error" role="alert">{lists.failure} <button className="quiet" onClick={() => void lists.refresh()}>Retry lists</button></div>}
      {!lists.data && !lists.failure && ['Decisions', 'Grocery', 'Pantry'].includes(page) && <p role="status">Loading your lists…</p>}
      {lists.data && <div hidden={page !== 'Decisions'}><CartApproval items={lists.data.grocery}
        decisions={cart.decisions} setDecision={cart.setDecision} busy={busy} reviewItem={reviewItem}
        write={(suffix, method, body, afterSave) => write('/grocery' + suffix, method, body, afterSave)} /></div>}
      {page === 'Grocery' && inventory('grocery')}
      {page === 'Pantry' && inventory('pantry')}
      {(page === 'Recipes' || recipeSuggestionsPending) && <div hidden={page !== 'Recipes'}>
        <Recipes refreshLists={lists.refresh} onSuggestionsPending={setRecipeSuggestionsPending} onSchedule={(id) => {
          changePage('Meal Planner'); setScheduleRecipe(id);
        }} />
      </div>}
      {page === 'Meal Planner' && <Meals refreshLists={lists.refresh} recipeId={scheduleRecipe} />}
      {page === 'Settings' && <Settings refreshLists={lists.refresh} />}
    </main>
    <footer>PantryDB <span>·</span> Keep a good kitchen.</footer>
  </>;
}
