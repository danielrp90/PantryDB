import { useCallback, useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, type AzureStatus, type ProviderCheck } from './api';

const base = '/sync/azure-standard';

export const azureAccountLabels: Record<NonNullable<ProviderCheck['account_status']>, string> = {
  signed_in: 'Signed in',
  session_expired: 'Session expired',
  not_signed_in: 'Not signed in',
  unverified: 'Could not verify',
};
const catalogLabels = { reachable: 'Reachable', unreachable: 'Unreachable', disabled: 'Disabled' };

type AzureSyncResult = {
  status: 'synced';
  message: string;
  orders_fetched: number;
  items_imported: number;
  items_skipped: number;
  pantry_items_created: number;
  pantry_items_updated: number;
  last_synced_at: string;
};

const getStatus = () => api<AzureStatus>(base + '/status?check_catalog=true');

export function AzureStandardSync({ refreshLists, statusRefresh, onAccountChange }: {
  refreshLists: () => Promise<void>; statusRefresh: number;
  onAccountChange: (status: 'signed_in' | 'not_signed_in') => void;
}) {
  const [status, setStatus] = useState<AzureStatus>();
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [result, setResult] = useState<AzureSyncResult>();
  const [pending, setPending] = useState('');
  const busy = useRef(false);
  const mounted = useRef(false);
  const statusRequestId = useRef(0);
  const panel = useRef<HTMLElement>(null);
  const previousFocus = useRef<Element | null>(null);
  const syncButton = useRef<HTMLButtonElement>(null);
  const usernameInput = useRef<HTMLInputElement>(null);
  const passwordInput = useRef<HTMLInputElement>(null);

  const updateStatus = useCallback((value: AzureStatus) => {
    if (!mounted.current) return;
    const focused = document.activeElement;
    previousFocus.current = panel.current?.contains(focused) ? focused : null;
    setStatus((current) => ({ ...value, catalog_status: value.catalog_status ?? current?.catalog_status }));
  }, []);

  useLayoutEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
      statusRequestId.current++;
    };
  }, []);

  const loadStatus = useCallback(async (onError = (failure: unknown) => setError(errorMessage(failure))) => {
    const requestId = ++statusRequestId.current;
    try {
      const value = await getStatus();
      if (mounted.current && requestId === statusRequestId.current) updateStatus(value);
    } catch (failure) {
      if (mounted.current && requestId === statusRequestId.current) onError(failure);
    }
  }, [updateStatus]);

  useEffect(() => {
    void loadStatus();
  }, [statusRefresh, loadStatus]);

  useLayoutEffect(() => {
    const previous = previousFocus.current;
    previousFocus.current = null;
    if (!status || !previous || previous.isConnected || document.activeElement !== document.body) return;
    const target = status.connected && !status.session_expired ? syncButton : usernameInput;
    target.current?.focus();
  }, [status]);

  async function run(label: string, action: () => Promise<void>) {
    if (busy.current) return;
    busy.current = true;
    setPending(label);
    setError('');
    setNotice('');
    setResult(undefined);
    try {
      await action();
    } catch (failure) {
      if (mounted.current) setError(errorMessage(failure));
    } finally {
      if (mounted.current) setPending('');
      busy.current = false;
    }
  }

  function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    void run('Signing in to Azure Standard…', async () => {
      statusRequestId.current++;
      const fields = new FormData(form);
      const username = String(fields.get('username')).trim();
      const password = String(fields.get('password'));
      if (passwordInput.current) passwordInput.current.value = '';
      const connected = await api<AzureStatus>(base + '/login', 'POST', { username, password });
      if (!mounted.current) return;
      statusRequestId.current++;
      updateStatus({ ...connected, account_status: 'signed_in' });
      onAccountChange('signed_in');
      setNotice('Azure Standard connected.');
    });
  }

  function syncOrders() {
    void run('Syncing Azure Standard orders…', async () => {
      statusRequestId.current++;
      let synced: AzureSyncResult;
      try {
        synced = await api<AzureSyncResult>(base + '/orders/sync', 'POST');
      } catch (failure) {
        if (!mounted.current) return;
        if (failure instanceof ApiError && failure.status === 409) {
          setError(failure.message);
          await loadStatus((statusFailure) => {
            setError(failure.message + ' Could not refresh Azure Standard status: ' + errorMessage(statusFailure));
          });
          return;
        }
        throw failure;
      }
      if (mounted.current) {
        setResult(synced);
        setStatus((current) => current && { ...current, last_synced_at: synced.last_synced_at });
      }
      await Promise.all([
        refreshLists(),
        mounted.current && loadStatus(),
      ]);
    });
  }

  function disconnect() {
    if (!status) return;
    void run('Disconnecting Azure Standard…', async () => {
      statusRequestId.current++;
      await api<void>(base + '/connection', 'DELETE');
      if (!mounted.current) return;
      statusRequestId.current++;
      updateStatus({
        ...status, connected: false, session_expired: false, account_hint: null, last_synced_at: null, account_status: 'not_signed_in',
      });
      onAccountChange('not_signed_in');
      setNotice('Azure Standard disconnected.');
      await loadStatus();
    });
  }

  const connected = status?.connected && !status.session_expired;
  const account = status?.account_status ?? (status?.session_expired ? 'session_expired' : connected ? 'signed_in' : 'not_signed_in');
  const loading = Boolean(pending);
  return <section ref={panel} className="panel stack" aria-labelledby="azure-order-settings">
    <h2 id="azure-order-settings">Azure Standard</h2>
    <p className="muted">Sign in to push approved Shopping items to your Azure Standard cart and import purchased items into your pantry.</p>
    {error && <p className="notice error" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    {result && <p className="notice" role="status">{result.message}<br />
      Pantry items created: {result.pantry_items_created} · Pantry items updated: {result.pantry_items_updated}</p>}
    {pending && !notice && !result && <p className="muted" role="status">{pending}</p>}
    {!status && !error && !loading && <p role="status">Loading Azure Standard status…</p>}
    {!status && (error || pending) && <div className="actions">
      <button type="button" className="secondary" aria-disabled={loading}
        onClick={() => void run('Loading Azure Standard status…', () => loadStatus())}>
        Retry Azure Standard status
      </button>
    </div>}
    {status && <div>
      <p>Public catalog: {status.catalog_status ? catalogLabels[status.catalog_status] : 'Not checked'}</p>
      <p>Azure Standard account: {azureAccountLabels[account]}{account === 'not_signed_in' && status.catalog_status === 'reachable' && ' (catalog only)'}</p>
    </div>}
    {status && (connected ? <>
      {(!status.account_status || status.account_hint) && <p>
        {!status.account_status && 'Azure Standard is connected.'}{status.account_hint && <> Account: {status.account_hint}</>}
      </p>}
      <p>Last synced: {status.last_synced_at
        ? <time dateTime={status.last_synced_at}>{new Date(status.last_synced_at).toLocaleString()}</time>
        : 'Not yet synced'}</p>
      <p>Imported orders: {status.imported_orders_count} · Imported items: {status.imported_lines_count}</p>
      <div className="actions azure-order-actions">
        <button ref={syncButton} type="button" aria-label="Sync Orders Now — Azure Standard" aria-disabled={loading}
          onClick={syncOrders}>Sync Orders Now</button>
        <button type="button" className="secondary" aria-label="Disconnect Azure Standard" aria-disabled={loading}
          onClick={disconnect}>Disconnect</button>
      </div>
    </> : <>
      {status.session_expired
        ? <p className="notice error" role="status">Session expired. Sign in again to Azure Standard.</p>
        : !status.account_status && <p>Azure Standard is not connected.</p>}
      <p className="muted" id="azure-password-note">Your Azure Standard password is only used to establish a session and is never stored by PantryDB.</p>
      <form className="stack" onSubmit={login}>
        <label>Username<input ref={usernameInput} name="username" autoComplete="username" maxLength={320} required /></label>
        <label>Password<input ref={passwordInput} name="password" type="password" autoComplete="current-password"
          aria-describedby="azure-password-note" maxLength={512} required /></label>
        <div className="actions"><button type="submit" aria-disabled={loading}>Sign in to Azure Standard</button></div>
      </form>
    </>)}
  </section>;
}
