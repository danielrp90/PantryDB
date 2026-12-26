import { useEffect, useRef, useState, type FormEvent } from 'react';
import { api, ApiError, errorMessage, type BootstrapRequest, type BootstrapResponse, type RuntimeConfig, type User } from './api';
import { GoogleSetupSteps } from './SetupGuides';

type GoogleIdentity = {
  initialize(config: { client_id: string; callback: (response: { credential: string }) => void }): void;
  renderButton(element: HTMLElement, options: { theme: string; size: string; width: number }): void;
};
declare global {
  interface Window { google?: { accounts: { id: GoogleIdentity } } }
}

const scriptUrl = 'https://accounts.google.com/gsi/client';
let googleScript: Promise<GoogleIdentity> | undefined;
function loadGoogle() {
  if (window.google) return Promise.resolve(window.google.accounts.id);
  googleScript ??= new Promise<GoogleIdentity>((resolve, reject) => {
    const script = document.createElement('script');
    const fail = () => {
      script.remove();
      reject(new Error('Google Sign-In could not load.'));
    };
    script.src = scriptUrl;
    script.async = true;
    script.onload = () => window.google ? resolve(window.google.accounts.id) : fail();
    script.onerror = fail;
    document.head.append(script);
  }).catch((error) => {
    googleScript = undefined;
    throw error;
  });
  return googleScript;
}

function GoogleButton({ clientId, onCredential }: { clientId: string; onCredential: (credential: string) => void }) {
  const container = useRef<HTMLDivElement>(null);
  const handler = useRef(onCredential);
  handler.current = onCredential;
  const [error, setError] = useState('');
  useEffect(() => {
    let active = true;
    const element = container.current;
    loadGoogle().then((identity) => {
      if (!active || !element) return;
      identity.initialize({ client_id: clientId, callback: ({ credential }) => {
        if (active) handler.current(credential);
      } });
      identity.renderButton(element, { theme: 'outline', size: 'large', width: 216 });
    }).catch((failure) => { if (active) setError(errorMessage(failure)); });
    return () => { active = false; element?.replaceChildren(); };
  }, [clientId]);
  return <><div className="google-signin" ref={container} />{error && <p role="alert">{error}</p>}</>;
}

export function useSession() {
  const [user, setUser] = useState<User | null>();
  const [error, setError] = useState('');
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    api<User>('/auth/me').then((account) => { if (active) setUser(account); }).catch((failure) => {
      if (!active) return;
      if (failure instanceof ApiError && failure.status === 401) setUser(null);
      else setError(errorMessage(failure));
    });
    return () => { active = false; };
  }, [attempt]);
  return { user, setUser, error, retry: () => { setError(''); setAttempt((value) => value + 1); } };
}

