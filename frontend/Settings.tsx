import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import {
  api, ApiError, safeHttpsUrl, storeNames, type AiPreset, type GoogleTasksConfig, type GoogleTasksImportKeepInput,
  type GoogleTasksImportKeepResult, type GoogleTasksOAuthStart, type GoogleTasksRemoteList,
  type GoogleTasksRemoteListsResponse, type GoogleTasksSyncResult, type KeepConfig, type KeepLists,
  type KeepRemoteList, type KeepRemoteListsResponse, type LlmProvider, type Provider,
  type ProviderCheck, type RuntimeConfig, type SecretFieldState, type SetupCredentials, type SetupCredentialsUpdate, type SetupProvider, type SetupStatus,
} from './api';
import { AzureStandardSync, azureAccountLabels } from './AzureStandardSync';
import { GmailReceiptSync } from './GmailReceiptSync';
import { SetupGuide } from './SetupGuides';

type ChecklistProvider = Exclude<SetupProvider, 'whole_foods' | 'ai_vision'>;
const setupProviders: ChecklistProvider[] = ['google_tasks', 'keep', 'azure_standard', 'kroger', 'themealdb', 'ollama'];
const setupNames: Record<ChecklistProvider, string> = { ...storeNames, google_tasks: 'Google Tasks', keep: 'Google Keep', themealdb: 'TheMealDB', ollama: 'Ollama' };
const setupHints: Record<ChecklistProvider, string> = {
  google_tasks: 'Enable Google Tasks and configure the OAuth Web client ID and secret on the server.',
  keep: 'Run ./setup.sh and configure Google Keep for this account. Google Sign-In does not grant access to Keep.',
  azure_standard: 'Check that AZURE_STANDARD_ENABLED is set to true in .env and that the server can reach the Azure Standard catalog.',
  kroger: 'Check the Kroger client ID, client secret, and store location ID in .env.',
  themealdb: 'Check that THEMEALDB_ENABLED is set to true in .env and that the server can reach TheMealDB.',
  ollama: 'Set LLM_PROVIDER=ollama in .env and start Compose with --profile llm. Wait for the model download to finish.',
};
const liveSetupHints: Record<ChecklistProvider, string> = {
  google_tasks: 'Follow the setup guide, save the Google client secret, and enable Google Tasks.',
  keep: 'Enable Google Keep and save its account credentials below. Google Sign-In does not grant access to Keep.',
  azure_standard: 'Enable Azure Standard and check that the server can reach the public catalog.',
  kroger: 'Enable Kroger and save its client ID, client secret, and store location ID below.',
  themealdb: 'Enable TheMealDB and check that the server can reach its catalog.',
  ollama: 'Enable Ollama and make sure its server is running and the model has finished downloading.',
};
type CredentialScope = SetupProvider | 'google';
type CredentialKey = Exclude<keyof SetupCredentialsUpdate, `${SetupProvider}_enabled` | `llm_${string}`>;
type CredentialField = { name: CredentialKey; label: string; status: SecretFieldState; masked?: boolean };
type CredentialSave = (changes: SetupCredentialsUpdate, onSaved?: () => void) => void;
type CheckStatus = Pick<ProviderCheck, 'status' | 'latency_ms'> & { message?: string };
type AzureAccountCheck = { status: NonNullable<ProviderCheck['account_status']>; message?: string | null; live: boolean };
const setupUnavailable = 'Check that the PantryDB server is running and try again.';
const keepSyncUnavailable = 'Keep sync is not enabled on the server for this account.';
const keepListLabels: Record<keyof KeepLists, string> = {
  pantry: 'Pantry list title', grocery: 'Grocery list title', mains: 'Meal mains list title',
};
type KeepListDiscovery =
  | { status: 'loading'; lists: KeepRemoteList[] }
  | { status: 'loaded'; lists: KeepRemoteList[] }
  | { status: 'error'; message: string };
type TasksAction = 'connect' | 'disconnect' | 'load' | 'save' | 'sync' | 'retry' | 'import_keep';
type TasksFeedback = { message: string; error?: boolean };
type KeepTransferFeedback = { status: 'error'; message: string } | (GoogleTasksImportKeepResult & { removeRequested: boolean });

function requestFailure(failure: unknown) {
  return failure instanceof ApiError && failure.status === 401
    ? 'Your PantryDB session expired. Sign in again and retry.'
    : 'Could not complete the request. Check that the PantryDB server is running and try again.';
}

function integrationRequestFailure(failure: unknown, detailStatuses: number[]) {
  return failure instanceof ApiError && detailStatuses.includes(failure.status) ? failure.message : requestFailure(failure);
}

function tasksRequestFailure(failure: unknown) {
  return integrationRequestFailure(failure, [403, 409, 422, 502, 503]);
}

function settingsRequestFailure(failure: unknown, fallback = requestFailure(failure)) {
  return failure instanceof ApiError && [401, 403, 409, 422, 502, 503].includes(failure.status) ? failure.message : fallback;
}

function tasksListOptions(lists: GoogleTasksRemoteList[]) {
  const idsByLabel = new Map<string, string[]>();
  const options = lists.map(({ id, title }) => {
    const label = title || 'Untitled list';
    const ids = idsByLabel.get(label);
    if (ids) ids.push(id);
    else idsByLabel.set(label, [id]);
    return { id, label };
  });
  return options.map(({ id, label }) => {
    const ids = idsByLabel.get(label);
    if (!ids || ids.length === 1) return { id, label };
    const suffix = id.slice(-6);
    const ambiguous = ids.some((other) => other !== id && other.slice(-6) === suffix);
    return { id, label: `${label} (${ambiguous ? id : suffix})` };
  });
}

function SetupBadge({ status, children }: { status: CheckStatus['status']; children: string }) {
  return <span className="setup-badge" data-status={status}>{children}</span>;
}

const visionPresets: AiPreset[] = [
  { id: 'gemini', label: 'Google Gemini (Free)', base_url: 'https://generativelanguage.googleapis.com/v1beta/openai',
    default_model: 'gemini-3.5-flash-lite', requires_api_key: true, docs_url: 'https://aistudio.google.com/apikey' },
  { id: 'groq', label: 'Groq (Free Vision)', base_url: 'https://api.groq.com/openai/v1',
    default_model: 'qwen/qwen3.8-27b', requires_api_key: true, docs_url: 'https://console.groq.com/keys' },
  { id: 'openrouter', label: 'OpenRouter (Free Vision)', base_url: 'https://openrouter.ai/api/v1',
    default_model: 'google/gemma-4-26b-a4b-it:free', requires_api_key: true, docs_url: 'https://openrouter.ai/keys' },
];

