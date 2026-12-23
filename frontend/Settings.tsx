import { useEffect, useState, type FormEvent } from 'react';
import { api, errorMessage, storeNames, type KeepConfig, type KeepLists, type Provider } from './api';

export function Settings({ refreshLists }: { refreshLists: () => Promise<void> }) {
  const [provider, setProvider] = useState<Provider>();
  const [keep, setKeep] = useState<KeepConfig>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [providerError, setProviderError] = useState('');
  const [keepError, setKeepError] = useState('');

  useEffect(() => {
    let active = true;
    api<{ provider: Provider }>('/settings/grocery-provider').then((value) => {
      if (active) setProvider(value.provider);
    }).catch((failure) => { if (active) setProviderError(errorMessage(failure)); });
    api<KeepConfig>('/sync/keep/config').then((value) => {
      if (active) setKeep(value);
    }).catch((failure) => { if (active) setKeepError(errorMessage(failure)); });
    return () => { active = false; };
  }, []);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    setNotice('');
    try { await action(); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  function saveTitles(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const lists = Object.fromEntries(['pantry', 'grocery', 'mains'].map((name) => [name, String(fields.get(name)).trim()])) as KeepLists;
    void run(async () => {
      setKeep(await api<KeepConfig>('/sync/keep/config', 'PUT', lists));
      setNotice('Google Keep list titles saved.');
    });
  }

  return <>
    <div className="page-heading"><p className="eyebrow">MAKE IT YOURS</p><h1>Settings &amp; Sync</h1><p>Choose your preferred store and configure Google Keep list sync.</p></div>
    {error && <p className="notice error" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    <section className="panel stack"><h2>Default grocery store</h2>
      {providerError && <p className="notice error" role="alert">{providerError}</p>}
      {!provider && !providerError && <p role="status">Loading store setting…</p>}
      {provider && <form className="form-grid" onSubmit={(event) => {
        event.preventDefault();
        const next = new FormData(event.currentTarget).get('provider');
        void run(async () => {
          const saved = await api<{ provider: Provider }>('/settings/grocery-provider', 'PUT', { provider: next });
          setProvider(saved.provider);
          setNotice(`Default store set to ${storeNames[saved.provider]}.`);
        });
      }}>
        <label>Default store<select name="provider" defaultValue={provider}>
          {Object.entries(storeNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <div className="actions"><button disabled={busy}>Save store</button></div>
      </form>}
    </section>
    <section className="panel stack"><h2>Google Keep</h2>
      {keepError && <p className="notice error" role="alert">{keepError}</p>}
      {!keep && !keepError && <p role="status">Loading sync settings…</p>}
      {keep && <>
        <p className="muted">{keep.configured ? 'Keep sync is configured.' : 'Keep sync is not configured on the server. Google sign-in does not authorize Keep.'}</p>
        {keep.last_synced_at && <p>Last synced: {new Date(keep.last_synced_at).toLocaleString()}</p>}
        <form className="form-grid" onSubmit={saveTitles}>
          <label>Pantry list title<input name="pantry" defaultValue={keep.lists.pantry} required maxLength={200} /></label>
          <label>Grocery list title<input name="grocery" defaultValue={keep.lists.grocery} required maxLength={200} /></label>
          <label>Meal mains list title<input name="mains" defaultValue={keep.lists.mains} required maxLength={200} /></label>
          <div className="actions"><button disabled={busy}>Save list titles</button></div>
        </form>
        <form className="stack" onSubmit={(event) => {
          event.preventDefault();
          const fields = new FormData(event.currentTarget);
          const names = String(fields.get('mains')).split('\n').map((name) => name.trim()).filter(Boolean);
          void run(async () => {
            setKeep(await api<KeepConfig>('/sync/keep/mains', 'PUT', { names }));
            setNotice('Meal mains saved.');
          });
        }}>
          <label>Meal mains (one per line)<textarea name="mains" key={keep.mains.join('\n')} defaultValue={keep.mains.join('\n')} rows={3} /></label>
          <div className="actions"><button className="secondary" disabled={busy}>Save meal mains</button>
            <button type="button" disabled={busy} onClick={() => void run(async () => {
              const result = await api<{ status: 'synced' | 'not_configured'; message: string }>('/sync/keep/run', 'POST');
              setNotice(result.message);
              if (result.status === 'synced') {
                await refreshLists();
                setKeep(await api<KeepConfig>('/sync/keep/config'));
              }
            })}>Sync now</button>
          </div>
        </form>
      </>}
    </section>
  </>;
}
