import { useEffect, useLayoutEffect, useRef, useState, type FormEvent } from 'react';
import { api, errorMessage, type GmailOAuthStart, type GmailReceiptStatus, type GmailReceiptSyncInput, type GmailReceiptSyncResult } from './api';
import { CopySnippet } from './SetupGuides';

const gmailPath = '/integrations/gmail';
type Action = 'connect' | 'disconnect' | 'sync';
type Feedback = { message: string; error?: boolean };

export function GmailReceiptSync({ refreshLists, configVersion }: { refreshLists: () => Promise<void>; configVersion: number }) {
  const [status, setStatus] = useState<GmailReceiptStatus>();
  const [statusError, setStatusError] = useState('');
  const [retry, setRetry] = useState(0);
  const [action, setAction] = useState<Action>();
  const [feedback, setFeedback] = useState<Feedback>();
  const [summary, setSummary] = useState<GmailReceiptSyncResult>();
  const mounted = useRef(false);
  const running = useRef(false);
  const heading = useRef<HTMLHeadingElement>(null);
  const canSync = status?.configured && status.connected && status.scope_granted;

  useLayoutEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  useEffect(() => {
    const url = new URL(window.location.href);
    const result = url.searchParams.get('gmail');
    if (result === null) return;
    if (result === 'connected') setFeedback({ message: 'Gmail connected. You can now sync receipts.' });
    if (result === 'denied') setFeedback({ message: 'Gmail wasn’t connected. Try connecting again when you’re ready.', error: true });
    url.searchParams.delete('gmail');
    window.history.replaceState(window.history.state, '', url);
  }, []);

  useEffect(() => {
    let active = true;
    setStatus(undefined);
    setStatusError('');
    api<GmailReceiptStatus>(gmailPath + '/status').then((value) => {
      if (active) setStatus(value);
    }).catch((failure) => {
      if (active) setStatusError(errorMessage(failure));
    });
    return () => { active = false; };
  }, [configVersion, retry]);

  async function run(next: Action, work: () => Promise<void>) {
    if (running.current) return;
    running.current = true;
    setAction(next);
    setFeedback(undefined);
    setSummary(undefined);
    try {
      await work();
    } catch (failure) {
      if (mounted.current) setFeedback({ message: errorMessage(failure), error: true });
    } finally {
      running.current = false;
      if (mounted.current) setAction(undefined);
    }
  }

  function connect() {
    void run('connect', async () => {
      const { auth_url } = await api<GmailOAuthStart>(gmailPath + '/oauth/start');
      if (!mounted.current) return;
      let destination: URL | undefined;
      try { destination = new URL(auth_url); }
      catch { destination = undefined; }
      if (destination?.protocol !== 'https:' || destination.origin !== 'https://accounts.google.com') {
        throw new Error('Could not open Google authorization. Try connecting Gmail again.');
      }
      window.location.assign(destination.href);
    });
  }

  function disconnect(button: HTMLButtonElement) {
    void run('disconnect', async () => {
      await api(gmailPath + '/connection', 'DELETE');
      if (document.activeElement === button) heading.current?.focus();
      setStatus((current) => current && { ...current, connected: false, scope_granted: false, last_synced_at: null });
      setFeedback({ message: 'Gmail disconnected.' });
    });
  }

  function sync(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!canSync || running.current) return;
    const fields = new FormData(event.currentTarget);
    const body: GmailReceiptSyncInput = {
      lookback_days: Number(fields.get('lookback_days')),
      max_messages: Number(fields.get('max_messages')),
    };
    void run('sync', async () => {
      const result = await api<GmailReceiptSyncResult>(gmailPath + '/sync', 'POST', body);
      if (result.status === 'not_configured') {
        setFeedback({ message: result.message ?? 'Connect Gmail before syncing receipts.', error: true });
        setRetry((attempt) => attempt + 1);
        return;
      }
      setSummary(result);
      setStatus((current) => current && { ...current, last_synced_at: result.last_synced_at });
      await refreshLists();
    });
  }

  return <section className="panel stack" aria-labelledby="gmail-receipt-settings">
    <h2 id="gmail-receipt-settings" ref={heading} tabIndex={-1}>Gmail Receipt Sync</h2>
    <p className="muted">Import items from Walmart, Whole Foods Market, and Club Publix receipts into your pantry.</p>
    {feedback && <p className={feedback.error ? 'notice error' : 'notice'} role={feedback.error ? 'alert' : 'status'}>{feedback.message}</p>}
    {statusError && <>
      <p className="notice error" role="alert">Could not load Gmail Receipt Sync settings. {statusError}</p>
      <div className="actions"><button className="secondary" onClick={() => {
        heading.current?.focus();
        setRetry((attempt) => attempt + 1);
      }}>Retry Gmail status</button></div>
    </>}
    {!status && !statusError && <p role="status">Loading Gmail status…</p>}
    {status && <>
      {!status.configured && <p className="notice">Shared Google OAuth client credentials are not configured. Save the Google OAuth client ID and secret in Settings before connecting Gmail.</p>}
      <div>
        <p>Gmail: {status.connected ? 'Connected' : 'Not connected'}</p>
        <p>Gmail read access: {status.scope_granted ? 'Granted' : 'Not granted'}</p>
        <p>Last receipt sync: {status.last_synced_at ? new Date(status.last_synced_at).toLocaleString() : 'Never'}</p>
      </div>
      <div className="actions">
        {(!status.connected || !status.scope_granted) && <button disabled={!status.configured} aria-disabled={!!action} onClick={connect}>
          {action === 'connect' ? 'Opening Google…' : status.connected ? 'Reconnect Gmail' : 'Connect Gmail'}
        </button>}
        {status.connected && <button className="secondary" aria-disabled={!!action} onClick={(event) => disconnect(event.currentTarget)}>
          {action === 'disconnect' ? 'Disconnecting Gmail…' : 'Disconnect Gmail'}
        </button>}
      </div>
      {canSync && <form className="stack" onSubmit={sync}>
        <div className="form-grid">
          <label>Lookback days<input name="lookback_days" type="number" min="1" max="365" defaultValue="30" required /></label>
          <label>Max messages<input name="max_messages" type="number" min="1" max="100" defaultValue="25" required /></label>
        </div>
        <div className="actions"><button aria-disabled={!!action}>{action === 'sync' ? 'Syncing receipts…' : 'Sync Receipts'}</button></div>
      </form>}
      {summary && <div className="notice" role="status">
        <h3>Receipt sync complete</h3>
        {summary.message && <p>{summary.message}</p>}
        <ul className="integration-results">
          <li>Messages scanned: {summary.scanned_messages}</li>
          <li>Receipts imported: {summary.imported_receipts}</li>
          <li>Receipts skipped: {summary.skipped_receipts}</li>
          <li>Items added: {summary.items_added}</li>
          <li>Items updated: {summary.items_updated}</li>
          <li>Walmart item IDs captured: {summary.walmart_item_ids_captured}</li>
        </ul>
      </div>}
      {status.redirect_uri && <div>
        <p className="muted">Add this Gmail redirect URI to the authorized redirect URIs for your Web OAuth client in Google Cloud Console.</p>
        <CopySnippet label="redirect URI" copyLabel="Copy redirect URI for Gmail OAuth" value={status.redirect_uri} />
      </div>}
    </>}
  </section>;
}