function validVisionBaseUrl(value: string, requireHttps: boolean) {
  if (!/^https?:\/\/[^/?#]+/i.test(value) || /[\s\\?#]/.test(value)) return false;
  try {
    const url = new URL(value);
    return Boolean(url.hostname && !value.split('/')[2].includes('@') && url.port !== '0'
      && (!requireHttps || url.protocol === 'https:'));
  } catch { return false; }
}

function VisionProviderForm({ credentials, busy, save, test, onClearCheck }: {
  credentials: SetupCredentials; busy: boolean; save: CredentialSave; test: () => void; onClearCheck: () => void;
}) {
  const savedProvider = credentials.llm_provider ?? '';
  const savedDraft = { provider: savedProvider, baseUrl: credentials.llm_base_url ?? '', model: credentials.llm_model ?? '', key: '' };
  const [draft, setDraft] = useState<typeof savedDraft>();
  const [validation, setValidation] = useState('');
  const { provider, baseUrl, model, key } = draft ?? savedDraft;
  const switching = provider !== savedProvider;
  const presets = credentials.ai_presets?.length ? credentials.ai_presets : visionPresets;
  const preset = presets.find(({ id }) => id === provider);
  const docs = safeHttpsUrl(preset?.docs_url);
  const savedKey = !switching && credentials.llm_api_key?.configured ? credentials.llm_api_key : undefined;
  const custom = provider === 'openai_compatible';
  const allowsBaseUrl = custom || provider === 'ollama';
  const clearsSavedKey = allowsBaseUrl && savedKey && !key.trim()
    && baseUrl.trim().replace(/\/+$/, '') !== savedDraft.baseUrl.replace(/\/+$/, '');

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy) return;
    const changes: SetupCredentialsUpdate = {};
    if (switching) changes.llm_provider = provider;
    if (allowsBaseUrl) {
      const url = baseUrl.trim();
      if (custom && !url) {
        setValidation('Enter the API base URL for your OpenAI-compatible provider.');
        return;
      }
      if (url && !validVisionBaseUrl(url, custom)) {
        setValidation(`Enter an ${custom ? 'HTTPS' : 'HTTP or HTTPS'} API base URL without credentials, query, or fragment.`);
        return;
      }
      if (switching ? url : url !== savedDraft.baseUrl) changes.llm_base_url = url;
    }
    if (provider) {
      const nextModel = model.trim();
      if (switching ? nextModel : nextModel !== savedDraft.model) changes.llm_model = nextModel;
      if (key.trim()) changes.llm_api_key = key.trim();
    }
    if (provider === 'ollama' && (switching || !credentials.toggles.ollama)) {
      changes.llm_provider = 'ollama';
      changes.ollama_enabled = true;
    }
    setValidation('');
    if (Object.keys(changes).length) save(changes, () => setDraft(undefined));
  }

  return <form className="stack" onSubmit={submit} noValidate>
    <label>Vision provider
      <select value={provider} disabled={busy} onChange={(event) => {
        const next = event.target.value as LlmProvider;
        if (next === provider) return;
        setDraft(next === savedProvider ? undefined : { provider: next, baseUrl: '', model: '', key: '' });
        setValidation('');
        onClearCheck();
      }}>
        {presets.map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
        <option value="openai_compatible">OpenAI-compatible API</option>
        <option value="ollama">Local Ollama (optional)</option>
        <option value="">Off</option>
      </select>
    </label>
    {provider === 'ollama' && <p className="muted">Local Ollama is optional and is not recommended on the free VM.</p>}
    {docs && <div className="actions">
      <a href={docs} target="_blank" rel="noopener noreferrer">Get free API key</a>
    </div>}
    {provider && <>
      <label>API key
        <input type="password" autoComplete="new-password" readOnly={busy} value={key} aria-describedby="vision-key-status"
          onChange={(event) => setDraft({ provider, baseUrl, model, key: event.target.value })} />
      </label>
      <p className="muted" id="vision-key-status">
        {savedKey ? <>Saved{savedKey.hint && <> · {savedKey.hint}</>}</> : 'No API key saved'}
        {preset?.requires_api_key && !savedKey && ' · Required to connect'}
      </p>
      {savedKey && <div className="actions">
        <button type="button" className="secondary" aria-disabled={busy} onClick={() => {
          if (!busy) save({ llm_api_key: '' }, () => setDraft((current) => current && { ...current, key: '' }));
        }}>Clear API key</button>
      </div>}
      <label>Model (optional)
        <input value={model} readOnly={busy} placeholder={preset?.default_model}
          onChange={(event) => setDraft({ provider, baseUrl, model: event.target.value, key })} />
      </label>
    </>}
    {allowsBaseUrl && <>
      <label>Base URL {custom ? '(required)' : '(optional)'}
        <input type="url" value={baseUrl} readOnly={busy} required={custom}
          placeholder={custom ? 'https://example.com/v1' : undefined}
          aria-invalid={Boolean(validation)} aria-describedby={validation ? 'vision-url-error' : undefined}
          onChange={(event) => {
            setDraft({ provider, baseUrl: event.target.value, model, key });
            setValidation('');
          }} />
      </label>
      {clearsSavedKey && <p className="muted" role="status">Changing the Base URL clears the saved API key.
        Enter a new key if the new endpoint requires one.</p>}
      {validation && <p className="notice error" role="alert" id="vision-url-error">{validation}</p>}
    </>}
    <div className="actions">
      <button type="submit" aria-disabled={busy}>Save AI settings</button>
      <button type="button" className="secondary" aria-disabled={busy} onClick={() => {
        if (!busy) test();
      }}>Test Vision</button>
    </div>
    <p className="muted">Test Vision checks your saved settings.</p>
  </form>;
}

function WholeFoodsStoreForm({ savedId, enabled, busy, save }: {
  savedId: string; enabled: boolean; busy: boolean; save: CredentialSave;
}) {
  const [storeId, setStoreId] = useState(savedId);
  const [invalid, setInvalid] = useState(false);

  function saveStore(next: string) {
    if (busy) return;
    if (next && (!/^[0-9]{1,10}$/.test(next) || !/[1-9]/.test(next))) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    save({ whole_foods_store_id: next }, () => setStoreId(next));
  }

  return <div className="stack">
    <button className="secondary provider-toggle" type="button" role="switch" aria-label="Whole Foods enabled"
      aria-checked={enabled} aria-disabled={busy} onClick={() => {
        if (!busy) save({ whole_foods_enabled: !enabled });
      }}>
      <span>Whole Foods</span><span className="provider-toggle-state" aria-hidden="true">{enabled ? 'On' : 'Off'}</span>
    </button>
    <form className="credential-form stack" onSubmit={(event) => {
      event.preventDefault();
      saveStore(storeId.trim());
    }}>
      <label>Whole Foods Store ID
        <input value={storeId} inputMode="numeric" autoComplete="off" readOnly={busy}
          aria-invalid={invalid} aria-describedby={invalid ? 'whole-foods-id-hint whole-foods-id-error' : 'whole-foods-id-hint'}
          onChange={(event) => { setStoreId(event.target.value); setInvalid(false); }} />
      </label>
      <p id="whole-foods-id-hint" className="muted">Choose your store on wholefoodsmarket.com, then open your browser’s Network tab and search for a product.
        Copy the <code>store</code> value from the <code>/api/search</code> request. Leave blank to clear.</p>
      {invalid && <p id="whole-foods-id-error" className="notice error" role="alert">
        Enter a Store ID with 1–10 digits and at least one nonzero digit.
      </p>}
      <div className="actions">
        <button aria-label="Save ID — Whole Foods" aria-disabled={busy}>Save ID</button>
        <button className="secondary danger" type="button" aria-label="Clear ID — Whole Foods" aria-disabled={busy || !savedId}
          onClick={() => { if (savedId) saveStore(''); }}>Clear ID</button>
      </div>
    </form>
  </div>;
}

function CredentialForm({ fields, busy, save }: { fields: CredentialField[]; busy: boolean; save: CredentialSave }) {
  const [empty, setEmpty] = useState(false);

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const values = new FormData(form);
    const changes: SetupCredentialsUpdate = {};
    for (const { name } of fields) {
      const value = String(values.get(name) ?? '').trim();
      if (value) changes[name] = value;
    }
    if (Object.keys(changes).length) save(changes, () => form.reset());
    else setEmpty(true);
  }

  return <form className="credential-form stack" onSubmit={submit} onChange={() => setEmpty(false)}>
    <p className="muted">Enter only the values you want to replace. Use Clear to remove a saved value.</p>
    {fields.map(({ name, label, status, masked }) => <div className="credential-field" key={name}>
      <label>{label}
        <input name={name} type={masked ? 'password' : 'text'} autoComplete={masked ? 'new-password' : 'off'}
          autoCapitalize="none" spellCheck={false} maxLength={8192} aria-describedby={name + '-status'} disabled={busy} />
      </label>
      {status.configured && <button className="secondary danger" type="button" disabled={busy} aria-label={'Clear ' + label}
        onClick={(event) => {
          const input = event.currentTarget.form?.elements.namedItem(name);
          setEmpty(false);
          save({ [name]: '' }, () => { if (input instanceof HTMLInputElement) input.value = ''; });
        }}>Clear</button>}
      <p className="muted credential-hint" id={name + '-status'}>
        {status.configured ? <>Saved{status.hint && <> · <span>{status.hint}</span></>}</> : 'No value saved'}
      </p>
    </div>)}
    <div className="actions"><button disabled={busy}>Save credentials</button></div>
    {empty && <p className="muted" role="status">Enter a new value before saving.</p>}
  </form>;
}

