import { useEffect, useState, type FormEvent } from 'react';
import {
  api, ApiError, storeNames, type KeepConfig, type KeepLists, type Provider,
  type ProviderCheck, type SetupProvider, type SetupStatus,
} from './api';
import { SetupGuide } from './SetupGuides';

const setupProviders: SetupProvider[] = ['keep', 'azure_standard', 'kroger', 'themealdb', 'ollama'];
const setupNames: Record<SetupProvider, string> = { ...storeNames, keep: 'Google Keep', themealdb: 'TheMealDB', ollama: 'Ollama' };
const setupHints: Record<SetupProvider, string> = {
  keep: 'Run ./setup.sh and configure Google Keep for this account. Google Sign-In does not grant access to Keep.',
  azure_standard: 'Check that AZURE_STANDARD_ENABLED is set to true in .env and that the server can reach the Azure Standard catalog.',
  kroger: 'Check the Kroger client ID, client secret, and store location ID in .env.',
  themealdb: 'Check that THEMEALDB_ENABLED is set to true in .env and that the server can reach TheMealDB.',
  ollama: 'Set LLM_PROVIDER=ollama in .env and start Compose with --profile llm. Wait for the model download to finish.',
};
type CheckStatus = Pick<ProviderCheck, 'status' | 'latency_ms'>;
const setupUnavailable = 'Could not load setup status. Check that the PantryDB server is running and try again.';
const keepSyncUnavailable = 'Keep sync is not enabled on the server for this account.';

function requestFailure(failure: unknown) {
  return failure instanceof ApiError && failure.status === 401
    ? 'Your PantryDB session expired. Sign in again and retry.'
    : 'Could not complete the request. Check that the PantryDB server is running and try again.';
}

function SetupBadge({ status, children }: { status: CheckStatus['status']; children: string }) {
  return <span className="setup-badge" data-status={status}>{children}</span>;
}

function GoogleSetup({ auth, busy, test }: { auth: SetupStatus['auth']; busy: boolean; test: () => void }) {
  return <article className="setup-row" aria-labelledby="setup-google">
    <div className="stack">
      <div className="setup-row-heading"><h3 id="setup-google">Google Sign-In</h3>
        <SetupBadge status={auth.google_configured ? 'ok' : 'not_configured'}>
          {auth.google_configured ? 'Configured' : auth.dev_auth_enabled ? 'Local demo only' : 'Not configured'}
        </SetupBadge>
      </div>
      <p className="muted">{auth.google_configured
        ? 'If Google Sign-In fails, check that this site’s URL is listed under Authorized JavaScript origins in Google Cloud.'
        : 'Run ./setup.sh to add your Google OAuth client ID and register this site under Authorized JavaScript origins in Google Cloud.'}</p>
      <p className="muted">{auth.allowed_emails_configured ? 'Sign-in is limited to allowed emails.' : 'No email allowlist is configured.'}{' '}
        {auth.secure_cookies ? 'Secure session cookies are enabled.' : 'Secure cookies are off; enable them when serving PantryDB over HTTPS.'}</p>
      <p className="muted">This check reads your server’s sign-in settings; it doesn’t contact Google.</p>
      <SetupGuide provider="google" />
    </div>
    <div className="actions"><button className="secondary" disabled={busy} onClick={test}>Test connection</button></div>
  </article>;
}