export function SignIn({ onLogin }: { onLogin: (user: User) => void }) {
  const [config, setConfig] = useState<RuntimeConfig>();
  const [error, setError] = useState('');
  const [confirmation, setConfirmation] = useState('');
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState(false);
  const [clearEmails, setClearEmails] = useState(false);
  const [bootstrapLocked, setBootstrapLocked] = useState(false);
  const [configAttempt, setConfigAttempt] = useState(0);
  const [checking, setChecking] = useState(false);
  const recheckButton = useRef<HTMLButtonElement>(null);
  const signInHeading = useRef<HTMLHeadingElement>(null);
  const clientIdInput = useRef<HTMLInputElement>(null);
  const restoreFocus = useRef(false);
  const focusAfterSetup = useRef(false);
  useEffect(() => {
    let active = true;
    api<RuntimeConfig>('/config').then((value) => {
      if (!active) return;
      restoreFocus.current = configAttempt > 0 && document.activeElement === recheckButton.current;
      setConfig(value);
      setBootstrapLocked(false);
    }).catch(() => {
      if (active) setError('Could not load sign-in settings. Check that the PantryDB server is running, then try again.');
    }).finally(() => { if (active) setChecking(false); });
    return () => { active = false; };
  }, [configAttempt]);
  useEffect(() => {
    if (checking || !restoreFocus.current) return;
    restoreFocus.current = false;
    if (document.activeElement === document.body) (recheckButton.current ?? signInHeading.current)?.focus();
  }, [checking]);
  useEffect(() => {
    if (editing) clientIdInput.current?.focus();
    if (focusAfterSetup.current) {
      focusAfterSetup.current = false;
      if (document.activeElement === document.body) signInHeading.current?.focus();
    }
  }, [config, editing]);

  function recheck() {
    if (busy || checking) return;
    setError('');
    setChecking(true);
    setConfigAttempt((value) => value + 1);
  }

  async function signIn(path: string, body?: { credential: string }) {
    if (busy) return;
    setError('');
    setConfirmation('');
    setBusy(true);
    try { onLogin(await api<User>(path, 'POST', body)); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  async function bootstrap(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!config?.bootstrap_available || busy || checking) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const google_client_id = String(fields.get('google_client_id')).trim();
    const allowed_emails = String(fields.get('allowed_emails') ?? '').trim();
    if (!/^[A-Za-z0-9._-]+\.apps\.googleusercontent\.com$/.test(google_client_id)) {
      setError('Enter a Google OAuth client ID ending in .apps.googleusercontent.com.');
      return;
    }
    setError('');
    setConfirmation('');
    setBusy(true);
    const body: BootstrapRequest = { google_client_id };
    if (editing && clearEmails) body.allowed_emails = '';
    else if (allowed_emails) body.allowed_emails = allowed_emails;
    try {
      const saved = await api<BootstrapResponse>('/setup/bootstrap', 'POST', body);
      focusAfterSetup.current = form.contains(document.activeElement);
      setConfig({ ...config, ...saved });
      setEditing(false);
      setConfirmation('Google Sign-In settings saved.');
    } catch (failure) {
      if (failure instanceof ApiError && failure.status === 409) {
        focusAfterSetup.current = form.contains(document.activeElement);
        setConfig({ ...config, bootstrap_available: false });
        setEditing(false);
        setBootstrapLocked(true);
        setError(errorMessage(failure));
      } else if (failure instanceof ApiError && failure.status === 422) {
        setError(errorMessage(failure));
      } else {
        setError('Could not save sign-in settings. Check that the PantryDB server is running, then try again.');
      }
    } finally { setBusy(false); }
  }

  function toggleEditing() {
    if (busy || checking) return;
    setError('');
    setConfirmation('');
    setClearEmails(false);
    setEditing(!editing);
  }

  const canRecover = config?.bootstrap_available === true && config.google_client_id !== '';
  const setupForm = <form id={editing ? 'signin-recovery-form' : undefined} className="credential-form stack" onSubmit={bootstrap}>
    <h3>{editing ? 'Update Google Sign-In settings' : 'First-Run Google Sign-In'}</h3>
    {!editing && <p className="muted">Google’s Testing mode is not a PantryDB allowlist. To restrict sign-in to your household, enter their email addresses.</p>}
    <label>Google OAuth client ID<input ref={editing ? clientIdInput : undefined} name="google_client_id" required maxLength={8192}
      defaultValue={editing ? config?.google_client_id : undefined} autoCapitalize="none" spellCheck={false} readOnly={busy || checking} /></label>
    <label>{editing ? 'New allowed emails (optional)' : 'Allowed emails (optional)'}<input name="allowed_emails" maxLength={8192}
      placeholder="Comma-separated email addresses" autoCapitalize="none" spellCheck={false} readOnly={busy || checking || (editing && clearEmails)}
      aria-describedby={editing ? 'signin-allowed-emails-hint' : undefined} /></label>
    {editing && <>
      <p id="signin-allowed-emails-hint" className="muted">Leave blank to keep the saved list. Enter comma-separated email addresses to replace it.</p>
      <label className="signin-clear-emails"><input type="checkbox" checked={clearEmails} disabled={busy || checking}
        onChange={(event) => setClearEmails(event.target.checked)} />Clear saved allowed emails</label>
      {clearEmails && <p className="muted">PantryDB will no longer restrict sign-in by email.</p>}
    </>}
    <div className="actions"><button type="submit" aria-disabled={busy || checking}>
      {busy ? 'Saving…' : editing ? 'Save Google Sign-In changes' : 'Save and enable Google Sign-In'}
    </button></div>
  </form>;
  const recheckControl = <button ref={recheckButton} type="button" aria-disabled={busy || checking} onClick={recheck}>
    {checking ? 'Checking configuration…' : 'Recheck configuration'}
  </button>;

  return <main className="signin">
    <div className="signin-card">
      <p className="eyebrow">PANTRYDB / THE KITCHEN LEDGER</p>
      <h1 ref={signInHeading} tabIndex={-1}>Good things<br />are in store.</h1>
      <p>Keep tabs on what’s in the pantry, decide what goes in the cart, and make a plan for dinner.</p>
      {config?.google_client_id && !editing && <GoogleButton clientId={config.google_client_id} onCredential={(credential) => void signIn('/auth/google', { credential })} />}
      {config?.dev_auth_enabled && <button disabled={busy} onClick={() => void signIn('/auth/dev-login')}>Local Demo Login</button>}
      {canRecover && <section className="stack signin-setup">
        <p className="muted">If Google Sign-In isn’t working, you can edit these settings until someone signs in successfully.</p>
        <div className="actions"><button type="button" className="secondary" aria-expanded={editing}
          aria-controls={editing ? 'signin-recovery-form' : undefined} aria-disabled={busy || checking} onClick={toggleEditing}>
          {editing ? 'Cancel setup edit' : 'Edit Google Sign-In setup'}
        </button></div>
        {editing && setupForm}
      </section>}
      {config && !config.dev_auth_enabled && !config.google_client_id && <section className="stack signin-setup" aria-labelledby="signin-setup-heading">
        <h2 id="signin-setup-heading">Set up Google Sign-In</h2>
        <GoogleSetupSteps liveSetup={config.bootstrap_available && setupForm} />
        <div className="actions">{recheckControl}</div>
        {configAttempt > 0 && !checking && !error && <p className="muted" role="status">Google Sign-In is still not configured.</p>}
      </section>}
      {!config && !error && <p role="status">Loading sign-in options…</p>}
      {confirmation && <p role="status">{confirmation}</p>}
      {error && <p className="notice error" role="alert">{error}</p>}
      {((!config && (error || checking)) || (bootstrapLocked && config?.google_client_id)) && recheckControl}
    </div>
  </main>;
}