function providerFields(name: SetupProvider, credentials: SetupCredentials): CredentialField[] {
  if (name === 'google_tasks') return [
    { name: 'google_client_secret', label: 'Google client secret', status: credentials.google_client_secret, masked: true },
  ];
  if (name === 'keep') return [
    { name: 'keep_email', label: 'Keep email', status: credentials.keep_email, masked: true },
    { name: 'keep_master_token', label: 'Keep master token', status: credentials.keep_master_token, masked: true },
  ];
  if (name === 'kroger') return [
    { name: 'kroger_client_id', label: 'Kroger client ID', status: credentials.kroger_client_id, masked: true },
    { name: 'kroger_client_secret', label: 'Kroger client secret', status: credentials.kroger_client_secret, masked: true },
    { name: 'kroger_location_id', label: 'Kroger location ID', status: { configured: Boolean(credentials.kroger_location_id), hint: credentials.kroger_location_id } },
  ];
  return [];
}

function GoogleSetup({ auth, busy, test, children }: { auth: SetupStatus['auth']; busy: boolean; test: () => void; children?: ReactNode }) {
  return <article className="setup-row" aria-labelledby="setup-google">
    <div className="stack">
      <div className="setup-row-heading"><h3 id="setup-google">Google Sign-In</h3>
        <SetupBadge status={auth.google_configured ? 'ok' : 'not_configured'}>
          {auth.google_configured ? 'Configured' : auth.dev_auth_enabled ? 'Local demo only' : 'Not configured'}
        </SetupBadge>
      </div>
      <p className="muted">{auth.google_configured
        ? 'If Google Sign-In fails, check that this site’s URL is listed under Authorized JavaScript origins in Google Cloud.'
        : children ? 'Save your Google OAuth client ID below and register this site under Authorized JavaScript origins in Google Cloud.'
          : 'Run ./setup.sh to add your Google OAuth client ID and register this site under Authorized JavaScript origins in Google Cloud.'}</p>
      <p className="muted">{auth.allowed_emails_configured ? 'Sign-in is limited to allowed emails.' : 'No email allowlist is configured.'}{' '}
        {auth.secure_cookies ? 'Secure session cookies are enabled.' : 'Secure cookies are off; enable them when serving PantryDB over HTTPS.'}</p>
      <p className="muted">This check reads your server’s sign-in settings; it doesn’t contact Google.</p>
      <SetupGuide provider="google" />
      {children}
    </div>
    <div className="actions"><button className="secondary" disabled={busy} onClick={test}>Test connection</button></div>
  </article>;
}

function KeepListField({ name, title, lists }: { name: keyof KeepLists; title: string; lists: KeepRemoteList[] }) {
  const [value, setValue] = useState(title);
  const [custom, setCustom] = useState(false);
  const label = keepListLabels[name];
  const selection = !custom && lists.some((list) => list.title === value) ? value : '';

  return <div className="stack">
    {lists.length > 0 && <label>{label}
      <select name={selection ? name : undefined} value={selection} onChange={(event) => {
        const next = event.currentTarget.value;
        setCustom(!next);
        if (next) setValue(next);
      }}>
        <option value="">Custom list name…</option>
        {lists.map((list) => <option key={list.id} value={list.title}>{list.title}</option>)}
      </select>
    </label>}
    {!selection && <label>{lists.length ? 'Custom ' + label.toLowerCase() : label}
      <input name={name} value={value} onChange={(event) => {
        if (lists.length) setCustom(true);
        setValue(event.currentTarget.value);
      }} required maxLength={200} />
    </label>}
  </div>;
}