export function Settings({ refreshLists }: { refreshLists: () => Promise<void> }) {
  const [provider, setProvider] = useState<Provider>();
  const [keep, setKeep] = useState<KeepConfig>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [providerError, setProviderError] = useState('');
  const [keepError, setKeepError] = useState('');
  const [setup, setSetup] = useState<SetupStatus>();
  const [setupError, setSetupError] = useState('');
  const [checks, setChecks] = useState<Partial<Record<SetupProvider, CheckStatus>>>({});
  const [keepNeedsReconnect, setKeepNeedsReconnect] = useState(false);

  useEffect(() => {
    let active = true;
    api<{ provider: Provider }>('/settings/grocery-provider').then((value) => {
      if (active) setProvider(value.provider);
    }).catch(() => { if (active) setProviderError('Could not load your default store. Reload the page to try again.'); });
    api<KeepConfig>('/sync/keep/config').then((value) => {
      if (active) setKeep(value);
    }).catch(() => { if (active) setKeepError('Could not load Google Keep list settings. Reload the page to try again.'); });
    api<SetupStatus>('/setup/status').then((value) => {
      if (active) setSetup(value);
    }).catch(() => { if (active) setSetupError(setupUnavailable); });
    return () => { active = false; };
  }, []);

  async function run(action: () => Promise<void>) {
    setBusy(true);
    setError('');
    setNotice('');
    try { await action(); }
    catch { setError('Could not save your settings. Check that the PantryDB server is running and try again.'); }
    finally { setBusy(false); }
  }

  function refreshSetup() {
    void run(async () => {
      setSetupError('');
      try {
        const status = await api<SetupStatus>('/setup/status');
        setSetup(status);
        if (status.providers.keep.status === 'error') {
          setChecks((current) => ({ ...current, keep: status.providers.keep }));
        }
      }
      catch { setSetupError(setupUnavailable); }
    });
  }

  function testProvider(name: SetupProvider) {
    void run(async () => {
      try {
        const check = await api<ProviderCheck>('/setup/test/' + name, 'POST');
        setChecks((current) => ({ ...current, [name]: check }));
        if (name === 'keep') {
          setKeepNeedsReconnect((current) => {
            if (check.status === 'ok' && check.latency_ms !== null) return false;
            return current || check.status === 'error' || (checks.keep ?? setup?.providers.keep)?.status === 'error';
          });
        }
      } catch (failure) {
        if (name === 'keep' || (failure instanceof ApiError && failure.status === 401)) {
          setError(requestFailure(failure));
        } else {
          setChecks((current) => ({ ...current, [name]: { status: 'error', latency_ms: null } }));
        }
      }
    });
  }

  function syncKeep() {
    void run(async () => {
      let result: { status: 'synced' | 'not_configured' };
      try {
        result = await api('/sync/keep/run', 'POST');
      } catch (failure) {
        setError(requestFailure(failure));
        return;
      }
      const synced = result.status === 'synced';
      if (synced) {
        setChecks((current) => ({ ...current, keep: { status: 'ok', latency_ms: null } }));
        setKeepNeedsReconnect(false);
        setNotice('Google Keep sync completed.');
      } else {
        setKeep((current) => current && { ...current, configured: false });
        setNotice('No lists were synced. ' + keepSyncUnavailable);
      }
      await Promise.all([
        synced && refreshLists(),
        api<KeepConfig>('/sync/keep/config').then((value) => {
          setKeep(synced ? value : { ...value, configured: false });
          setKeepError('');
        }).catch(() => setKeepError('Could not refresh Google Keep list settings. Reload the page to try again.')),
      ]);
    });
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
    <section className="panel stack" aria-labelledby="setup-heading">
      <h2 id="setup-heading">Setup Checklist</h2>
      {setupError && <p className="notice error" role="alert">{setupError}</p>}
      {!setup && (setupError
        ? <div className="actions"><button className="secondary" disabled={busy} onClick={refreshSetup}>Retry setup status</button></div>
        : <p role="status">Loading setup status…</p>)}
      {setup && <>
        {setup.database === 'error' && <p className="notice error" role="alert">The database is unavailable. Check that the database container is running, then check setup again.</p>}
        {(keepNeedsReconnect || (checks.keep ?? setup.providers.keep).status === 'error') && <div className="notice error setup-reconnect">
          <div role="alert"><h3>Reconnect Google Keep</h3>
            <p>PantryDB couldn’t connect to Google Keep. If access has expired, renew it for the Keep account in ./setup.sh, apply your updated settings with docker compose up -d, and try again.</p></div>
          <div className="actions"><button className="secondary" disabled={busy} onClick={() => testProvider('keep')}>Re-test connection</button></div>
        </div>}
        <GoogleSetup auth={setup.auth} busy={busy} test={refreshSetup} />
        {setupProviders.map((name) => {
          const check = checks[name] ?? setup.providers[name];
          const label = check.status === 'error' ? 'Needs attention' : check.status === 'not_configured' ? 'Not configured'
            : check.latency_ms === null ? 'Configured' : 'Connected';
          return <article className="setup-row" key={name} aria-labelledby={'setup-' + name}>
            <div className="stack">
              <div className="setup-row-heading"><h3 id={'setup-' + name}>{setupNames[name]}</h3>
                <SetupBadge status={check.status}>{label}</SetupBadge>
                {check.latency_ms !== null && <span className="muted">{check.latency_ms} ms</span>}
              </div>
              <p className="muted">{check.status !== 'ok' ? setupHints[name]
                : check.latency_ms === null ? 'Settings are present; no connection timing was reported.' : 'The connection test passed.'}</p>
              {name === 'keep' && keep && !keep.configured && <p className="muted">{keepSyncUnavailable}</p>}
              <SetupGuide provider={name} />
            </div>
            <div className="actions">
              <button className="secondary" disabled={busy} onClick={() => testProvider(name)}>Test connection</button>
              {name === 'keep' && <button disabled={busy || !keep?.configured} onClick={syncKeep}>Sync now</button>}
            </div>
          </article>;
        })}
      </>}
    </section>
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
          <div className="actions"><button className="secondary" disabled={busy}>Save meal mains</button></div>
        </form>
      </>}
    </section>
  </>;
}
