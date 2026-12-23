import { useEffect, useRef, useState } from 'react';
import { api, ApiError, errorMessage, type RuntimeConfig, type User } from './api';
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
  const [busy, setBusy] = useState(false);
  const [configAttempt, setConfigAttempt] = useState(0);
  const [checking, setChecking] = useState(false);
  const recheckButton = useRef<HTMLButtonElement>(null);
  const signInHeading = useRef<HTMLHeadingElement>(null);
  const restoreFocus = useRef(false);
  useEffect(() => {
    let active = true;
    api<RuntimeConfig>('/config').then((value) => {
      if (!active) return;
      restoreFocus.current = configAttempt > 0 && document.activeElement === recheckButton.current;
      setConfig(value);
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

  function recheck() {
    if (checking) return;
    setError('');
    setChecking(true);
    setConfigAttempt((value) => value + 1);
  }

  async function signIn(path: string, body?: { credential: string }) {
    if (busy) return;
    setError('');
    setBusy(true);
    try { onLogin(await api<User>(path, 'POST', body)); }
    catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  }

  return <main className="signin">
    <div className="signin-card">
      <p className="eyebrow">PANTRYDB / THE KITCHEN LEDGER</p>
      <h1 ref={signInHeading} tabIndex={-1}>Good things<br />are in store.</h1>
      <p>Keep tabs on what’s in the pantry, decide what goes in the cart, and make a plan for dinner.</p>
      {config?.google_client_id && <GoogleButton clientId={config.google_client_id} onCredential={(credential) => void signIn('/auth/google', { credential })} />}
      {config?.dev_auth_enabled && <button disabled={busy} onClick={() => void signIn('/auth/dev-login')}>Local Demo Login</button>}
      {config && !config.dev_auth_enabled && !config.google_client_id && <section className="stack signin-setup" aria-labelledby="signin-setup-heading">
        <h2 id="signin-setup-heading">Set up Google Sign-In</h2>
        <GoogleSetupSteps />
        <div className="actions">
          <button ref={recheckButton} type="button" aria-disabled={checking} onClick={recheck}>
            {checking ? 'Checking configuration…' : 'Recheck configuration'}
          </button>
        </div>
        {configAttempt > 0 && !checking && !error && <p className="muted" role="status">Google Sign-In is still not configured.</p>}
      </section>}
      {!config && !error && <p role="status">Loading sign-in options…</p>}
      {error && <p className="notice error" role="alert">{error}</p>}
      {!config && (error || checking) && <button ref={recheckButton} type="button" aria-disabled={checking} onClick={recheck}>
        {checking ? 'Checking configuration…' : 'Recheck configuration'}
      </button>}
    </div>
  </main>;
}