export function Settings({ refreshLists }: { refreshLists: () => Promise<void> }) {
  const [provider, setProvider] = useState<Provider>();
  const [keep, setKeep] = useState<KeepConfig>();
  const [keepListDiscovery, setKeepListDiscovery] = useState<KeepListDiscovery>();
  const [tasks, setTasks] = useState<GoogleTasksConfig>();
  const [tasksLists, setTasksLists] = useState<GoogleTasksRemoteList[]>();
  const [tasksSelection, setTasksSelection] = useState('');
  const [tasksAction, setTasksAction] = useState<TasksAction>();
  const [tasksConfigError, setTasksConfigError] = useState('');
  const [gmailConfigVersion, setGmailConfigVersion] = useState(0);
  const [tasksFeedback, setTasksFeedback] = useState<TasksFeedback>();
  const [keepTransferFeedback, setKeepTransferFeedback] = useState<KeepTransferFeedback>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [providerError, setProviderError] = useState('');
  const [wholeFoodsFeature, setWholeFoodsFeature] = useState<boolean>();
  const [wholeFoodsConfigError, setWholeFoodsConfigError] = useState('');
  const [wholeFoodsTestError, setWholeFoodsTestError] = useState('');
  const [keepError, setKeepError] = useState('');
  const [setup, setSetup] = useState<SetupStatus>();
  const [setupError, setSetupError] = useState('');
  const [credentials, setCredentials] = useState<SetupCredentials>();
  const [credentialsError, setCredentialsError] = useState('');
  const [credentialFeedback, setCredentialFeedback] = useState<{ scope: CredentialScope; message: string; error?: boolean }>();
  const [checks, setChecks] = useState<Partial<Record<SetupProvider, CheckStatus>>>({});
  const [azureStatusRefresh, setAzureStatusRefresh] = useState(0);
  const [azureAccountCheck, setAzureAccountCheck] = useState<AzureAccountCheck>();
  const azureAccountVersion = useRef(0);
  const [keepNeedsReconnect, setKeepNeedsReconnect] = useState(false);
  const mounted = useRef(false);
  const running = useRef(false);
  const keepConfigVersion = useRef(0);
  const keepTransferVersion = useRef(0);
  const tasksConfigVersion = useRef(0);
  const tasksHeading = useRef<HTMLHeadingElement>(null);
  const canLoadTasks = !tasksConfigError && tasks?.configured && tasks.connected;
  const canSyncTasks = canLoadTasks && Boolean(tasks.tasklist_id);
  const selectedTasksList = tasksLists?.find((list) => list.id === tasksSelection);
  const visionTest = checks.ai_vision;
  const visionStatus = visionTest ?? setup?.providers.ai_vision;
  const visionLabel = visionStatus?.status === 'error' ? 'Needs attention' : visionStatus?.status === 'ok'
    ? visionStatus.latency_ms === null ? 'Configured' : 'Connected' : 'Not configured';
  const wholeFoodsStatus = setup?.providers.whole_foods;
  const wholeFoodsCheck = checks.whole_foods ?? wholeFoodsStatus;
  const wholeFoodsSupported = wholeFoodsFeature !== undefined || wholeFoodsStatus !== undefined
    || credentials?.whole_foods_store_id !== undefined || provider === 'whole_foods';

  useEffect(() => {
    const url = new URL(window.location.href);
    const result = url.searchParams.get('tasks');
    if (result === null) return;
    if (result === 'connected') setTasksFeedback({ message: 'Google Tasks connected. Load your lists to choose a grocery list.' });
    if (result === 'denied') setTasksFeedback({ message: 'Google Tasks wasn’t connected. Try connecting again when you’re ready.', error: true });
    url.searchParams.delete('tasks');
    window.history.replaceState(window.history.state, '', url);
  }, []);

  useEffect(() => {
    let active = true;
    mounted.current = true;
    const keepVersion = keepConfigVersion.current;
    const tasksVersion = tasksConfigVersion.current;
    api<{ provider: Provider }>('/settings/grocery-provider').then((value) => {
      if (active) setProvider(value.provider);
    }).catch((failure) => {
      if (active) setProviderError(settingsRequestFailure(failure, 'Could not load your default store. Reload the page to try again.'));
    });
    api<RuntimeConfig>('/config').then((value) => {
      if (active) setWholeFoodsFeature(value.features?.whole_foods);
    }).catch((failure) => { if (active) setWholeFoodsConfigError(settingsRequestFailure(failure)); });
    api<KeepConfig>('/sync/keep/config').then((value) => {
      if (active && keepVersion === keepConfigVersion.current) setKeep(value);
    }).catch(() => {
      if (active && keepVersion === keepConfigVersion.current) setKeepError('Could not load Google Keep list settings. Reload the page to try again.');
    });
    api<GoogleTasksConfig>('/sync/tasks/config').then((value) => {
      if (active && tasksVersion === tasksConfigVersion.current) setTasks(value);
    }).catch((failure) => {
      if (active && tasksVersion === tasksConfigVersion.current) setTasksConfigError(tasksRequestFailure(failure));
    });
    api<SetupStatus>('/setup/status').then((value) => {
      if (active) setSetup(value);
    }).catch((failure) => { if (active) setSetupError(settingsRequestFailure(failure, setupUnavailable)); });
    api<SetupCredentials>('/setup/credentials').then((value) => {
      if (active) setCredentials(value);
    }).catch((failure) => { if (active) setCredentialsError(settingsRequestFailure(failure)); });
    return () => { active = false; mounted.current = false; };
  }, []);

  async function run(action: () => Promise<void>) {
    if (running.current) return;
    running.current = true;
    setBusy(true);
    setError('');
    setNotice('');
    try { await action(); }
    catch { if (mounted.current) setError('Could not save your settings. Check that the PantryDB server is running and try again.'); }
    finally { running.current = false; if (mounted.current) setBusy(false); }
  }

  async function loadSetup() {
    setSetupError('');
    try {
      const status = await api<SetupStatus>('/setup/status');
      if (!mounted.current) return;
      setSetup(status);
      if (status.providers.keep.status === 'error') {
        setChecks((current) => ({ ...current, keep: status.providers.keep }));
      }
    } catch (failure) { if (mounted.current) setSetupError(settingsRequestFailure(failure, setupUnavailable)); }
  }

  function refreshSetup() {
    void run(loadSetup);
  }

  function saveCredentials(scope: CredentialScope, changes: SetupCredentialsUpdate, onSaved?: () => void) {
    void run(async () => {
      setCredentialFeedback(undefined);
      if (scope === 'whole_foods') setWholeFoodsTestError('');
      let saved: SetupCredentials;
      try {
        saved = await api<SetupCredentials>('/setup/credentials', 'PUT', changes);
      } catch (failure) {
        if (!mounted.current) return;
        const status = failure instanceof ApiError ? failure.status : undefined;
        let message = requestFailure(failure);
        if (scope === 'whole_foods' || scope === 'ai_vision') {
          message = settingsRequestFailure(failure);
        } else if (scope === 'google_tasks') {
          message = tasksRequestFailure(failure);
        } else if (status === 403) {
          message = 'You do not have permission to change these settings. Sign in with an authorized Google account and try again.';
        } else if (status === 422) {
          message = scope === 'google' ? 'Check your values. Google OAuth client IDs must end in .apps.googleusercontent.com.'
            : 'The server rejected these credential values. Check them and try again.';
        }
        setCredentialFeedback({ scope, message, error: true });
        return;
      }
      if (!mounted.current) return;
      setCredentials(saved);
      onSaved?.();
      setCredentialFeedback({ scope, message: 'Settings saved.' });
      if (scope === 'ai_vision' || scope === 'ollama') {
        setChecks((current) => ({ ...current, ai_vision: undefined, ollama: undefined }));
        const configured = saved.toggles.ai_vision;
        if (configured !== undefined) {
          setSetup((current) => current && { ...current, providers: { ...current.providers, ai_vision: {
            provider: 'ai_vision', configured, status: configured ? 'ok' : 'not_configured', latency_ms: null, message: '',
          } } });
        }
      } else if (scope !== 'google') {
        setChecks((current) => ({ ...current, [scope]: undefined }));
      }
      if (scope === 'azure_standard') setAzureStatusRefresh((current) => current + 1);
      if (scope === 'keep') {
        keepConfigVersion.current += 1;
        setKeepListDiscovery(undefined);
        if (!saved.toggles.keep || !saved.keep_email.configured || !saved.keep_master_token.configured) {
          setKeepNeedsReconnect(false);
          setKeep((current) => current && { ...current, configured: false });
        }
      }
      const refreshTasks = scope === 'google_tasks' || changes.google_client_id !== undefined;
      if (changes.google_client_id !== undefined || changes.google_client_secret !== undefined) {
        setGmailConfigVersion((version) => version + 1);
      }
      if (refreshTasks) {
        setTasksLists(undefined);
        setTasksSelection('');
        setTasksFeedback(undefined);
      }
      await Promise.all([
        loadSetup(),
        scope === 'keep' && loadKeepConfig(),
        refreshTasks && loadTasksConfig(),
      ]);
    });
  }

  function feedback(scope: CredentialScope) {
    if (credentialFeedback?.scope !== scope) return null;
    return <p className={credentialFeedback.error ? 'notice error' : 'notice'} role={credentialFeedback.error ? 'alert' : 'status'}>
      {credentialFeedback.message}
    </p>;
  }

  function changeAzureAccount(status: 'signed_in' | 'not_signed_in') {
    azureAccountVersion.current++;
    setAzureAccountCheck({ status, live: false });
  }

  function testProvider(name: SetupProvider) {
    void run(async () => {
      const accountVersion = azureAccountVersion.current;
      if (name === 'whole_foods') {
        setWholeFoodsTestError('');
        setChecks((current) => ({ ...current, whole_foods: undefined }));
      }
      try {
        const check = await api<ProviderCheck>('/setup/test/' + name, 'POST');
        if (!mounted.current) return;
        setChecks((current) => ({ ...current, [name]: check }));
        if (name === 'azure_standard') {
          if (check.account_status && accountVersion === azureAccountVersion.current) {
            setAzureAccountCheck({ status: check.account_status, message: check.account_message, live: true });
          }
          setAzureStatusRefresh((current) => current + 1);
        }
        if (name === 'keep') {
          setKeepNeedsReconnect((current) => {
            if (check.status === 'ok' && check.latency_ms !== null) return false;
            return current || check.status === 'error' || (checks.keep ?? setup?.providers.keep)?.status === 'error';
          });
        }
      } catch (failure) {
        if (!mounted.current) return;
        if (name === 'ai_vision') {
          setChecks((current) => ({
            ...current, ai_vision: { status: 'error', latency_ms: null, message: settingsRequestFailure(failure) },
          }));
        } else if (name === 'whole_foods') {
          setWholeFoodsTestError(settingsRequestFailure(failure));
        } else if (name === 'google_tasks') {
          setTasksFeedback({ message: tasksRequestFailure(failure), error: true });
        } else if (name === 'keep' || (failure instanceof ApiError && failure.status === 401)) {
          setError(requestFailure(failure));
        } else {
          setChecks((current) => ({ ...current, [name]: { status: 'error', latency_ms: null } }));
        }
      }
    });
  }

  async function loadKeepConfig(synced?: boolean) {
    try {
      const value = await api<KeepConfig>('/sync/keep/config');
      setKeep(synced === false ? { ...value, configured: false } : value);
      setKeepError('');
    } catch {
      setKeepError('Could not refresh Google Keep list settings. Reload the page to try again.');
    }
  }

  async function loadTasksConfig(onLoaded?: () => void) {
    tasksConfigVersion.current += 1;
    try {
      const config = await api<GoogleTasksConfig>('/sync/tasks/config');
      if (!mounted.current) return;
      onLoaded?.();
      setTasks(config);
      setTasksConfigError('');
    } catch (failure) {
      if (mounted.current) setTasksConfigError(tasksRequestFailure(failure));
    }
  }

  function runTasks(action: TasksAction, work: () => Promise<void>) {
    if (busy || tasksAction || running.current) return;
    setTasksAction(action);
    void run(async () => {
      if (action !== 'import_keep') setTasksFeedback(undefined);
      try {
        await work();
      } catch (failure) {
        if (mounted.current) setTasksFeedback({ message: tasksRequestFailure(failure), error: true });
      } finally {
        if (mounted.current) setTasksAction(undefined);
      }
    });
  }

  function connectTasks() {
    runTasks('connect', async () => {
      const { auth_url } = await api<GoogleTasksOAuthStart>('/sync/tasks/oauth/start');
      if (!mounted.current) return;
      let destination: URL | undefined;
      try { destination = new URL(auth_url); }
      catch { destination = undefined; }
      if (destination?.protocol !== 'https:' || destination.origin !== 'https://accounts.google.com') {
        setTasksFeedback({ message: 'Could not open Google authorization. Retry Connect Google Tasks.', error: true });
        return;
      }
      window.location.assign(destination.href);
    });
  }

  function focusTasksHeadingIfActive(button: HTMLButtonElement) {
    if (document.activeElement === button) tasksHeading.current?.focus();
  }

  function retryTasksConfig(button: HTMLButtonElement) {
    runTasks('retry', () => loadTasksConfig(() => focusTasksHeadingIfActive(button)));
  }

  function disconnectTasks(button: HTMLButtonElement) {
    runTasks('disconnect', async () => {
      invalidateKeepTransfer();
      await api('/sync/tasks/connection', 'DELETE');
      if (!mounted.current) return;
      focusTasksHeadingIfActive(button);
      setTasks((current) => current && { ...current, connected: false, tasklist_id: null, tasklist_title: null, last_synced_at: null });
      setTasksLists(undefined);
      setTasksSelection('');
      setChecks((current) => ({ ...current, google_tasks: undefined }));
      setTasksFeedback({ message: 'Google Tasks disconnected.' });
      await Promise.all([loadTasksConfig(), loadSetup()]);
    });
  }

  function loadTasksLists() {
    runTasks('load', async () => {
      const { lists } = await api<GoogleTasksRemoteListsResponse>('/sync/tasks/lists');
      if (!mounted.current) return;
      setTasksLists(lists);
      setTasksSelection((current) => lists.some((list) => list.id === current)
        ? current : lists.find((list) => list.id === tasks?.tasklist_id)?.id ?? '');
    });
  }

  function saveTasksList(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selectedTasksList) return;
    runTasks('save', async () => {
      const value = await api<GoogleTasksConfig>('/sync/tasks/config', 'PUT', {
        tasklist_id: selectedTasksList.id, tasklist_title: selectedTasksList.title,
      });
      if (!mounted.current) return;
      setTasks(value);
      invalidateKeepTransfer();
      setTasksFeedback({ message: 'Google Tasks grocery list saved.' });
    });
  }

  function syncTasks() {
    runTasks('sync', async () => {
      const result = await api<GoogleTasksSyncResult>('/sync/tasks/run', 'POST');
      if (!mounted.current) return;
      const synced = result.status === 'synced';
      setTasks((current) => current && { ...current, last_synced_at: result.last_synced_at });
      setTasksFeedback({ message: result.message, error: !synced });
      await Promise.all([synced && refreshLists(), loadTasksConfig()]);
    });
  }

  function invalidateKeepTransfer() {
    keepTransferVersion.current += 1;
    setKeepTransferFeedback(undefined);
  }

  function transferKeepToTasks(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const title = String(form.get('keep_list_title') ?? '').trim();
    const removeRequested = form.has('remove_from_keep');
    const input: GoogleTasksImportKeepInput = {
      ...(title ? { keep_list_title: title } : {}),
      remove_from_keep: removeRequested,
    };
    runTasks('import_keep', async () => {
      const version = ++keepTransferVersion.current;
      setKeepTransferFeedback(undefined);
      try {
        const result = await api<GoogleTasksImportKeepResult>('/sync/tasks/import-keep', 'POST', input);
        if (mounted.current && version === keepTransferVersion.current) setKeepTransferFeedback({ ...result, removeRequested });
      } catch (failure) {
        if (mounted.current && version === keepTransferVersion.current) setKeepTransferFeedback({
          status: 'error',
          message: integrationRequestFailure(failure, [401, 403, 404, 409, 422, 502, 503]),
        });
      }
    });
  }

  function syncKeep() {
    void run(async () => {
      let result: { status: 'synced' | 'not_configured' };
      try {
        result = await api('/sync/keep/run', 'POST');
      } catch (failure) {
        setError(integrationRequestFailure(failure, [403, 409, 502]));
        return;
      }
      const synced = result.status === 'synced';
      if (synced) {
        setChecks((current) => ({ ...current, keep: { status: 'ok', latency_ms: null } }));
        setKeepNeedsReconnect(false);
        setNotice('Google Keep sync completed.');
      } else {
        setKeep((current) => current && { ...current, configured: false });
        setKeepListDiscovery(undefined);
        setNotice('No lists were synced. ' + keepSyncUnavailable);
      }
      await Promise.all([
        synced && refreshLists(),
        loadKeepConfig(synced),
      ]);
    });
  }

  function loadKeepLists() {
    if (busy) return;
    setKeepListDiscovery({ status: 'loading', lists: keepListDiscovery?.status === 'loaded' ? keepListDiscovery.lists : [] });
    void run(async () => {
      try {
        const { lists } = await api<KeepRemoteListsResponse>('/sync/keep/lists');
        setKeepListDiscovery({ status: 'loaded', lists });
      } catch (failure) {
        setKeepListDiscovery({ status: 'error', message: integrationRequestFailure(failure, [502]) });
      }
    });
  }

  function saveTitles(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const fields = new FormData(event.currentTarget);
    const lists = Object.fromEntries(['pantry', 'grocery', 'mains'].map((name) => [name, String(fields.get(name)).trim()])) as KeepLists;
    void run(async () => {
      try {
        const value = await api<KeepConfig>('/sync/keep/config', 'PUT', lists);
        if (!mounted.current) return;
        setKeep(value);
        invalidateKeepTransfer();
      } catch (failure) {
        if (mounted.current) setError(integrationRequestFailure(failure, [403, 422]));
        return;
      }
      setNotice('Google Keep list titles saved.');
    });
  }

  return <>
    <div className="page-heading"><p className="eyebrow">MAKE IT YOURS</p><h1>Settings &amp; Sync</h1><p>Choose your preferred store and configure grocery list sync.</p></div>
    {error && <p className="notice error" role="alert">{error}</p>}
    {notice && <p className="notice" role="status">{notice}</p>}
    <GmailReceiptSync refreshLists={refreshLists} configVersion={gmailConfigVersion} />
    <section className="panel stack" aria-labelledby="ai-setup">
      <div className="setup-row-heading">
        <h2 id="ai-setup" tabIndex={-1}>AI / Vision Provider</h2>
        {visionStatus && <SetupBadge status={visionStatus.status}>{visionLabel}</SetupBadge>}
        {visionStatus?.latency_ms != null && <span className="muted">{visionStatus.latency_ms} ms</span>}
      </div>
      <p className="muted">Photo scanning needs a vision-capable model. Gemini, Groq, and OpenRouter offer free options;
        check the provider’s current quotas before setup.</p>
      {credentialsError ? <p className="muted" role="status">Could not load AI settings. {credentialsError}</p>
        : !credentials ? <p role="status">Loading AI settings…</p>
          : credentials.llm_provider === undefined ? <p className="muted">AI provider settings are not available on this server.</p>
            : <VisionProviderForm credentials={credentials} busy={busy}
              save={(changes, onSaved) => saveCredentials('ai_vision', changes, onSaved)}
              test={() => testProvider('ai_vision')}
              onClearCheck={() => setChecks((current) => ({ ...current, ai_vision: undefined }))} />}
      {feedback('ai_vision')}
      {visionTest?.message && <p className={visionTest.status === 'ok' ? 'notice' : 'notice error'}
        role={visionTest.status === 'ok' ? 'status' : 'alert'}>{visionTest.message}</p>}
      <div className="actions">
        <a href="https://github.com/danielrp90/PantryDB/blob/main/docs/deployment.md#pantry-photo-scanning"
          target="_blank" rel="noopener noreferrer">Read the photo scanning setup guide</a>
      </div>
    </section>
    <section className="panel stack" aria-labelledby="tasks-list-settings">
      <div className="setup-row-heading"><h2 id="tasks-list-settings" ref={tasksHeading} tabIndex={-1}>Google Tasks</h2>
        <SetupBadge status="ok">Recommended</SetupBadge></div>
      <p className="muted">Connect with one tap on your phone after setup, then sync a Google Tasks list with your PantryDB grocery list.</p>
      {tasksFeedback && <p className={tasksFeedback.error ? 'notice error' : 'notice'}
        role={tasksFeedback.error ? 'alert' : 'status'}>{tasksFeedback.message}</p>}
      {tasksConfigError && <>
        <p className="notice error" role="alert">Could not load Google Tasks settings. {tasksConfigError}</p>
        <div className="actions"><button className="secondary" aria-disabled={busy}
          onClick={(event) => retryTasksConfig(event.currentTarget)}>Retry Google Tasks settings</button></div>
      </>}
      {!tasks && !tasksConfigError && <p role="status">Loading Google Tasks settings…</p>}
      {tasks && !tasksConfigError && <>
        {!tasks.configured && <p className="muted">Enable Google Tasks and save the OAuth client credentials in the Setup Checklist below.</p>}
        {tasks.connected ? <>
          <p>Google Tasks is connected.</p>
          {tasks.tasklist_id && <p>Grocery list: {tasks.tasklist_title || 'Untitled list'}</p>}
          {tasks.last_synced_at && <p>Last synced: {new Date(tasks.last_synced_at).toLocaleString()}</p>}
          <div className="actions">
            {canLoadTasks && <button className="secondary" aria-disabled={busy} onClick={loadTasksLists}>
              {tasksAction === 'load' ? 'Loading Tasks lists…' : tasksLists ? 'Refresh Tasks lists' : 'Load Tasks lists'}
            </button>}
            {canLoadTasks && <button className="secondary" aria-disabled={busy} onClick={connectTasks}>Reconnect Google Tasks</button>}
            <button className="secondary danger" aria-disabled={busy} onClick={(event) => disconnectTasks(event.currentTarget)}>Disconnect</button>
          </div>
          {canLoadTasks && tasksLists?.length === 0 && <p className="muted" role="status">
            No lists found in Google Tasks. Create a list there, then refresh.
          </p>}
          {canLoadTasks && !!tasksLists?.length && <form className="stack" onSubmit={saveTasksList}>
            <label>Google Tasks grocery list
              <select value={tasksSelection} disabled={busy} onChange={(event) => setTasksSelection(event.currentTarget.value)}>
                <option value="">Choose a list…</option>
                {tasksListOptions(tasksLists).map(({ id, label }) => <option key={id} value={id}>{label}</option>)}
              </select>
            </label>
            <div className="actions"><button disabled={!selectedTasksList} aria-disabled={busy}>Save grocery list</button></div>
          </form>}
          {canSyncTasks && <div className="actions"><button aria-label="Sync now — Google Tasks"
            aria-disabled={busy} onClick={syncTasks}>Sync now</button></div>}
          {tasksAction === 'sync' && !tasksFeedback && <p className="muted" role="status">Syncing Google Tasks…</p>}
          {canSyncTasks && keep && <section className="stack keep-transfer" aria-labelledby="keep-transfer-heading">
            <h3 id="keep-transfer-heading">Transfer from Google Keep</h3>
            {keep.configured ? <>
              <p className="muted" id="keep-transfer-description">
                Only unchecked items are transferred. If removal is enabled, items already in Google Tasks are also removed from Google Keep.
              </p>
              <form className="stack" onSubmit={transferKeepToTasks}>
                <label>Keep checklist title (optional)
                  <input name="keep_list_title" maxLength={200} placeholder={keep.lists.grocery || 'Grocery List'} onChange={invalidateKeepTransfer} />
                </label>
                <label className="keep-transfer-remove">
                  <input name="remove_from_keep" type="checkbox" defaultChecked aria-describedby="keep-transfer-description" onChange={invalidateKeepTransfer} />
                  Remove transferred items from Google Keep
                </label>
                <div className="actions"><button type="submit" aria-disabled={busy}>
                  {tasksAction === 'import_keep' ? 'Transferring from Keep…' : 'Transfer Keep list to Tasks'}
                </button></div>
              </form>
              {tasksAction === 'import_keep' && <p className="muted" role="status">Transferring items from Google Keep to Google Tasks…</p>}
              {keepTransferFeedback && (keepTransferFeedback.status === 'transferred' ? <>
                <p className="notice" role="status">{keepTransferFeedback.message}</p>
                {keepTransferFeedback.transferred.length > 0 && <p>
                  Transferred ({keepTransferFeedback.transferred.length}): {keepTransferFeedback.transferred.join(', ')}
                </p>}
                {keepTransferFeedback.skipped.length > 0 && <p>
                  Already in Tasks ({keepTransferFeedback.skipped.length}): {keepTransferFeedback.skipped.join(', ')}
                </p>}
                {!keepTransferFeedback.removed_from_keep && (keepTransferFeedback.transferred.length > 0 || keepTransferFeedback.skipped.length > 0)
                  && <p className="muted">Some or all of these items remain in Google Keep.
                    {keepTransferFeedback.removeRequested && ' Review the checklist in Google Keep before retrying the transfer to the same Google Tasks list.'}
                  </p>}
              </> : <p className="notice error" role="alert">{keepTransferFeedback.message}</p>)}
            </> : <p className="muted">Configure Google Keep in the Setup Checklist below before transferring.</p>}
          </section>}
        </> : <div className="actions"><button disabled={!tasks.configured} aria-disabled={busy} onClick={connectTasks}>Connect Google Tasks</button></div>}
      </>}
    </section>
    <AzureStandardSync refreshLists={refreshLists} statusRefresh={azureStatusRefresh} onAccountChange={changeAzureAccount} />
    <section className="panel stack" aria-labelledby="setup-heading">
      <h2 id="setup-heading">Setup Checklist</h2>
      {credentialsError && <p className="muted" role="status">Live credential editing is unavailable. You can still use the setup guides and test connections.</p>}
      {setupError && <p className="notice error" role="alert">Could not load setup status. {setupError}</p>}
      {!setup && (setupError
        ? <div className="actions"><button className="secondary" disabled={busy} onClick={refreshSetup}>Retry setup status</button></div>
        : <p role="status">Loading setup status…</p>)}
      {setup && <>
        {setup.database === 'error' && <p className="notice error" role="alert">The database is unavailable. Check that the database container is running, then check setup again.</p>}
        {(keepNeedsReconnect || (checks.keep ?? setup.providers.keep).status === 'error') && <div className="notice error setup-reconnect">
          <div role="alert"><h3>Reconnect Google Keep</h3>
            <p>{credentials
              ? 'PantryDB couldn’t connect to Google Keep. If access has expired, save your renewed credentials below and re-test the connection.'
              : 'PantryDB couldn’t connect to Google Keep. If access has expired, renew it for the Keep account in ./setup.sh, apply your updated settings with docker compose up -d, and try again.'}</p></div>
          <div className="actions"><button className="secondary" disabled={busy} onClick={() => testProvider('keep')}>Re-test connection</button></div>
        </div>}
        <GoogleSetup auth={setup.auth} busy={busy} test={refreshSetup}>
          {credentials && <>
            <CredentialForm busy={busy} save={(changes, onSaved) => saveCredentials('google', changes, onSaved)} fields={[
              { name: 'google_client_id', label: 'Google OAuth client ID', status: {
                configured: Boolean(credentials.google_client_id), hint: credentials.google_client_id,
              } },
              { name: 'allowed_emails', label: 'Allowed emails (comma-separated)', status: {
                configured: credentials.allowed_emails_configured,
                hint: `${credentials.allowed_emails_count} allowed email${credentials.allowed_emails_count === 1 ? '' : 's'}`,
              } },
            ]} />
            {feedback('google')}
          </>}
        </GoogleSetup>
        {setupProviders.map((name) => {
          const check = checks[name] ?? setup.providers[name];
          if (!check) return null;
          const isAzure = name === 'azure_standard';
          const liveAzureCheck = isAzure && checks.azure_standard;
          const label = check.status === 'error' ? 'Needs attention' : check.status === 'not_configured' ? 'Not configured'
            : isAzure && liveAzureCheck ? 'Catalog reachable'
            : check.latency_ms === null ? 'Configured' : 'Connected';
          const fields = credentials ? providerFields(name, credentials) : [];
          return <article className="setup-row" key={name} aria-labelledby={'setup-' + name}>
            <div className="stack">
              <div className="setup-row-heading"><h3 id={'setup-' + name}>{setupNames[name]}</h3>
                <SetupBadge status={check.status}>{label}</SetupBadge>
                {check.latency_ms !== null && <span className="muted">{check.latency_ms} ms</span>}
              </div>
              <p className="muted">{isAzure
                ? liveAzureCheck ? `Public catalog: ${check.message ?? (credentials ? liveSetupHints : setupHints).azure_standard}`
                  : 'This row tests public catalog access separately from your Azure Standard account.'
                : check.status !== 'ok' ? (credentials ? liveSetupHints : setupHints)[name]
                : check.latency_ms === null ? 'Settings are present; no connection timing was reported.' : 'The connection test passed.'}</p>
              {isAzure && azureAccountCheck && <div role="status">
                <p>Azure Standard account{azureAccountCheck.live ? ' (last live check)' : ''}: {azureAccountLabels[azureAccountCheck.status]}</p>
                {azureAccountCheck.message && <p className="muted">{azureAccountCheck.message}</p>}
              </div>}
              {name === 'keep' && keep && !keep.configured && <p className="muted">{keepSyncUnavailable}</p>}
              <SetupGuide provider={name} redirectUri={name === 'google_tasks' ? tasks?.redirect_uri : undefined} />
              {credentials && <>
                <button className="secondary provider-toggle" type="button" role="switch" aria-label={setupNames[name] + ' enabled'}
                  aria-checked={credentials.toggles[name]} disabled={busy}
                  onClick={() => saveCredentials(name, { [name + '_enabled']: !credentials.toggles[name] })}>
                  <span>{setupNames[name]}</span><span className="provider-toggle-state" aria-hidden="true">{credentials.toggles[name] ? 'On' : 'Off'}</span>
                </button>
                {fields.length > 0 && <CredentialForm fields={fields} busy={busy} save={(changes, onSaved) => saveCredentials(name, changes, onSaved)} />}
                {feedback(name)}
              </>}
            </div>
            <div className="actions">
              <button className="secondary" disabled={busy} onClick={() => testProvider(name)}>Test connection</button>
              {name === 'google_tasks' && canSyncTasks && <button aria-label="Sync now — Google Tasks (Setup Checklist)"
                aria-disabled={busy} onClick={syncTasks}>Sync now</button>}
              {name === 'keep' && <button aria-label="Sync now — Google Keep" disabled={busy || !keep?.configured} onClick={syncKeep}>Sync now</button>}
            </div>
          </article>;
        })}
      </>}
    </section>
    <section className="panel stack" aria-labelledby="grocery-providers-heading">
      <h2 id="grocery-providers-heading">Grocery Providers</h2>
      {providerError && <p className="notice error" role="alert">{providerError}</p>}
      {!provider && !providerError && <p role="status">Loading store setting…</p>}
      {provider && <form className="form-grid" onSubmit={(event) => {
        event.preventDefault();
        if (busy) return;
        const next = new FormData(event.currentTarget).get('provider');
        void run(async () => {
          setProviderError('');
          try {
            const saved = await api<{ provider: Provider }>('/settings/grocery-provider', 'PUT', { provider: next });
            setProvider(saved.provider);
            setNotice(`Default store set to ${storeNames[saved.provider]}.`);
          } catch (failure) {
            setProviderError(settingsRequestFailure(failure));
          }
        });
      }}>
        <label>Default store<select name="provider" defaultValue={provider}>
          {Object.entries(storeNames).filter(([value]) => value !== 'whole_foods' || wholeFoodsSupported)
            .map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select></label>
        <div className="actions"><button aria-disabled={busy}>Save store</button></div>
      </form>}
      {wholeFoodsConfigError && <p className="notice error" role="alert">Could not load grocery provider availability. {wholeFoodsConfigError}</p>}
      {wholeFoodsSupported && <article className="whole-foods-settings stack" aria-labelledby="whole-foods-settings">
        <div className="setup-row-heading">
          <h3 id="whole-foods-settings">Whole Foods</h3>
          <SetupBadge status={wholeFoodsCheck?.status ?? (wholeFoodsFeature === true ? 'ok' : 'not_configured')}>
            {wholeFoodsCheck?.status === 'error' ? 'Needs attention'
              : wholeFoodsCheck?.status === 'ok' ? (wholeFoodsCheck.latency_ms === null ? 'Configured' : 'Connected')
                : wholeFoodsFeature === true && !wholeFoodsCheck ? 'Configured' : 'Not configured'}
          </SetupBadge>
          {wholeFoodsCheck?.latency_ms != null && <span className="muted">{wholeFoodsCheck.latency_ms} ms</span>}
        </div>
        <p className="muted">Set the Whole Foods catalog location for this PantryDB installation. Save your Store ID and turn Whole Foods on before testing.</p>
        {credentials?.whole_foods_store_id !== undefined && <WholeFoodsStoreForm savedId={credentials.whole_foods_store_id}
          enabled={credentials.toggles.whole_foods ?? false} busy={busy}
          save={(changes, onSaved) => saveCredentials('whole_foods', changes, onSaved)} />}
        {credentialsError && <p className="notice error" role="alert">Could not load Whole Foods settings. {credentialsError}</p>}
        {feedback('whole_foods')}
        <div className="actions">
          <button className="secondary" aria-label="Test Connection — Whole Foods" aria-disabled={busy}
            onClick={() => { if (!busy) testProvider('whole_foods'); }}>Test Connection</button>
        </div>
        {wholeFoodsTestError && <p className="notice error" role="alert">{wholeFoodsTestError}</p>}
        {checks.whole_foods?.message && <p className={checks.whole_foods.status === 'error' ? 'notice error' : 'notice'}
          role={checks.whole_foods.status === 'error' ? 'alert' : 'status'}>{checks.whole_foods.message}</p>}
      </article>}
    </section>
    <section className="panel stack" aria-labelledby="keep-list-settings"><h2 id="keep-list-settings">Google Keep</h2>
      <p className="muted">Optional alternative to Google Tasks for list sync.</p>
      {keepError && <p className="notice error" role="alert">{keepError}</p>}
      {!keep && !keepError && <p role="status">Loading sync settings…</p>}
      {keep && <>
        <p className="muted">{keep.configured ? 'Keep sync is configured.' : 'Keep sync is not configured on the server. Google sign-in does not authorize Keep.'}</p>
        {keep.last_synced_at && <p>Last synced: {new Date(keep.last_synced_at).toLocaleString()}</p>}
        <div className="actions"><button className="secondary keep-list-load" type="button" onClick={loadKeepLists} aria-disabled={busy}>
          {keepListDiscovery?.status === 'loading' ? 'Loading Keep lists…'
            : keepListDiscovery?.status === 'loaded' ? 'Refresh Keep lists' : 'Load Keep lists'}
        </button></div>
        {keepListDiscovery?.status === 'loading' && <p className="muted" role="status">Loading checklist titles from Google Keep…</p>}
        {keepListDiscovery?.status === 'loaded' && <p className="muted" role="status">
          {keepListDiscovery.lists.length ? 'Choose a Google Keep list or enter a custom title.'
            : 'No checklists found in Google Keep. You can still type list titles below.'}
        </p>}
        {keepListDiscovery?.status === 'error' && <p className="notice error" role="alert">
          {keepListDiscovery.message} You can still type list titles below.
        </p>}
        <form className="form-grid keep-list-form" onSubmit={saveTitles}>
          {(Object.keys(keepListLabels) as (keyof KeepLists)[]).map((name) =>
            <KeepListField key={name + ':' + keep.lists[name]} name={name} title={keep.lists[name]}
              lists={keepListDiscovery && keepListDiscovery.status !== 'error' ? keepListDiscovery.lists : []} />
          )}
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
