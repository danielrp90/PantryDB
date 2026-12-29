import { useState, type ReactNode } from 'react';
import type { SetupProvider } from './api';

export function CopySnippet({ value, label, copyLabel }: {
  value: string; label: 'origin' | 'redirect URI' | 'install command' | 'helper command'; copyLabel?: string;
}) {
  const [feedback, setFeedback] = useState('');

  async function copy() {
    setFeedback('');
    try {
      if (navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(value);
      } else {
        const field = document.createElement('textarea');
        const focused = document.activeElement;
        field.value = value;
        field.readOnly = true;
        field.className = 'visually-hidden';
        document.body.append(field);
        try {
          field.select();
          if (!document.execCommand('copy')) throw new Error();
        } finally {
          field.remove();
          if (focused instanceof HTMLElement) focused.focus({ preventScroll: true });
        }
      }
      setFeedback(label === 'origin' ? 'Origin copied.' : label === 'redirect URI' ? 'Redirect URI copied.' : 'Command copied.');
    } catch {
      setFeedback(`Could not copy automatically. Select and copy the ${label} above.`);
    }
  }

  return <>
    <div className={label === 'origin' || label === 'redirect URI' ? 'setup-origin' : 'setup-command'}><code>{value}</code>
      <button className="secondary" type="button" aria-label={copyLabel} onClick={() => void copy()}>Copy {label}</button>
    </div>
    <p className="setup-copy-status muted" role="status">{feedback}</p>
  </>;
}

export function GoogleSetupSteps({ liveSetup }: { liveSetup?: ReactNode }) {
  return <ol className="setup-steps">
    <li><a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noopener noreferrer">Open Google Cloud Console Credentials</a> and select or create
      a project. In Google Auth Platform, configure the OAuth consent screen with an <strong>External</strong> audience,
      leave publishing status in <strong>Testing</strong> mode, and add your Google account under <strong>Test users</strong>.</li>
    <li>Create an <strong>OAuth client ID</strong> of type <strong>Web application</strong>. Add this site’s origin under <strong>Authorized JavaScript origins</strong>.
      Google Sign-In alone does not need a redirect URI or client secret. Set them up if you also use Google Tasks sync or Gmail Receipt Sync.
      <CopySnippet value={window.location.origin} label="origin" />
    </li>
    {liveSetup ? <li>{liveSetup}</li> : <>
    <li>On the PantryDB host, run <code>./setup.sh</code> from the PantryDB directory. Paste the client ID at the
      {' '}<strong>Google OAuth client ID</strong> prompt to set <code>GOOGLE_CLIENT_ID</code>. To restrict PantryDB sign-in to your household,
      set <code>ALLOWED_EMAILS</code>; Google’s Testing mode is not a PantryDB allowlist.
      The wizard defaults to localhost origins (plus any Tailscale origin you enter), not <code>http://127.0.0.1:3000</code>.
      Open PantryDB at <code>http://localhost:3000</code> locally and authorize that origin in Google, or add the detected origin above
      to <code>CORS_ORIGINS</code> in <code>.env</code> before applying the settings to avoid a 403 on sign-in.
      Let the wizard start Compose for a local install if no edits are needed. On the VM, enter your Tailscale HTTPS origin when prompted,
      decline the wizard’s Compose launch, and apply the settings as shown below.</li>
    <li>To apply settings manually instead, set <code>GOOGLE_CLIENT_ID</code> to the client ID and <code>DEV_AUTH_ENABLED=false</code> in
      {' '}<code>/opt/pantrydb/.env</code> for the VM deployment (keep mode <code>0600</code>, owner read/write only) or the local PantryDB directory’s <code>.env</code>.
      Add the origin copied above to the comma-separated <code>CORS_ORIGINS</code> list. For HTTPS, set <code>SECURE_COOKIES=true</code>.
      From that directory, run <code>docker compose up -d</code> locally. <ApplyVmSettings /></li>
    </>}
  </ol>;
}

type GuidedProvider = Exclude<SetupProvider, 'whole_foods' | 'ai_vision'> | 'google';

const providerSteps: Record<Exclude<GuidedProvider, 'google_tasks' | 'google'>, ReactNode> = {
  keep: <>
    <li>Open a terminal in the PantryDB repository. Install <code>gpsoauth</code>, then run the token helper:
      <CopySnippet value="python -m pip install gpsoauth" label="install command" />
      <CopySnippet value="python scripts/keep_token_helper.py" label="helper command" />
    </li>
    <li>Follow <a href="https://github.com/simon-weber/gpsoauth#alternative-flow" target="_blank" rel="noopener noreferrer">gpsoauth’s Alternative Flow</a>
      {' '}as far as obtaining the short-lived <code>oauth_token</code> cookie starting with <code>oauth2_4/</code>.
      Enter your email at <strong>Google Keep email:</strong> and paste the cookie value at <strong>Google OAuth token:</strong>, not your Gmail password.
      The helper exchanges it and prints JSON containing <code>email</code> and <code>master_token</code>. Keep the master token private.</li>
    <li>Paste the <code>email</code> and <code>master_token</code> values into <strong>Keep email</strong> and <strong>Keep master token</strong> below.
      Choose <strong>Save credentials</strong>, then switch <strong>Google Keep</strong> on.
      If the fields are unavailable, run <code>./setup.sh</code> on the PantryDB host, answer Yes to <strong>Configure Google Keep?</strong>,
      and enter the values manually. The wizard saves <code>KEEP_EMAIL</code> and <code>KEEP_MASTER_TOKEN</code> in <code>.env</code>. <ApplyProviderSettings /></li>
    <li>Use <strong>Test connection</strong> to verify Keep authentication only; it does not sync lists.
      {' '}Sign in with the Google account matching the configured Keep email to use <strong>Sync now</strong>.</li>
    <li>In the Google Keep panel below, choose <strong>Load Keep lists</strong>. Pick the checklist for your grocery list, pantry,
      and MealPlannerMains, or enter custom titles. Then choose <strong>Save list titles</strong>.</li>
  </>,
  azure_standard: <>
    <li>Run <code>./setup.sh</code> and enable Azure Standard, or set <code>AZURE_STANDARD_ENABLED=true</code> in <code>.env</code>.
      The public catalog requires no credentials.</li>
    <li><ApplyProviderSettings /> Test the connection. To use Azure Standard for grocery lookup by default, select it under Default grocery store below.</li>
  </>,
  kroger: <>
    <li>Register an application in the <a href="https://developer.kroger.com/" target="_blank" rel="noopener noreferrer">Kroger Developer Portal</a>.
      Get the app’s client ID and client secret and find the Kroger location ID for your store.</li>
    <li>Enter those values below, choose <strong>Save credentials</strong>, and turn Kroger on.
      If the fields are unavailable, run <code>./setup.sh</code> and choose <strong>Configure Kroger?</strong>, or set
      {' '}<code>KROGER_CLIENT_ID</code>, <code>KROGER_CLIENT_SECRET</code>, and <code>KROGER_LOCATION_ID</code> in <code>.env</code>.
      {' '}<code>KROGER_FULFILLMENT</code> is optional. <ApplyProviderSettings /></li>
    <li>Test the connection.</li>
  </>,
  themealdb: <>
    <li>Run <code>./setup.sh</code> and enable TheMealDB, or set <code>THEMEALDB_ENABLED=true</code> in <code>.env</code>.</li>
    <li>PantryDB uses TheMealDB’s development and educational test key <code>1</code> by default.
      If you already have an appropriate key, set <code>THEMEALDB_API_KEY</code> in <code>.env</code>; otherwise leave the integration off if your use requires a different key.</li>
    <li><ApplyProviderSettings /> Test the connection.</li>
  </>,
  ollama: <>
    <li>Run <code>./setup.sh</code> and enable local Ollama, or set <code>LLM_PROVIDER=ollama</code> in <code>.env</code>.
      No API key is needed. <code>OLLAMA_MODEL</code> defaults to <code>llama3.2</code>.</li>
    <li>For a local install, let the wizard start Compose. To apply manually or on the VM, set <code>COMPOSE_PROFILES=llm</code> in
      {' '}<code>.env</code>, then run <code>docker compose up -d</code> locally. <ApplyVmSettings /></li>
    <li>Wait for the model download to finish, then test the connection.</li>
  </>,
};

function ApplyVmSettings() {
  return <>On the VM, run <code>./deploy/deploy.sh</code> for source builds or <code>./deploy/rollout.sh --force</code> for GHCR images
    (include <code>--tag</code> if you pinned a release).</>;
}

function ApplyProviderSettings() {
  return <>Let the wizard start Compose for a local install, or run <code>docker compose up -d</code> locally to apply manual edits.
    Skip the wizard’s Compose launch on the VM. <ApplyVmSettings /></>;
}

export function SetupGuide({ provider, redirectUri }: { provider: GuidedProvider; redirectUri?: string }) {
  return <details className="setup-guide">
    <summary>Setup guide</summary>
    {provider === 'keep' && <p className="setup-guide-intro">Google Keep is optional; Google Tasks is recommended for list sync.
      Google Keep has no official personal API, so PantryDB uses a Google Keep master token via <code>gkeepapi</code>.
      Your Gmail password is never stored in PantryDB. Google Sign-In does not authorize Keep.</p>}
    {provider === 'google' ? <GoogleSetupSteps /> : <ol className="setup-steps">
      {provider === 'google_tasks' ? <>
        <li>In Google Cloud, enable the free <a href="https://console.cloud.google.com/apis/library/tasks.googleapis.com"
          target="_blank" rel="noreferrer">Google Tasks API</a>. In <strong>Google Auth Platform → Data Access</strong>, add the
          {' '}<code>https://www.googleapis.com/auth/tasks</code> scope.</li>
        <li>In <a href="https://console.cloud.google.com/apis/credentials" target="_blank" rel="noreferrer">Google Cloud Credentials</a>,
          open your existing OAuth 2.0 Web client. Add the following under <strong>Authorized redirect URIs</strong>:
          {redirectUri ? <CopySnippet value={redirectUri} label="redirect URI" />
            : <p className="muted">Load Google Tasks settings to see the exact redirect URI.</p>}</li>
        <li>Use that Web client’s <strong>Client secret</strong>. If you don’t have a copy, create a new secret and copy it before leaving Google Cloud;
          Google only shows the full value when it’s created. Paste it into <strong>Google client secret</strong> below and save credentials.
          Turn on <strong>Google Tasks</strong>, then tap <strong>Connect Google Tasks</strong>.</li>
      </> : providerSteps[provider]}
    </ol>}
    {provider === 'google_tasks' && <p className="setup-guide-intro">For External apps in Testing mode, Google Tasks refresh tokens expire after 7 days.
      Tap <strong>Reconnect Google Tasks</strong> to authorize again without losing your sync history.</p>}
  </details>;
}
