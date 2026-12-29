import '@testing-library/jest-dom/vitest';
import type { EventEmitter } from 'node:events';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { afterAll, afterEach, beforeAll, describe, expect, expectTypeOf, it, vi } from 'vitest';
import { App } from './App';
import { Shopping } from './Shopping';
import type { AzureCartPushItem, BootstrapResponse, GmailReceiptStatus, GmailReceiptSyncResult, GoogleTasksConfig, GoogleTasksImportKeepResult, Item, ItemInput, ListName, MealPlan, Product, ProviderCheck, Recipe, RecipeMissingToCartResult, RecipePreview, RuntimeConfig, SetupCredentials, SetupProvider, SetupStatus, WalmartGroceryCartResult } from './api';

const user = { id: 9, name: 'Demo User', email: 'user@example.com' };
const item = (id: number, name: string, fields: Partial<Item> = {}): Item => ({
  id, name, simple_id: name.toLowerCase(), quantity: '2', category: 'Produce',
  product_id: null, price: null, size: null, unit_price: null, ...fields,
});
const product = (id: string, description: string, price: string): Product => ({
  product_id: id === 'short' ? 29 : 42,
  provider: 'azure_standard', provider_product_id: id, description, price, category: 'Grains',
  size: '16 oz', unit_price: '0.125', size_unit: 'oz', stock_status: 'IN_STOCK',
});
const wholeFoodsUrl = 'https://www.amazon.com/gp/product/B012345678?fpw=alm&almBrandId=VUZHIFdob2xlIEZvb2Rz';
const azureProductUrl = 'https://www.azurestandard.com/shop/product/grains/rice/123';
const azureSpoofedProductUrl = 'https://azurestandard.com.evil.example/shop/product/x/1';
const azureSpoofedCartUrl = 'https://azurestandard.com@evil.example/cart';
const runtimeConfig: RuntimeConfig = {
  google_client_id: '', dev_auth_enabled: true, secure_cookies: false, allowed_emails_configured: false,
  default_grocery_provider: 'azure_standard', features: { azure_standard: false, kroger: false, themealdb: false, ollama: false, keep: false, google_tasks: false },
};
const integrationCheck = (provider: SetupProvider, status: ProviderCheck['status'], latency_ms: number | null = null): ProviderCheck => ({
  provider, status, configured: status !== 'not_configured', latency_ms, message: 'private diagnostic from adapter',
});
const setupStatus: SetupStatus = {
  ready: true, database: 'ok', auth: {
    google_configured: false, dev_auth_enabled: true, secure_cookies: false, allowed_emails_configured: false,
  },
  providers: {
    google_tasks: integrationCheck('google_tasks', 'not_configured'),
    keep: integrationCheck('keep', 'not_configured'),
    azure_standard: integrationCheck('azure_standard', 'ok'),
    kroger: integrationCheck('kroger', 'not_configured'),
    themealdb: integrationCheck('themealdb', 'ok'),
    ollama: integrationCheck('ollama', 'error'),
  },
};
const keepConfig = { configured: false, lists: { pantry: 'Pantry List', grocery: 'Grocery List', mains: 'MealPlannerMains' }, mains: [], last_synced_at: null };
const tasksConfig: GoogleTasksConfig = {
  configured: false, connected: false, tasklist_id: null, tasklist_title: null, last_synced_at: null,
  redirect_uri: 'https://pantry.example.com/api/sync/tasks/oauth/callback',
};
const gmailBase = '/integrations/gmail';
const gmailDisconnected: GmailReceiptStatus = {
  configured: false, connected: false, scope_granted: false, last_synced_at: null,
  redirect_uri: 'https://pantry.example.com/api/integrations/gmail/oauth/callback',
};
const gmailConnected: GmailReceiptStatus = { ...gmailDisconnected, configured: true, connected: true, scope_granted: true };
const gmailSyncResult: GmailReceiptSyncResult = {
  status: 'ok', scanned_messages: 7, imported_receipts: 3, skipped_receipts: 4, items_added: 5,
  items_updated: 2, walmart_item_ids_captured: 1, last_synced_at: '2026-01-08T18:00:00Z', message: 'Pantry updated.',
};
const walmartCartPath = '/integrations/walmart/cart-link/from-grocery';
const azureBase = '/sync/azure-standard';
const azureStatusPath = azureBase + '/status?check_catalog=true';
const azureDisconnected = {
  connected: false, session_expired: false, account_hint: null, last_synced_at: null,
  imported_orders_count: 0, imported_lines_count: 0,
};
const azureSyncedAt = '2026-01-08T18:00:00Z';
const azureConnected = {
  ...azureDisconnected, connected: true, account_hint: '••••.com', last_synced_at: azureSyncedAt,
  imported_orders_count: 2, imported_lines_count: 4,
};
const azureSyncResult = {
  status: 'synced', message: 'Imported 4 items from 2 Azure Standard orders.', orders_fetched: 2,
  items_imported: 4, items_skipped: 0, pantry_items_created: 3, pantry_items_updated: 1, last_synced_at: azureSyncedAt,
};
const bootstrapConfig = { ...runtimeConfig, dev_auth_enabled: false, bootstrap_available: true };
const googleClientId = 'example-client.apps.googleusercontent.com';
const bootstrapResponse: BootstrapResponse = { google_client_id: googleClientId, allowed_emails_configured: true, bootstrap_available: true };
const recoveryConfig = { ...bootstrapConfig, ...bootstrapResponse };
const notSaved = { configured: false, hint: null };
const credentialStatus: SetupCredentials = {
  google_client_id: googleClientId, allowed_emails_configured: true, allowed_emails_count: 2,
  google_client_secret: notSaved,
  kroger_location_id: '01234567', kroger_client_id: { configured: true, hint: '••••1234' },
  kroger_client_secret: { configured: true, hint: '••••abcd' },
  keep_email: { configured: true, hint: '••••.com' }, keep_master_token: notSaved,
  toggles: { azure_standard: true, kroger: true, themealdb: true, ollama: false, keep: false, google_tasks: false },
};
type Reply = [status: number, data?: unknown];
type Handler = (body: unknown) => Reply | Promise<Reply>;
const success = (value: unknown): Handler => () => [200, value];
const unavailable: Handler = () => [503, { detail: 'Not configured' }];
const aiSetupHint = 'Configure a vision-capable AI provider in Settings → AI / Vision Provider.';
const aiNotConfigured: Handler = () => [503, { detail: aiSetupHint }];
const requestBody = ({ body }: RequestInit) => body instanceof FormData ? body : body ? JSON.parse(String(body)) : undefined;

function deferredReply() {
  let respond!: (reply: Reply) => void;
  const pending = new Promise<Reply>((resolve) => { respond = resolve; });
  return { handler: vi.fn(() => pending), respond };
}

function fakeApi(options: { signedIn?: boolean; grocery?: Item[]; pantry?: Item[]; routes?: Record<string, Handler> } = {}) {
  let signedIn = options.signedIn ?? true;
  let id = 100;
  const items: Record<ListName, Item[]> = { grocery: [...(options.grocery ?? [])], pantry: [...(options.pantry ?? [])] };
  const fetcher = vi.fn(async (url: string, request: RequestInit) => {
    expect(request.credentials).toBe('include');
    const path = url.replace(/^\/api/, '');
    const method = request.method ?? 'GET';
    const body = requestBody(request);
    const reply = (status: number, data?: unknown) => new Response(data === undefined ? null : JSON.stringify(data), { status });
    const handler = options.routes?.[method + ' ' + path];
    if (handler) return reply(...await handler(body));
    if (path === '/auth/me') return signedIn ? reply(200, user) : reply(401);
    if (path === '/config') return reply(200, runtimeConfig);
    if (path === '/sync/tasks/config' && method === 'GET') return reply(200, tasksConfig);
    if (path === gmailBase + '/status' && method === 'GET') return reply(200, gmailDisconnected);
    if (path === azureStatusPath && method === 'GET') return reply(200, azureDisconnected);
    if (path === '/auth/dev-login') { signedIn = true; return reply(200, user); }
    if (path === '/auth/logout') { signedIn = false; return reply(204); }
    if (path === '/grocery/summary') {
      const categories: Record<string, number> = {};
      for (const row of items.grocery) categories[row.category] = (categories[row.category] ?? 0) + Number(row.price ?? 0) * Number(row.quantity);
      return reply(200, {
        estimated_total: Object.values(categories).reduce((sum, value) => sum + value, 0).toFixed(2),
        categories, unpriced_items: items.grocery.filter(({ price }) => price == null).length,
      });
    }
    const match = /^\/(grocery|pantry)(?:\/(\d+))?(?:\/(check|enrich))?$/.exec(path);
    if (match) {
      const name = match[1] as ListName;
      const index = items[name].findIndex((row) => row.id === Number(match[2]));
      if (method === 'GET') return reply(200, items[name]);
      const input = body as ItemInput;
      if (method === 'POST' && !match[2]) {
        const entry = item(++id, input.name, input);
        items[name].push(entry);
        return reply(201, entry);
      }
      if (index === -1) return reply(404, { detail: 'Item not found' });
      if (match[3] === 'check') {
        const [moved] = items[name].splice(index, 1);
        items[name === 'grocery' ? 'pantry' : 'grocery'].push({ ...moved, id: ++id });
        return reply(200, moved);
      }
      if (match[3] === 'enrich') {
        items[name][index] = { ...items[name][index], price: '1.25', product_id: 80 };
        return reply(200, items[name][index]);
      }
      if (method === 'PATCH') {
        items[name][index] = { ...items[name][index], ...input };
        if (input.name) {
          const simple_id = input.name.toLowerCase().trim().replace(/\s+/g, ' ');
          if (simple_id !== items[name][index].simple_id) {
            items[name][index] = { ...items[name][index], simple_id, product_id: null };
          }
        }
        return reply(200, items[name][index]);
      }
      if (method === 'DELETE') { items[name].splice(index, 1); return reply(204); }
    }
    throw new Error('Unexpected request: ' + method + ' ' + url);
  });
  vi.stubGlobal('fetch', fetcher);
  return {
    request(url: string, method: string) {
      const entry = fetcher.mock.calls.find(([path, request]) => path === '/api' + url && request.method === method);
      return entry && { body: requestBody(entry[1]) };
    },
    fetcher,
  };
}

afterEach(() => {
  cleanup();
  localStorage.clear();
  window.history.replaceState(null, '', '/');
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  delete window.google;
});

const click = (name: string | RegExp) => fireEvent.click(screen.getByRole('button', { name }));
const field = (label: string, value: string, scope: Pick<typeof screen, 'getByLabelText'> = screen) => fireEvent.change(scope.getByLabelText(label), { target: { value } });
const row = (name: string) => within(screen.getByRole('article', { name }));
const selectPage = (name: string | RegExp) => fireEvent.click(within(screen.getByRole('navigation')).getByRole('button', { name }));

async function renameGroceryItem(from: string, to: string) {
  selectPage('Grocery');
  fireEvent.click(row(from).getByRole('button', { name: 'Edit' }));
  field('Item name', to, row(from));
  click('Save changes');
  await screen.findByRole('article', { name: to });
  selectPage(/^Decisions/);
}

describe('pantry photo scanner', () => {
  const photo = new File(['photo bytes'], 'pantry.jpg', { type: 'image/jpeg' });
  const scannerRoutes = {
    'GET /setup/status': success(setupStatus),
    'GET /setup/credentials': success(credentialStatus),
    'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
    'GET /sync/keep/config': success(keepConfig),
  };

  async function openScanner() {
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Pantry');
    const entry = screen.getByRole('button', { name: 'Scan Photo' });
    expect(entry).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(entry);
    return within(screen.getByRole('region', { name: 'Pantry photo scanner' }));
  }

  it('scans a receipt, edits and selects items, then bulk saves and refreshes the pantry', async () => {
    const scan = deferredReply();
    const save = deferredReply();
    const pantry = vi.fn<Handler>().mockReturnValueOnce([200, []]).mockReturnValue([200, [item(100, 'Oat milk')]]);
    const api = fakeApi({ routes: {
      'POST /pantry/scan-photo': scan.handler, 'POST /pantry/bulk': save.handler, 'GET /pantry': pantry,
    } });
    await openScanner();
    selectPage('Grocery');
    expect(screen.queryByRole('button', { name: 'Scan Photo' })).not.toBeInTheDocument();
    selectPage('Pantry');
    expect(screen.getByRole('button', { name: 'Scan Photo' })).toHaveAttribute('aria-expanded', 'true');
    const scanner = within(screen.getByRole('region', { name: 'Pantry photo scanner' }));
    expect(scanner.getByText(/sends the photo to your configured AI provider.*third-party service.*does not store the photo/i))
      .toBeVisible();
    expect(scanner.getByRole('button', { name: 'Fridge / Pantry' })).toHaveAttribute('aria-pressed', 'true');
    const receipt = scanner.getByRole('button', { name: 'Receipt' });
    fireEvent.click(receipt);
    expect(receipt).toHaveAttribute('aria-pressed', 'true');
    expect(scanner.getByRole('button', { name: 'Fridge / Pantry' })).toHaveAttribute('aria-pressed', 'false');
    const input = scanner.getByLabelText('Take photo');
    expect(input).toHaveAttribute('accept', 'image/jpeg,image/png,image/webp');
    expect(input).toHaveAttribute('capture', 'environment');
    const scanButton = scanner.getByRole('button', { name: 'Scan for items' });
    expect(scanButton).toHaveAttribute('aria-disabled', 'true');
    fireEvent.change(input, { target: { files: [photo] } });
    scanButton.focus();
    fireEvent.click(scanButton);
    expect(scanButton).toHaveFocus();
    expect(scanButton).not.toBeDisabled();
    expect(scanButton).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(scanButton);
    expect(scan.handler).toHaveBeenCalledTimes(1);
    const request = api.request('/pantry/scan-photo', 'POST');
    expect(api.fetcher.mock.calls.find(([path]) => path === '/api/pantry/scan-photo')?.[1].headers).toBeUndefined();
    expect(request?.body).toBeInstanceOf(FormData);
    expect(request?.body.get('mode')).toBe('receipt');
    expect(request?.body.get('image')).toBe(photo);
    await act(async () => scan.respond([200, { items: [
      { name: 'Milk', quantity: '1', unit: null, category: 'Dairy' },
      { name: 'Eggs', quantity: 1, unit: 'dozen', category: 'Dairy' },
      { name: 'Bananas', quantity: 3, unit: null, category: 'Produce' },
    ] }]));

    const first = within(scanner.getByRole('group', { name: 'Item 1' }));
    expect(first.getByRole('checkbox', { name: 'Include item' })).toBeChecked();
    field('Item name', ' Oat milk ', first);
    field('Quantity', '2.5', first);
    field('Unit', ' 1 L ', first);
    field('Category', ' Drinks ', first);
    fireEvent.click(within(scanner.getByRole('group', { name: 'Item 2' })).getByRole('checkbox'));
    click('Remove item 3: Bananas');
    expect(scanner.queryByDisplayValue('Bananas')).not.toBeInTheDocument();
    click('Add missed item');
    field('Item name', 'Rice', within(scanner.getByRole('group', { name: 'Item 3' })));
    const saveButton = scanner.getByRole('button', { name: 'Add Selected to Pantry' });
    saveButton.focus();
    fireEvent.click(saveButton);
    expect(saveButton).toHaveFocus();
    expect(saveButton).not.toBeDisabled();
    expect(saveButton).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(saveButton);
    expect(save.handler).toHaveBeenCalledTimes(1);
    expect(save.handler).toHaveBeenCalledWith({ items: [
      { name: 'Oat milk', quantity: '2.5', unit: '1 L', category: 'Drinks' },
      { name: 'Rice', quantity: '1', unit: null, category: 'Uncategorized' },
    ] });
    await act(async () => save.respond([201, [item(100, 'Oat milk'), item(101, 'Rice')]]));
    expect(await screen.findByRole('article', { name: 'Oat milk' })).toBeInTheDocument();
    expect(pantry).toHaveBeenCalledTimes(2);
    expect(scanner.getByRole('status')).toHaveTextContent('Added 2 items to your pantry.');
    expect(scanner.getByRole('status')).toHaveFocus();
  });

  it.each(['Take photo', 'Choose from gallery'])('clears a pending file from %s but preserves an edited review across tabs', async (picker) => {
    const scan = vi.fn(success({ items: [
      { name: 'Milk', quantity: '1', unit: null, category: 'Dairy' },
      { name: 'Milk', quantity: '2', unit: null, category: 'Dairy' },
    ] }));
    fakeApi({ routes: { 'POST /pantry/scan-photo': scan } });
    const scanner = await openScanner();
    fireEvent.change(scanner.getByLabelText('Take photo'), { target: { files: [photo] } });
    click('Scan for items');
    const review = within(await scanner.findByRole('region', { name: 'Review scanned items' }));
    expect(review.getByRole('button', { name: 'Remove item 1: Milk' })).toBeVisible();
    expect(review.getByRole('button', { name: 'Remove item 2: Milk' })).toBeVisible();
    field('Item name', 'Oat milk', within(review.getByRole('group', { name: 'Item 1' })));
    fireEvent.change(scanner.getByLabelText(picker), { target: { files: [photo] } });
    expect(scanner.getByRole('button', { name: 'Scan for items' })).toHaveAttribute('aria-disabled', 'false');
    selectPage('Grocery');
    expect(screen.queryByRole('region', { name: 'Review scanned items' })).not.toBeInTheDocument();
    selectPage('Pantry');
    const reopened = within(screen.getByRole('region', { name: 'Pantry photo scanner' }));
    expect(within(reopened.getByRole('group', { name: 'Item 1' })).getByLabelText('Item name'))
      .toHaveValue('Oat milk');
    expect(reopened.getByLabelText('Take photo')).toHaveValue('');
    expect(reopened.getByLabelText('Choose from gallery')).toHaveValue('');
    expect(reopened.getByRole('button', { name: 'Scan for items' })).toHaveAttribute('aria-disabled', 'true');
    click('Scan for items');
    expect(scan).toHaveBeenCalledTimes(1);
  });

  it.each([
    ['Take photo', new File(['gif'], 'photo.gif', { type: 'image/gif' }), 'Choose a JPEG, PNG, or WebP photo.'],
    ['Choose from gallery', new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'large.webp', { type: 'image/webp' }),
      'Choose a photo that is 10 MiB or smaller.'],
  ])('rejects an invalid file selected with %s before uploading', async (picker, file, message) => {
    const scan = vi.fn(success({ items: [] }));
    const api = fakeApi({ routes: { 'POST /pantry/scan-photo': scan } });
    const scanner = await openScanner();
    fireEvent.change(scanner.getByLabelText('Take photo'), { target: { files: [photo] } });
    fireEvent.change(scanner.getByLabelText(picker), { target: { files: [file] } });
    expect(scanner.getByRole('alert')).toHaveTextContent(message);
    expect(scanner.getByRole('button', { name: 'Scan for items' })).toHaveAttribute('aria-disabled', 'true');
    click('Scan for items');
    expect(api.request('/pantry/scan-photo', 'POST')).toBeUndefined();
    fireEvent.change(scanner.getByLabelText('Choose from gallery'), { target: {
      files: [new File([new Uint8Array(10 * 1024 * 1024)], 'limit.png', { type: 'image/png' })],
    } });
    expect(scanner.queryByRole('alert')).not.toBeInTheDocument();
    click('Scan for items');
    expect(await scanner.findByRole('status')).toHaveTextContent('No items to review');
    expect(scan).toHaveBeenCalledTimes(1);
  });

  it('allows a missed item after an empty scan and preserves edits when bulk save fails', async () => {
    const scan = vi.fn(success({ items: [] }));
    const save = vi.fn<Handler>().mockReturnValue([422, { detail: [{ loc: ['body', 'quantity'], msg: 'Invalid quantity' }] }]);
    fakeApi({ routes: { 'POST /pantry/scan-photo': scan, 'POST /pantry/bulk': save } });
    const scanner = await openScanner();
    const gallery = scanner.getByLabelText('Choose from gallery');
    expect(gallery).toHaveAttribute('accept', 'image/jpeg,image/png,image/webp');
    expect(gallery).not.toHaveAttribute('capture');
    fireEvent.change(gallery, { target: { files: [photo] } });
    click('Scan for items');
    expect(await scanner.findByRole('status')).toHaveTextContent('No items to review');
    expect(scan.mock.calls[0][0]).toBeInstanceOf(FormData);
    expect((scan.mock.calls[0][0] as FormData).get('mode')).toBe('pantry');
    expect((scan.mock.calls[0][0] as FormData).get('image')).toBe(photo);
    expect(gallery).toHaveValue('');
    expect(scanner.getByRole('button', { name: 'Scan for items' })).toHaveAttribute('aria-disabled', 'true');
    const addSelected = scanner.getByRole('button', { name: 'Add Selected to Pantry' });
    expect(addSelected).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(addSelected);
    expect(save).not.toHaveBeenCalled();
    click('Add missed item');
    fireEvent.click(addSelected);
    expect(scanner.getByRole('alert')).toHaveTextContent('Each selected item needs a name');
    expect(save).not.toHaveBeenCalled();
    const missed = within(scanner.getByRole('group', { name: 'Item 1' }));
    field('Item name', 'Tomatoes', missed);
    fireEvent.click(addSelected);
    await waitFor(() => expect(scanner.getByRole('alert')).toHaveTextContent('quantity: Invalid quantity'));
    expect(missed.getByLabelText('Item name')).toHaveValue('Tomatoes');
  });

  it.each([
    [503, 'ai_not_configured', 'Set up a vision provider first.'],
    [409, 'vision_not_supported', 'This model does not support images.'],
    [413, 'image_too_large', 'The image exceeds 10 MiB.'],
    [415, 'unsupported_image', 'Choose a JPEG, PNG, or WebP image.'],
    [422, 'invalid_upload', 'The photo could not be read.'],
    [502, 'ai_provider_unavailable', 'The provider could not scan the image.'],
  ])('shows the structured %s photo scan error', async (status, code, message) => {
    fakeApi({ routes: { ...scannerRoutes, 'POST /pantry/scan-photo': () => [status, { detail: { code, message } }] } });
    const scanner = await openScanner();
    fireEvent.change(scanner.getByLabelText('Take photo'), { target: { files: [photo] } });
    click('Scan for items');
    const alert = await scanner.findByRole('alert');
    expect(alert).toHaveTextContent(message);
    if (status === 503) {
      expect(alert).toHaveTextContent(/Gemini.*Groq.*OpenRouter/);
      expect(alert).toHaveTextContent('Settings → AI / Vision Provider');
      click('Open AI Settings');
      expect(await screen.findByRole('heading', { name: 'AI / Vision Provider' })).toHaveFocus();
      const guide = screen.getByRole('link', { name: 'Read the photo scanning setup guide' });
      expect(guide).toHaveAttribute('href', expect.stringContaining('#pantry-photo-scanning'));
      expect(guide).toHaveAttribute('target', '_blank');
      expect(guide).toHaveAttribute('rel', 'noopener noreferrer');
    } else {
      expect(scanner.queryByRole('button', { name: 'Open AI Settings' })).not.toBeInTheDocument();
    }
  });
});

describe('sign-in gate', () => {
  it('requires sign-in, supports demo login and signs out', async () => {
    const api = fakeApi({ signedIn: false });
    render(<App />);
    await screen.findByRole('button', { name: 'Local Demo Login' });
    expect(screen.queryByRole('navigation')).not.toBeInTheDocument();
    click('Local Demo Login');
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    expect(screen.getByText('Demo User')).toBeInTheDocument();
    click('Sign out');
    await screen.findByRole('button', { name: 'Local Demo Login' });
    expect(api.request('/auth/logout', 'POST')).toBeDefined();
  });

  it.each([
    [401, 'Google sign-in failed.'],
    [401, 'Sign-in settings changed. Reload and try again.'],
    [403, 'This Google account is not allowed to sign in.'],
  ])('passes Google credentials to the API and reports HTTP %s: %s', async (status, detail) => {
    let credential = (_response: { credential: string }) => {};
    window.google = { accounts: { id: {
      initialize({ client_id, callback }) { expect(client_id).toBe('example-client'); credential = callback; },
      renderButton(element) {
        const button = document.createElement('button');
        button.textContent = 'Sign in with Google';
        button.onclick = () => credential({ credential: 'test-google-token' });
        element.append(button);
      },
    } } };
    const api = fakeApi({ signedIn: false, routes: {
      'GET /config': success({ ...runtimeConfig, google_client_id: 'example-client', dev_auth_enabled: false }),
      'POST /auth/google': () => [status, { detail }],
    } });
    render(<App />);
    await screen.findByRole('button', { name: 'Sign in with Google' });
    expect(api.request('/config', 'GET')).toBeDefined();
    click('Sign in with Google');
    expect(await screen.findByRole('alert')).toHaveTextContent(detail);
    expect(api.request('/auth/google', 'POST')?.body).toEqual({ credential: 'test-google-token' });
    expect(screen.queryByRole('button', { name: 'Local Demo Login' })).not.toBeInTheDocument();
  });

  it('shows the Google Sign-In setup walkthrough when both sign-in methods are disabled', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    fakeApi({ signedIn: false, routes: { 'GET /config': success({ ...bootstrapConfig, bootstrap_available: false }) } });
    render(<App />);
    const guide = within(await screen.findByRole('region', { name: 'Set up Google Sign-In' }));
    expect(guide.getByText(window.location.origin, { selector: '.setup-origin code' })).toBeInTheDocument();
    const credentials = guide.getByRole('link', { name: /Google Cloud Console Credentials/ });
    expect(credentials).toHaveAttribute('href', 'https://console.cloud.google.com/apis/credentials');
    expect(credentials).toHaveAttribute('target', '_blank');
    expect(credentials).toHaveAttribute('rel', 'noopener noreferrer');
    expect(guide.getByText('Testing')).toBeInTheDocument();
    expect(guide.getByText(/add your Google account/)).toBeInTheDocument();
    expect(guide.getByText('Test users')).toBeInTheDocument();
    expect(guide.getByText('./setup.sh')).toBeInTheDocument();
    expect(guide.getAllByText('GOOGLE_CLIENT_ID')).toHaveLength(2);
    expect(guide.getByText('/opt/pantrydb/.env')).toBeInTheDocument();
    const wizard = guide.getByText('./setup.sh').closest('li')!;
    expect(wizard).toHaveTextContent(/not http:\/\/127\.0\.0\.1:3000.*Open PantryDB at http:\/\/localhost:3000.*authorize that origin in Google.*CORS_ORIGINS/);
    const manual = guide.getByText('/opt/pantrydb/.env').closest('li')!;
    expect(within(manual).getByText('CORS_ORIGINS')).toBeInTheDocument();
    expect(within(manual).getByText('0600')).toBeInTheDocument();
    expect(within(manual).getByText('./deploy/deploy.sh')).toBeInTheDocument();
    expect(within(manual).getByText('./deploy/rollout.sh --force')).toBeInTheDocument();
    expect(guide.getByText('SECURE_COOKIES=true')).toBeInTheDocument();
    expect(guide.getByText('docker compose up -d')).toBeInTheDocument();
    expect(guide.queryByLabelText('Google OAuth client ID')).not.toBeInTheDocument();
    fireEvent.click(guide.getByRole('button', { name: 'Copy origin' }));
    expect(await guide.findByText('Origin copied.')).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith(window.location.origin);
  });

  it('validates the first-run client ID and switches straight to Google Sign-In after saving', async () => {
    expectTypeOf<BootstrapResponse['bootstrap_available']>().toEqualTypeOf<true>();
    const initialize = vi.fn();
    window.google = { accounts: { id: {
      initialize,
      renderButton(element) {
        const button = document.createElement('button');
        button.textContent = 'Sign in with Google';
        element.append(button);
      },
    } } };
    const getConfig = vi.fn(success(bootstrapConfig));
    const api = fakeApi({ signedIn: false, routes: {
      'GET /config': getConfig,
      'POST /setup/bootstrap': success(bootstrapResponse),
    } });
    render(<App />);
    const guide = within(await screen.findByRole('region', { name: 'Set up Google Sign-In' }));
    expect(guide.getByRole('heading', { name: 'First-Run Google Sign-In' })).toBeInTheDocument();
    expect(guide.queryByText('./setup.sh')).not.toBeInTheDocument();
    field('Google OAuth client ID', 'invalid.apps.googleusercontent.com.example', guide);
    click('Save and enable Google Sign-In');
    expect(await screen.findByRole('alert')).toHaveTextContent('ending in .apps.googleusercontent.com');
    expect(api.request('/setup/bootstrap', 'POST')).toBeUndefined();

    field('Google OAuth client ID', ' ' + googleClientId + ' ', guide);
    field('Allowed emails (optional)', ' user@example.com, family@example.com ', guide);
    click('Save and enable Google Sign-In');
    expect(await screen.findByRole('button', { name: 'Sign in with Google' })).toBeInTheDocument();
    expect(api.request('/setup/bootstrap', 'POST')?.body).toEqual({
      google_client_id: googleClientId, allowed_emails: 'user@example.com, family@example.com',
    });
    expect(initialize).toHaveBeenCalledWith(expect.objectContaining({ client_id: googleClientId }));
    expect(getConfig).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('region', { name: 'Set up Google Sign-In' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Edit Google Sign-In setup' })).toBeInTheDocument();
  });

  it('offers a config recheck if first-run setup was completed elsewhere', async () => {
    const getConfig = vi.fn<Handler>().mockReturnValueOnce([200, bootstrapConfig])
      .mockReturnValue([200, { ...runtimeConfig, bootstrap_available: false }]);
    const api = fakeApi({ signedIn: false, routes: {
      'GET /config': getConfig,
      'POST /setup/bootstrap': () => [409, { detail: 'Initial setup has already been completed.' }],
    } });
    render(<App />);
    await screen.findByLabelText('Google OAuth client ID');
    field('Google OAuth client ID', googleClientId);
    click('Save and enable Google Sign-In');
    expect(await screen.findByRole('alert')).toHaveTextContent('Initial setup has already been completed.');
    expect(api.request('/setup/bootstrap', 'POST')?.body).toEqual({ google_client_id: googleClientId });
    expect(screen.queryByLabelText('Google OAuth client ID')).not.toBeInTheDocument();
    click('Recheck configuration');
    expect(await screen.findByRole('button', { name: 'Local Demo Login' })).toBeInTheDocument();
    expect(getConfig).toHaveBeenCalledTimes(2);
  });

  it.each([
    [422, 'backend diagnostic'],
    [503, 'Could not save sign-in settings.'],
  ])('keeps first-run values available to retry following HTTP %s', async (status, message) => {
    fakeApi({ signedIn: false, routes: {
      'GET /config': success(bootstrapConfig),
      'POST /setup/bootstrap': () => [status, { detail: 'backend diagnostic' }],
    } });
    render(<App />);
    await screen.findByLabelText('Google OAuth client ID');
    field('Google OAuth client ID', googleClientId);
    click('Save and enable Google Sign-In');
    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(screen.getByLabelText('Google OAuth client ID')).toHaveValue(googleClientId);
    expect(screen.getByRole('button', { name: 'Save and enable Google Sign-In' })).toBeEnabled();
  });

  it.each([true, false])('gates recovery on bootstrap availability (%s), even if the Google button fails', async (available) => {
    window.google = { accounts: { id: {
      initialize() { throw new Error('Google rejected the client ID.'); },
      renderButton: vi.fn(),
    } } };
    fakeApi({ signedIn: false, routes: { 'GET /config': success({ ...recoveryConfig, bootstrap_available: available }) } });
    render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Google rejected the client ID.');
    const edit = screen.queryByRole('button', { name: 'Edit Google Sign-In setup' });
    if (available) expect(edit).toBeInTheDocument();
    else expect(edit).not.toBeInTheDocument();
  });

  it.each([
    { action: 'keeps the list', entered: '', clear: false, sent: undefined },
    { action: 'replaces the list', entered: ' new@example.com, family@example.com ', clear: false, sent: 'new@example.com, family@example.com' },
    { action: 'clears the list', entered: 'discard@example.com', clear: true, sent: '' },
  ])('$action, applies the saved client ID, and returns to Google Sign-In', async ({ entered, clear, sent }) => {
    const initialize = vi.fn();
    window.google = { accounts: { id: {
      initialize,
      renderButton(element) {
        const button = document.createElement('button');
        button.textContent = 'Sign in with Google';
        element.append(button);
      },
    } } };
    const savedId = 'updated-client.apps.googleusercontent.com';
    const pending = deferredReply();
    const api = fakeApi({ signedIn: false, routes: {
      'GET /config': success(recoveryConfig),
      'POST /setup/bootstrap': pending.handler,
    } });
    render(<App />);
    await screen.findByRole('button', { name: 'Sign in with Google' });
    click('Edit Google Sign-In setup');
    expect(screen.getByLabelText('Google OAuth client ID')).toHaveValue(googleClientId);
    expect(screen.getByLabelText('Google OAuth client ID')).toHaveFocus();
    expect(screen.getByLabelText('New allowed emails (optional)')).toHaveValue('');
    field('Google OAuth client ID', savedId);
    field('New allowed emails (optional)', entered);
    if (clear) fireEvent.click(screen.getByRole('checkbox', { name: 'Clear saved allowed emails' }));
    const submit = screen.getByRole('button', { name: 'Save Google Sign-In changes' });
    submit.focus();
    fireEvent.click(submit);
    expect(submit).toHaveFocus();
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(submit);
    expect(pending.handler).toHaveBeenCalledTimes(1);
    expect(api.request('/setup/bootstrap', 'POST')?.body).toEqual({
      google_client_id: savedId, ...(sent === undefined ? {} : { allowed_emails: sent }),
    });
    pending.respond([200, { ...bootstrapResponse, google_client_id: savedId, allowed_emails_configured: !clear }]);
    expect(await screen.findByRole('status')).toHaveTextContent('Google Sign-In settings saved.');
    expect(await screen.findByRole('button', { name: 'Sign in with Google' })).toBeInTheDocument();
    expect(initialize).toHaveBeenLastCalledWith(expect.objectContaining({ client_id: savedId }));
    expect(screen.getByRole('button', { name: 'Edit Google Sign-In setup' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByLabelText('Google OAuth client ID')).not.toBeInTheDocument();
  });

  it('closes the recovery editor on 409, shows backend detail, and offers a recheck', async () => {
    window.google = { accounts: { id: { initialize: vi.fn(), renderButton: vi.fn() } } };
    const getConfig = vi.fn<Handler>().mockReturnValueOnce([200, recoveryConfig])
      .mockReturnValue([200, { ...recoveryConfig, bootstrap_available: false }]);
    const detail = 'Initial setup has already been completed.';
    fakeApi({ signedIn: false, routes: {
      'GET /config': getConfig,
      'POST /setup/bootstrap': () => [409, { detail }],
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Google Sign-In setup' }));
    click('Save Google Sign-In changes');
    expect(await screen.findByRole('alert')).toHaveTextContent(detail);
    expect(screen.queryByLabelText('Google OAuth client ID')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit Google Sign-In setup' })).not.toBeInTheDocument();
    click('Recheck configuration');
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Recheck configuration' })).not.toBeInTheDocument());
    expect(getConfig).toHaveBeenCalledTimes(2);
  });

  it('shows FastAPI validation detail and keeps recovery values available on 422', async () => {
    window.google = { accounts: { id: { initialize: vi.fn(), renderButton: vi.fn() } } };
    fakeApi({ signedIn: false, routes: {
      'GET /config': success(recoveryConfig),
      'POST /setup/bootstrap': () => [422, { detail: [{ loc: ['body', 'allowed_emails'], msg: 'Enter valid email addresses.' }] }],
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Edit Google Sign-In setup' }));
    field('New allowed emails (optional)', 'not-an-email');
    click('Save Google Sign-In changes');
    expect(await screen.findByRole('alert')).toHaveTextContent('allowed_emails: Enter valid email addresses.');
    expect(screen.getByLabelText('New allowed emails (optional)')).toHaveValue('not-an-email');
    expect(screen.getByRole('button', { name: 'Save Google Sign-In changes' })).toHaveAttribute('aria-disabled', 'false');
  });

  it('keeps the detected origin available if copying fails', async () => {
    vi.stubGlobal('navigator', { clipboard: { writeText: vi.fn().mockRejectedValue(new Error()) } });
    fakeApi({ signedIn: false, routes: { 'GET /config': success({ ...runtimeConfig, dev_auth_enabled: false }) } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Copy origin' }));
    expect(await screen.findByText(/Select and copy the origin/)).toBeInTheDocument();
    expect(screen.getByText(window.location.origin, { selector: '.setup-origin code' })).toBeInTheDocument();
  });

  it.each([
    { config: runtimeConfig, button: 'Local Demo Login' },
    { config: { ...runtimeConfig, google_client_id: 'example-client', dev_auth_enabled: false }, button: 'Sign in with Google' },
  ])('re-fetches configuration and shows $button when enabled', async ({ config, button }) => {
    window.google = { accounts: { id: {
      initialize: vi.fn(),
      renderButton(element) {
        const signIn = document.createElement('button');
        signIn.textContent = 'Sign in with Google';
        element.append(signIn);
      },
    } } };
    const getConfig = vi.fn<Handler>()
      .mockReturnValueOnce([200, { ...runtimeConfig, dev_auth_enabled: false }])
      .mockReturnValue([200, config]);
    fakeApi({ signedIn: false, routes: { 'GET /config': getConfig } });
    render(<App />);
    const recheck = await screen.findByRole('button', { name: 'Recheck configuration' });
    recheck.focus();
    fireEvent.click(recheck);
    expect(await screen.findByRole('button', { name: button })).toBeInTheDocument();
    expect(screen.getByRole('heading', { level: 1 })).toHaveFocus();
    expect(getConfig).toHaveBeenCalledTimes(2);
    expect(screen.queryByRole('region', { name: 'Set up Google Sign-In' })).not.toBeInTheDocument();
  });

  it('keeps the walkthrough available if rechecking fails or sign-in is still not configured', async () => {
    const disabled = { ...runtimeConfig, dev_auth_enabled: false };
    const getConfig = vi.fn<Handler>()
      .mockReturnValueOnce([200, disabled])
      .mockImplementationOnce(unavailable)
      .mockReturnValue([200, disabled]);
    fakeApi({ signedIn: false, routes: { 'GET /config': getConfig } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recheck configuration' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not load sign-in settings.');
    expect(screen.getByRole('region', { name: 'Set up Google Sign-In' })).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Recheck configuration' }));
    expect(await screen.findByText('Google Sign-In is still not configured.')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it.each([false, true])('does not steal or lose keyboard focus during a recheck (focus moved: %s)', async (moveFocus) => {
    const disabled = { ...runtimeConfig, dev_auth_enabled: false };
    const rechecking = deferredReply();
    const getConfig = vi.fn<Handler>()
      .mockReturnValueOnce([200, disabled])
      .mockImplementation(rechecking.handler);
    fakeApi({ signedIn: false, routes: { 'GET /config': getConfig } });
    render(<App />);
    const recheck = await screen.findByRole('button', { name: 'Recheck configuration' });
    recheck.focus();
    fireEvent.click(recheck);
    expect(recheck).toHaveFocus();
    expect(recheck).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(recheck);
    expect(getConfig).toHaveBeenCalledTimes(2);
    const copy = screen.getByRole('button', { name: 'Copy origin' });
    if (moveFocus) copy.focus();
    rechecking.respond([200, disabled]);
    expect(await screen.findByText('Google Sign-In is still not configured.')).toBeInTheDocument();
    expect(recheck).toHaveAttribute('aria-disabled', 'false');
    expect(moveFocus ? copy : recheck).toHaveFocus();
  });

  it('explains when runtime sign-in settings cannot be loaded', async () => {
    fakeApi({ signedIn: false, routes: { 'GET /config': unavailable } });
    render(<App />);
    expect(await screen.findByRole('alert')).toHaveTextContent('Check that the PantryDB server is running');
    expect(screen.queryByText('Not configured')).not.toBeInTheDocument();
  });
});

describe('kitchen navigation', () => {
  it('exposes all destinations, shows the pending count, and moves focus to the selected page', async () => {
    fakeApi({ grocery: [item(1, 'Carrots')] });
    render(<App />);
    const nav = within(await screen.findByRole('navigation', { name: 'Kitchen' }));
    expect(nav.getAllByRole('button')).toHaveLength(6);
    for (const name of ['Grocery', 'Pantry', 'Recipes', 'Shopping', 'Settings']) {
      expect(nav.getByRole('button', { name })).toBeInTheDocument();
    }
    expect(await nav.findByRole('button', { name: 'Decisions 1', current: 'page' })).toBeInTheDocument();
    selectPage('Grocery');
    expect(nav.getByRole('button', { name: 'Grocery', current: 'page' })).toBeInTheDocument();
    expect(nav.getAllByRole('button', { current: 'page' })).toHaveLength(1);
    expect(screen.getByRole('main')).toHaveFocus();
  });

  it('opens Settings when Google Tasks authorization redirects back', async () => {
    window.history.replaceState(null, '', '/?tasks=connected');
    try {
      fakeApi({ routes: { 'GET /sync/keep/config': success(keepConfig), 'GET /setup/status': success(setupStatus) } });
      render(<App />);
      expect(await screen.findByRole('button', { name: 'Settings', current: 'page' })).toBeInTheDocument();
    } finally {
      window.history.replaceState(null, '', '/');
    }
  });

  it('shows zero pending decisions for an empty grocery list', async () => {
    fakeApi();
    render(<App />);
    expect(await screen.findByRole('button', { name: 'Decisions 0', current: 'page' })).toBeInTheDocument();
  });

  it('focuses the workspace after the new page is visible, without stealing focus on initial load', async () => {
    fakeApi();
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    const workspace = screen.getByRole('main');
    expect(workspace).not.toHaveFocus();
    const headingOnFocus = vi.fn(() => within(workspace).getByRole('heading', { level: 1 }).textContent);
    workspace.addEventListener('focus', headingOnFocus);
    selectPage('Grocery');
    expect(headingOnFocus).toHaveReturnedWith('Grocery List');
    expect(headingOnFocus).toHaveBeenCalledTimes(1);
  });

  it('keeps navigation available when the list count cannot load', async () => {
    fakeApi({ routes: { 'GET /grocery': unavailable } });
    render(<App />);
    expect(await screen.findByRole('button', { name: 'Retry lists' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Decisions', current: 'page' })).toBeInTheDocument();
    selectPage('Grocery');
    expect(screen.getByRole('button', { name: 'Grocery', current: 'page' })).toBeInTheDocument();
  });

  it('keeps the full count accessible when the badge reaches three digits', async () => {
    fakeApi({ grocery: Array.from({ length: 100 }, (_, index) => item(index + 1, 'Carrots')) });
    render(<App />);
    const nav = within(await screen.findByRole('navigation', { name: 'Kitchen' }));
    const decisions = await nav.findByRole('button', { name: 'Decisions 100', current: 'page' });
    expect(within(decisions).getByText('99+')).toBeVisible();
  });
});

describe('lists', () => {
  it.each([
    ['Grocery', 'Grocery List', 'grocery'],
    ['Pantry', 'Pantry Inventory', 'pantry'],
  ] as const)('shows the Amazon Whole Foods link only for linked items in %s', async (page, heading, list) => {
    fakeApi({ [list]: [
      item(1, 'Oranges', { product_url: wholeFoodsUrl }),
      item(2, 'Apples', { product_url: null }),
    ] });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage(page);
    await screen.findByRole('heading', { name: heading });
    const link = row('Oranges').getByRole('link', { name: 'Open Oranges at Amazon Whole Foods' });
    expect(link).toHaveAttribute('href', wholeFoodsUrl);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(row('Apples').queryByRole('link')).not.toBeInTheDocument();
  });

  it.each([
    ['Grocery', 'Grocery List', 'grocery'],
    ['Pantry', 'Pantry Inventory', 'pantry'],
  ] as const)('labels each product link by its store hostname in %s', async (page, heading, list) => {
    const azureUrl = 'https://www.azurestandard.com/shop/product/oats-rolled-gf/17810?package=CE655';
    fakeApi({ [list]: [
      item(1, 'Oats', { product_url: azureUrl }),
      item(2, 'Oranges', { product_url: wholeFoodsUrl }),
      item(3, 'Tea', { product_url: 'https://www.azurestandard.com.example.org/tea' }),
    ] });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage(page);
    await screen.findByRole('heading', { name: heading });
    const link = row('Oats').getByRole('link', { name: 'Open Oats at Azure Standard' });
    expect(link).toHaveTextContent('Azure Standard');
    expect(link).toHaveAttribute('href', azureUrl);
    expect(row('Oats').queryByText(/Whole Foods/)).not.toBeInTheDocument();
    expect(row('Oranges').getByRole('link', { name: 'Open Oranges at Amazon Whole Foods' })).toHaveAttribute('href', wholeFoodsUrl);
    expect(row('Tea').queryByRole('link')).not.toBeInTheDocument();
  });

  describe.each(['grocery', 'pantry'] as const)('%s add form', (list) => {
    it.each(['edited', 'unchanged', 'failed', 'partial decimal'] as const)('handles a save with a %s draft', async (scenario) => {
      const pending = deferredReply();
      fakeApi({ routes: { [`POST /${list}`]: pending.handler } });
      render(<App />);
      await screen.findByRole('heading', { name: 'Cart Decisions' });
      selectPage(new RegExp(`^${list}$`, 'i'));

      const draft = {
        'Item name': 'Leeks', Category: 'Produce', Quantity: '2', Price: '1.5', 'Package size': '12 oz', 'Unit price': '0.125',
      };
      const defaults = {
        'Item name': '', Category: '', Quantity: '1', Price: '', 'Package size': '', 'Unit price': '',
      };
      for (const [label, value] of Object.entries(draft)) field(label, value);
      const add = screen.getByRole('button', { name: 'Add item' });
      add.focus();
      fireEvent.click(add);
      expect(pending.handler).toHaveBeenCalledWith({
        name: 'Leeks', category: 'Produce', quantity: '2', price: '1.5', size: '12 oz', unit_price: '0.125',
      });
      expect(add).toHaveAttribute('aria-disabled', 'true');
      expect(add).not.toBeDisabled();
      expect(add).toHaveFocus();

      if (scenario === 'edited') {
        fireEvent.input(screen.getByLabelText('Item name'), { target: { value: 'Carrots' } });
        fireEvent.input(screen.getByLabelText('Package size'), { target: { value: '16 oz' } });
        fireEvent.click(add);
        expect(pending.handler).toHaveBeenCalledTimes(1);
      }
      if (scenario === 'partial decimal') {
        const quantity = screen.getByLabelText('Quantity') as HTMLInputElement;
        fireEvent.input(quantity, { data: '.', inputType: 'insertText' });
        expect(quantity).toBeValid();
        expect(quantity).toHaveValue(2);
      }
      await act(async () => pending.respond(scenario === 'failed' ? [503, { detail: 'Not configured' }] : [201, item(1, 'Leeks')]));
      expect(add).toHaveAttribute('aria-disabled', 'false');
      if (scenario === 'failed') expect(screen.getByRole('alert')).toHaveTextContent('Not configured');

      const expected = scenario === 'unchanged' ? defaults : scenario === 'edited' ? {
        ...draft, 'Item name': 'Carrots', 'Package size': '16 oz',
      } : draft;
      for (const [label, value] of Object.entries(expected)) {
        expect((screen.getByLabelText(label) as HTMLInputElement).value).toBe(value);
      }
    });
  });

  it('creates, edits, enriches, transfers, filters, and deletes grocery and pantry items', async () => {
    fakeApi();
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Grocery');
    expect(screen.getByText('This list is empty.')).toBeInTheDocument();
    field('Item name', 'Leeks');
    field('Category', 'Produce');
    click('Add item');
    await screen.findByRole('article', { name: 'Leeks' });
    fireEvent.click(row('Leeks').getByRole('button', { name: 'Edit' }));
    field('Quantity', '2', row('Leeks'));
    click('Save changes');
    await waitFor(() => expect(row('Leeks').getByText(/Qty 2/)).toBeInTheDocument());
    fireEvent.click(row('Leeks').getByRole('button', { name: 'Enrich' }));
    expect(await screen.findByText('$2.50')).toBeInTheDocument();
    click('Check off → Pantry');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Leeks' })).not.toBeInTheDocument());
    selectPage('Pantry');
    expect(row('Leeks').getByText(/\$1.25 each/)).toBeInTheDocument();
    field('Search pantry', 'unknown');
    expect(screen.getByText('No items match your search.')).toBeInTheDocument();
    field('Search pantry', '');
    click('Running Low → Grocery');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Leeks' })).not.toBeInTheDocument());
    field('Item name', 'Salt');
    click('Add item');
    await screen.findByRole('article', { name: 'Salt' });
    click('Edit');
    field('Item name', 'Sea salt', row('Salt'));
    click('Save changes');
    await screen.findByRole('article', { name: 'Sea salt' });
    click('Delete');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Sea salt' })).not.toBeInTheDocument());
    selectPage('Grocery');
    click('Delete');
    await waitFor(() => expect(screen.getByText('This list is empty.')).toBeInTheDocument());
  });

  it('shows mutation errors without discarding the item', async () => {
    fakeApi({ pantry: [item(1, 'Rice')], routes: { 'DELETE /pantry/1': unavailable } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Pantry');
    click('Delete');
    expect(await screen.findByRole('alert')).toHaveTextContent('Not configured');
    expect(screen.getByRole('article', { name: 'Rice' })).toBeInTheDocument();
  });
});

describe('cart decisions', () => {
  it('explains slow rankings and blocks repeat lookups from either cart button', async () => {
    const ranking = deferredReply();
    const catalog = vi.fn(success([product('short', 'Short Grain Rice', '2.00')]));
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': catalog,
      'POST /suggestions/items': ranking.handler,
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Review All');
    const progress = await screen.findByText(/Ranking store matches.*local model can take a minute or two/);
    expect(progress).toHaveAttribute('role', 'status');
    const find = screen.getByRole('button', { name: 'Find Store Matches for Rice' });
    const reviewAll = screen.getByRole('button', { name: 'Review All' });
    expect(find).toBeEnabled();
    expect(find).toHaveAttribute('aria-disabled', 'true');
    expect(reviewAll).toBeEnabled();
    expect(reviewAll).toHaveAttribute('aria-disabled', 'true');
    click('Find Store Matches for Rice');
    click('Review All');
    expect(catalog).toHaveBeenCalledTimes(1);
    expect(ranking.handler).toHaveBeenCalledTimes(1);
    ranking.respond([200, [{ item: 'Short Grain Rice', source: 'azure_standard', reason: 'Lower price' }]]);
    expect(await screen.findByText('AI Recommended')).toBeInTheDocument();
    expect(progress).not.toBeInTheDocument();
    expect(find).toHaveAttribute('aria-disabled', 'false');
    expect(reviewAll).toHaveAttribute('aria-disabled', 'false');
  });

  it('links to safe Azure Standard product matches only', async () => {
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([
        { ...product('short', 'Short Grain Rice', '4.99'), product_url: azureProductUrl },
        { ...product('long', 'Long Grain Rice', '5.25'), product_url: 'http://example.org/unsafe' },
        { ...product('spoof', 'Spoofed Rice', '4.00'), product_url: azureSpoofedProductUrl },
        { ...product('userinfo', 'Spoofed Bulk Rice', '4.50'), product_url: azureSpoofedCartUrl },
      ]),
      'POST /suggestions/items': success([]),
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    const choices = within(await screen.findByRole('group', { name: 'Choose a store product' }));
    const link = choices.getByRole('link', { name: 'Open at Azure Standard: Short Grain Rice (match for Rice)' });
    expect(link).toHaveAttribute('href', azureProductUrl);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(choices.getAllByRole('link')).toHaveLength(1);
  });

  it('shows Whole Foods brand, price tiers and safe links without selecting the product', async () => {
    const rice = { ...product('short', 'Organic Jasmine Rice', '4.99'), provider: 'whole_foods', brand: '365 by Whole Foods Market',
      regular_price: '4.99', sale_price: '7.00', sale_quantity: 2, prime_price: '3.25', prime_quantity: 1,
      product_url: wholeFoodsUrl };
    const plain = { ...product('long', 'Plain Rice', '5.25'), provider: 'whole_foods', brand: null,
      regular_price: '5.25', sale_price: null, sale_quantity: null, prime_price: null, prime_quantity: null, product_url: null };
    const api = fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([rice, plain]),
      'POST /suggestions/items': success([]),
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    const choices = within(await screen.findByRole('group', { name: 'Choose a store product' }));
    expect(choices.getAllByText('Whole Foods', { exact: true })).toHaveLength(2);
    expect(choices.getByText('365 by Whole Foods Market')).toBeInTheDocument();
    expect(choices.getByText('Regular: $4.99')).toBeInTheDocument();
    expect(choices.getByText('Sale: 2 for $7.00')).toBeInTheDocument();
    expect(choices.getByText('Prime: $3.25')).toBeInTheDocument();
    expect(choices.getByText('Regular: $5.25')).toBeInTheDocument();
    const link = choices.getByRole('link', { name: 'Open at Whole Foods: Organic Jasmine Rice (match for Rice)' });
    expect(choices.getAllByRole('link')).toHaveLength(1);
    expect(link).toHaveAttribute('href', wholeFoodsUrl);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    link.addEventListener('click', (event) => event.preventDefault(), { once: true });
    fireEvent.click(link);
    expect(choices.getByRole('radio', { name: /Organic Jasmine Rice/ })).not.toBeChecked();
    expect(api.request('/products/search', 'POST')?.body).toEqual({ term: 'Rice' });
    fireEvent.click(choices.getByRole('radio', { name: /Organic Jasmine Rice/ }));
    click('Approve for Cart');
    const approved = within(screen.getByRole('region', { name: 'Approved Cart' }));
    expect(await approved.findByText('Organic Jasmine Rice · Whole Foods', { exact: true })).toBeVisible();
  });

  it('surfaces a catalog 503 detail and leaves manual entry available', async () => {
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': () => [503, { detail: 'Whole Foods catalog lookup is temporarily unavailable.' }],
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    expect(await screen.findByText(/Whole Foods catalog lookup is temporarily unavailable/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Enter price / size manually' })).toBeEnabled();
  });

  it.each(['javascript:alert(1)', 'http://www.amazon.com/gp/product/B012345678', 'https://[invalid]'])(
    'does not render a product link for %s in Cart Decisions, Grocery or Pantry', async (product_url) => {
      fakeApi({
        grocery: [item(1, 'Rice', { product_url })],
        pantry: [item(2, 'Pasta', { product_url })],
        routes: {
          'POST /products/search': success([{ ...product('short', 'Organic Rice', '4.99'), provider: 'whole_foods', product_url }]),
          'POST /suggestions/items': success([]),
        },
      });
      render(<App />);
      await screen.findByRole('article', { name: 'Rice' });
      click('Find Store Matches for Rice');
      const choices = within(await screen.findByRole('group', { name: 'Choose a store product' }));
      expect(choices.getByRole('radio', { name: /Organic Rice/ })).toBeVisible();
      expect(choices.queryByRole('link')).not.toBeInTheDocument();
      selectPage('Grocery');
      expect(within(await screen.findByRole('article', { name: 'Rice' })).queryByRole('link')).not.toBeInTheDocument();
      selectPage('Pantry');
      expect(within(await screen.findByRole('article', { name: 'Pasta' })).queryByRole('link')).not.toBeInTheDocument();
    },
  );

  it('uses ranked matches, patches the chosen product and moves a purchase to the pantry', async () => {
    const api = fakeApi({ grocery: [item(1, 'Rice', { product_id: 42, price: '3.00' })], routes: {
      'POST /products/search': success([product('long', 'Long Grain Rice', '3.00'), product('short', 'Short Grain Rice', '2.00')]),
      'POST /suggestions/items': success([{ item: 'Short Grain Rice', source: 'azure_standard', reason: 'Lower package price' }]),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Grocery');
    await screen.findByRole('article', { name: 'Rice' });
    click('Review for Cart');
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    click('Review All');
    expect(await screen.findByText('AI Recommended')).toBeInTheDocument();
    const candidates = screen.getAllByRole('radio');
    expect(candidates[0]).toHaveAccessibleName(/Short Grain Rice.*Lower package price/);
    expect(candidates[0]).not.toBeChecked();
    expect(api.request('/products/search', 'POST')?.body).toEqual({ term: 'Rice' });
    expect(api.request('/suggestions/items', 'POST')?.body).toEqual({
      candidates: ['Long Grain Rice', 'Short Grain Rice'], source: 'azure_standard',
    });
    fireEvent.click(candidates[0]);
    click('Approve for Cart');
    const cart = within(screen.getByRole('region', { name: 'Approved Cart' }));
    await waitFor(() => expect(cart.getAllByText('$4.00').length).toBeGreaterThan(0));
    expect(api.request('/grocery/1', 'PATCH')?.body).toEqual({
      price: '2.00', size: '16 oz', unit_price: '0.125', category: 'Grains', product_id: 29,
    });
    expect(screen.getByRole('button', { name: 'Decisions 0' })).toBeInTheDocument();
    fireEvent.click(cart.getByRole('button', { name: 'Mark Purchased → Move to Pantry' }));
    await cart.findByText('No approved items yet.');
    await waitFor(() => expect(cart.queryByRole('article', { name: 'Rice' })).not.toBeInTheDocument());
    selectPage('Pantry');
    expect(await screen.findByRole('article', { name: 'Rice' })).toBeInTheDocument();
  });

  it('lets the shopper approve a store match before AI ranking finishes', async () => {
    const ranking = deferredReply();
    const api = fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([product('short', 'Short Grain Rice', '2.00')]),
      'POST /suggestions/items': ranking.handler,
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    const match = await screen.findByRole('radio', { name: /Short Grain Rice/ });
    expect(ranking.handler).toHaveBeenCalledTimes(1);
    for (const name of ['Enter price / size manually', 'Skip / Keep Manual', 'Remove']) {
      expect(screen.getByRole('button', { name })).toBeEnabled();
    }
    click('Enter price / size manually');
    expect(screen.getByRole('button', { name: 'Approve for Cart' })).toBeEnabled();
    fireEvent.click(match);
    expect(match).toBeChecked();
    click('Approve for Cart');
    expect(await screen.findByRole('button', { name: 'Mark Purchased → Move to Pantry' })).toBeVisible();
    expect(api.request('/grocery/1', 'PATCH')?.body).toMatchObject({ price: '2.00' });
    await act(async () => ranking.respond([200, []]));
    expect(screen.queryByText(/No AI recommendations/)).not.toBeInTheDocument();
  });

  it('highlights the AI recommendation without overriding a shopper’s selection', async () => {
    const ranking = deferredReply();
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([product('long', 'Long Grain Rice', '3.00'), product('short', 'Short Grain Rice', '2.00')]),
      'POST /suggestions/items': ranking.handler,
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    fireEvent.click(await screen.findByRole('radio', { name: /Long Grain Rice/ }));
    ranking.respond([200, [{ item: 'Short Grain Rice', source: 'azure_standard', reason: 'Lower price' }]]);
    expect(await screen.findByRole('radio', { name: /Short Grain Rice.*AI Recommended/ })).not.toBeChecked();
    expect(screen.getByRole('radio', { name: /Long Grain Rice/ })).toBeChecked();
  });

  it.each([['503', unavailable, /store catalog is unavailable/], ['empty', success([]), /No store matches found/]] as const)(
    'allows manual approval when catalog search is %s', async (_kind, handler, message) => {
      const api = fakeApi({ grocery: [item(1, 'Rice', { product_id: 42, price: '3.00' })], routes: { 'POST /products/search': handler } });
      render(<App />);
      await screen.findByRole('heading', { name: 'Cart Decisions' });
      selectPage('Grocery');
      await screen.findByRole('article', { name: 'Rice' });
      click('Review for Cart');
      click('Find Store Matches for Rice');
      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(api.request('/suggestions/items', 'POST')).toBeUndefined();
      click('Enter price / size manually');
      field('Manual price', '4.25');
      field('Package size', '1 lb');
      click('Approve for Cart');
      await waitFor(() => expect(api.request('/grocery/1', 'PATCH')?.body).toEqual({ price: '4.25', size: '1 lb', unit_price: null, product_id: null }));
      expect(await screen.findByRole('button', { name: 'Mark Purchased → Move to Pantry' })).toBeInTheDocument();
    },
  );

  it.each([
    ['unavailable', aiNotConfigured, `${aiSetupHint} You can still select a store match.`],
    ['unavailable without detail', () => [503, {}], 'AI suggestions are unavailable. Configure a provider in Settings → AI / Vision Provider. You can still select a store match.'],
    ['empty', success([]), /No AI recommendations/],
  ] satisfies [string, Handler, string | RegExp][])(
    'allows choosing a store match when recommendations are %s', async (_kind, handler, message) => {
      fakeApi({ grocery: [item(1, 'Rice')], routes: {
        'POST /products/search': success([product('short', 'Short Grain Rice', '2.00')]),
        'POST /suggestions/items': handler,
      } });
      render(<App />);
      await screen.findByRole('article', { name: 'Rice' });
      click('Find Store Matches for Rice');
      expect(await screen.findByText(message)).toBeInTheDocument();
      fireEvent.click(screen.getByRole('radio', { name: /Short Grain Rice/ }));
      expect(screen.getByRole('button', { name: 'Approve for Cart' })).toBeEnabled();
    },
  );

  it('can skip a decision, reopen it from grocery, and remove it', async () => {
    fakeApi({ grocery: [item(1, 'Rice')] });
    const app = render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Skip / Keep Manual');
    expect(screen.getByRole('button', { name: 'Decisions 0' })).toBeInTheDocument();
    app.unmount();
    render(<App />);
    await screen.findByRole('button', { name: 'Decisions 0' });
    selectPage('Grocery');
    click('Review for Cart');
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    expect(screen.getByRole('article', { name: 'Rice' })).toHaveFocus();
    click('Remove');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Rice' })).not.toBeInTheDocument());
    selectPage('Grocery');
    expect(await screen.findByText('This list is empty.')).toBeInTheDocument();
  });

  it('invalidates an approved store pack when a grocery package-size edit unlinks it', async () => {
    const match = product('short', 'Short Grain Rice', '2.00');
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([match]),
      'POST /suggestions/items': success([]),
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    fireEvent.click(await screen.findByRole('radio', { name: /Short Grain Rice/ }));
    click('Approve for Cart');
    const cart = within(screen.getByRole('region', { name: 'Approved Cart' }));
    expect(await cart.findByText(/Short Grain Rice/)).toBeInTheDocument();
    expect(JSON.parse(localStorage.getItem('pantrydb.cart-decisions.9') ?? '{}')[1]).toMatchObject({
      status: 'approved', productId: match.product_id,
    });

    selectPage('Grocery');
    click('Edit');
    field('Package size', '8 oz', row('Rice'));
    click('Save changes');
    await screen.findByRole('button', { name: 'Edit' });
    expect(row('Rice').getByText(/8 oz/)).toBeInTheDocument();
    selectPage(/^Decisions/);
    expect(cart.getByText('No approved items yet.')).toBeInTheDocument();
    expect(within(screen.getByRole('region', { name: 'Needs review' })).getByRole('article', { name: 'Rice' })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    await waitFor(() => expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{}'));
  });

  it('clears approved and skipped decisions when the grocery item is renamed', async () => {
    fakeApi({ grocery: [item(1, 'Rice')] });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Enter price / size manually');
    field('Manual price', '3.00');
    click('Approve for Cart');
    await screen.findByRole('button', { name: 'Mark Purchased → Move to Pantry' });
    expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{"1":{"status":"approved","productId":null,"simpleId":"rice"}}');
    await renameGroceryItem('Rice', 'Beans');
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Mark Purchased → Move to Pantry' })).not.toBeInTheDocument();
    click('Skip / Keep Manual');
    expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{"1":{"status":"skipped","simpleId":"beans"}}');
    await renameGroceryItem('Beans', 'Lentils');
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    expect(screen.getByRole('article', { name: 'Lentils' })).toBeInTheDocument();
    expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{}');
  });

  it('ignores legacy stored decisions that lack a simpleId', async () => {
    localStorage.setItem('pantrydb.cart-decisions.9', '{"1":{"status":"skipped"}}');
    fakeApi({ grocery: [item(1, 'Rice')] });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    expect(screen.getByRole('button', { name: 'Decisions 1' })).toBeInTheDocument();
    await waitFor(() => expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{}'));
  });

  it.each([null, 42])('rejects a legacy store approval without productId when the item product link is %s', async (product_id) => {
    localStorage.setItem('pantrydb.cart-decisions.9', JSON.stringify({
      1: { status: 'approved', simpleId: 'rice', match: { description: 'Short Grain Rice', provider: 'azure_standard' } },
    }));
    fakeApi({ grocery: [item(1, 'Rice', { product_id, price: '2.00' })] });
    render(<App />);
    const cart = within(await screen.findByRole('region', { name: 'Approved Cart' }));
    expect(cart.getByText('No approved items yet.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: product_id === null ? 'Decisions 1' : 'Decisions 0' })).toBeInTheDocument();
    if (product_id === null) {
      expect(within(screen.getByRole('region', { name: 'Needs review' })).getByRole('article', { name: 'Rice' })).toBeInTheDocument();
    }
    await waitFor(() => expect(localStorage.getItem('pantrydb.cart-decisions.9')).toBe('{}'));
  });

  it.each([
    { name: 'Beans', edits: {}, expected: { price: null, size: null, unit_price: null } },
    { name: 'Beans', edits: { Price: '4.50' }, expected: { price: '4.50', size: null, unit_price: null } },
    { name: 'Beans', edits: { 'Package size': '8 oz' }, expected: { price: null, size: '8 oz', unit_price: null } },
    { name: ' RICE ', edits: {}, expected: { price: '3.00', size: '16 oz', unit_price: '0.1875' } },
  ])('saves the right quote when editing the name to "$name" with edits $edits', async ({ name, edits, expected }) => {
    const api = fakeApi({ grocery: [item(1, 'Rice', {
      product_id: 7, price: '3.00', size: '16 oz', unit_price: '0.1875',
    })] });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Grocery');
    fireEvent.click(row('Rice').getByRole('button', { name: 'Edit' }));
    field('Item name', name, row('Rice'));
    for (const [label, value] of Object.entries(edits)) field(label, value, row('Rice'));
    click('Save changes');
    await screen.findByRole('article', { name: name.trim() });
    expect(api.request('/grocery/1', 'PATCH')?.body).toMatchObject(expected);
    if (name === 'Beans') expect(api.request('/grocery/1', 'PATCH')?.body).toHaveProperty('product_id', null);
    else expect(api.request('/grocery/1', 'PATCH')?.body).not.toHaveProperty('product_id');
    if (name === 'Beans' && !Object.keys(edits).length) {
      selectPage(/^Decisions/);
      click('Enter price / size manually');
      expect(screen.getByLabelText('Manual price')).toHaveValue(null);
      expect(screen.getByLabelText('Package size')).toHaveValue('');
      expect(screen.getByLabelText('Manual unit price')).toHaveValue(null);
    }
  });

  it.each([
    ['Price', '4.50'],
    ['Package size', '8 oz'],
    ['Unit price', ''],
  ])('unlinks an enriched item when its %s is edited without renaming it', async (label, value) => {
    const api = fakeApi({ pantry: [item(1, 'Rice', {
      product_id: 42, price: '3.00', size: '16 oz', unit_price: '0.1875',
    })] });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Pantry');
    click('Edit');
    field(label, value, row('Rice'));
    click('Save changes');
    await screen.findByRole('button', { name: 'Edit' });
    expect(api.request('/pantry/1', 'PATCH')?.body).toHaveProperty('product_id', null);
  });

  it('resets price and size drafts and the selected store match on rename', async () => {
    fakeApi({ grocery: [item(1, 'Rice')], routes: {
      'POST /products/search': success([product('short', 'Short Grain Rice', '2.00')]),
      'POST /suggestions/items': success([]),
    } });
    render(<App />);
    await screen.findByRole('article', { name: 'Rice' });
    click('Find Store Matches for Rice');
    await screen.findByText(/No AI recommendations/);
    fireEvent.click(screen.getByRole('radio', { name: /Short Grain Rice/ }));
    click('Enter price / size manually');
    field('Manual price', '5.25');
    field('Package size', '3 lb');
    await renameGroceryItem('Rice', 'Beans');
    expect(screen.queryByLabelText('Manual price')).not.toBeInTheDocument();
    expect(screen.queryByRole('radio')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Approve for Cart' })).toBeDisabled();
    click('Find Store Matches for Beans');
    await screen.findByText(/No AI recommendations/);
    expect(screen.getByRole('radio', { name: /Short Grain Rice/ })).not.toBeChecked();
    click('Enter price / size manually');
    expect(screen.getByLabelText('Manual price')).toHaveValue(null);
    expect(screen.getByLabelText('Package size')).toHaveValue('');
  });
});

const recipe: Recipe = {
  id: 17, name: 'Rice Bowl', source: 'Custom', url: null, score: 0.5,
  ingredients: ['rice', 'peas'], found_ingredients: ['rice'], missing_ingredients: ['peas'],
  servings: null, instructions: null,
};

describe('shopping for missing recipe ingredients', () => {
  const allStores = ['azure_standard', 'kroger', 'whole_foods', 'walmart'];
  const result: RecipeMissingToCartResult = {
    recipe_id: 17, recipe_name: recipe.name, found_ingredients: ['rice'],
    missing_ingredients: ['peas', 'carrots', 'onions'], selected_ingredients: ['peas', 'carrots'],
    added_to_grocery: ['peas'], already_in_grocery: ['carrots'],
    google_tasks_sync: { status: 'skipped', message: 'Sync was not requested.' },
    stores: [
      { store: 'azure_standard', display_name: 'Azure Standard', catalog_available: true,
        action_type: 'cart_deep_link', cart_url: 'https://www.azurestandard.com/cart', warning: null, items: [] },
      { store: 'kroger', display_name: 'Kroger', catalog_available: true, action_type: 'item_links',
        cart_url: 'https://www.kroger.com/cart', warning: 'Some items require a store search.', items: [
          { ingredient: 'peas', matched: true, product_id: 3, provider_product_id: '123',
            description: 'Frozen peas', price: '2.49', size: '16 oz', unit_price: null,
            stock_status: 'IN_STOCK', item_url: 'https://www.kroger.com/p/123' },
          { ingredient: 'carrots', matched: false, product_id: null, provider_product_id: null,
            description: null, price: null, size: null, unit_price: null, stock_status: null,
            item_url: 'https://www.kroger.com/search?query=carrots' },
        ] },
    ],
  };
  const dialogMethods = {
    showModal(this: HTMLDialogElement) { this.open = true; },
    close(this: HTMLDialogElement) { this.open = false; },
  };
  beforeAll(() => {
    for (const [name, method] of Object.entries(dialogMethods)) {
      Object.defineProperty(HTMLDialogElement.prototype, name, { configurable: true, value: method });
    }
  });
  afterAll(() => {
    for (const name of Object.keys(dialogMethods)) Reflect.deleteProperty(HTMLDialogElement.prototype, name);
  });

  async function openShop(name: string) {
    fireEvent.click(await screen.findByRole('button', { name: `Shop missing ingredients for ${name}` }));
    return within(screen.getByRole('dialog', { name: 'Shop Missing' }));
  }

  it('shops selected missing ingredients for a saved recipe and refreshes the grocery list', async () => {
    const pending = deferredReply();
    let added = false;
    const grocery = vi.fn<Handler>(() => [200, added ? [item(42, 'Peas')] : []]);
    const saved = { ...recipe, ingredients: ['rice', 'peas', 'carrots', 'onions'], missing_ingredients: result.missing_ingredients };
    const requests = fakeApi({ routes: {
      'GET /recipes': success([saved]), 'GET /grocery': grocery, 'POST /recipes/17/missing-to-cart': pending.handler,
    } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Recipes');
    const shop = await openShop(recipe.name);
    expect(shop.getByText('rice')).toBeVisible();
    for (const name of ['peas', 'carrots', 'onions', 'Add to Grocery List', 'Sync to Google Tasks']) {
      expect(shop.getByRole('checkbox', { name })).toBeChecked();
    }
    fireEvent.click(shop.getByRole('checkbox', { name: 'onions' }));
    fireEvent.click(shop.getByRole('checkbox', { name: 'Sync to Google Tasks' }));
    for (const name of ['Azure Standard', 'Kroger', 'Whole Foods', 'Walmart']) {
      expect(shop.getByRole('button', { name })).toHaveAttribute('aria-pressed', 'true');
    }
    fireEvent.click(shop.getByRole('button', { name: 'Whole Foods' }));
    fireEvent.click(shop.getByRole('button', { name: 'Walmart' }));
    const submit = shop.getByRole('button', { name: 'Add Missing to List & Carts' });
    submit.focus();
    fireEvent.click(submit);
    expect(submit).toHaveFocus();
    expect(submit).toBeEnabled();
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(submit);
    expect(pending.handler).toHaveBeenCalledTimes(1);
    expect(requests.request('/recipes/17/missing-to-cart', 'POST')?.body).toEqual({
      selected_ingredients: ['peas', 'carrots'], add_to_grocery_list: true, sync_google_tasks: false,
      stores: ['azure_standard', 'kroger'],
    });
    added = true;
    await act(async () => pending.respond([200, result]));
    expect(shop.getByText('Added to Grocery List: 1').parentElement).toHaveTextContent('peas');
    expect(shop.getByText('Already in Grocery List: 1').parentElement).toHaveTextContent('carrots');
    expect(shop.getByText('Google Tasks: Skipped').parentElement).toHaveTextContent('Sync was not requested.');
    expect(shop.getByRole('link', { name: 'Open Cart' })).toHaveAttribute('href', result.stores[0].cart_url);
    expect(shop.getByRole('link', { name: 'Frozen peas' })).toHaveAttribute('href', result.stores[1].items[0].item_url);
    expect(shop.getByRole('link', { name: 'Search for carrots' })).toHaveAttribute('href', result.stores[1].items[1].item_url);
    expect(shop.getByText('$2.49 · 16 oz')).toBeVisible();
    expect(shop.getByText('Some items require a store search.')).toBeVisible();
    fireEvent.click(shop.getByRole('button', { name: 'Close' }));
    selectPage('Grocery');
    expect(await screen.findByRole('article', { name: 'Peas' })).toBeVisible();
  });

  it.each(['http://example.com', 'javascript:void(0)', 'data:text/plain,example', 'not a URL'])(
    'renders only HTTPS links when a cart and item use %s', async (unsafeUrl) => {
      const [cart, items] = result.stores;
      const [matched, unmatched] = items.items;
      fakeApi({ routes: {
        'GET /recipes': success([recipe]),
        'POST /recipes/17/missing-to-cart': success({
          ...result, added_to_grocery: [], stores: [
            cart,
            { ...cart, store: 'walmart', display_name: 'Walmart', cart_url: unsafeUrl },
            { ...items, items: [matched, { ...unmatched, item_url: unsafeUrl }] },
          ],
        }),
      } });
      render(<App />);
      await screen.findByRole('navigation');
      selectPage('Recipes');
      const shop = await openShop(recipe.name);
      fireEvent.click(shop.getByRole('button', { name: 'Add Missing to List & Carts' }));
      const cartLink = await shop.findByRole('link', { name: 'Open Cart' });
      const itemLink = shop.getByRole('link', { name: 'Frozen peas' });
      expect(shop.getAllByRole('link')).toEqual([cartLink, itemLink]);
      expect(cartLink).toHaveAttribute('href', cart.cart_url);
      expect(itemLink).toHaveAttribute('href', matched.item_url);
      for (const link of [cartLink, itemLink]) {
        expect(link).toHaveAttribute('target', '_blank');
        expect(link).toHaveAttribute('rel', 'noopener noreferrer');
      }
      expect(shop.getByText('Cart link unavailable.')).toBeVisible();
      expect(shop.getByText('carrots', { selector: 'li span' })).toBeVisible();
    },
  );

  it('shops from an unsaved recipe search and skips the refresh when nothing was added', async () => {
    const grocery = vi.fn(success([]));
    const external = { ...recipe, id: null, name: 'External Rice Bowl', source: 'TheMealDB' };
    const requests = fakeApi({ routes: {
      'GET /recipes': success([]), 'GET /grocery': grocery,
      'GET /recipes/search?q=rice': success({ recipes: [external], warning: null }),
      'POST /recipes/missing-to-cart': success({
        ...result, recipe_id: null, recipe_name: null, selected_ingredients: ['peas'],
        added_to_grocery: [], already_in_grocery: [], stores: [],
      }),
    } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Recipes');
    field('Search recipes', 'rice');
    click('Search');
    const shop = await openShop(external.name);
    const loadCount = grocery.mock.calls.length;
    fireEvent.click(shop.getByRole('checkbox', { name: 'Add to Grocery List' }));
    fireEvent.click(shop.getByRole('button', { name: 'Add Missing to List & Carts' }));
    expect(await shop.findByText('Added to Grocery List: 0')).toBeVisible();
    expect(requests.request('/recipes/missing-to-cart', 'POST')?.body).toEqual({
      ingredients: ['rice', 'peas'], selected_ingredients: ['peas'],
      add_to_grocery_list: false, sync_google_tasks: true, stores: allStores,
    });
    expect(grocery).toHaveBeenCalledTimes(loadCount);
  });

  it('explains an empty ingredient selection and supports dismissal with Escape', async () => {
    const complete = { ...recipe, id: 18, name: 'All on hand', found_ingredients: recipe.ingredients, missing_ingredients: [] };
    const post = vi.fn(success(result));
    fakeApi({ routes: { 'GET /recipes': success([recipe, complete]), 'POST /recipes/17/missing-to-cart': post } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Recipes');
    const empty = await openShop(complete.name);
    expect(empty.getByText('No missing ingredients.')).toBeVisible();
    expect(empty.queryByRole('button', { name: 'Add Missing to List & Carts' })).not.toBeInTheDocument();
    fireEvent(screen.getByRole('dialog'), new Event('cancel', { cancelable: true }));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    const shop = await openShop(recipe.name);
    fireEvent.click(shop.getByRole('checkbox', { name: 'peas' }));
    expect(shop.getByText('Select at least one missing ingredient.')).toBeVisible();
    const submit = shop.getByRole('button', { name: 'Add Missing to List & Carts' });
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(submit);
    expect(post).not.toHaveBeenCalled();
  });

  it('shows the API error detail and allows retrying', async () => {
    fakeApi({ routes: {
      'GET /recipes': success([recipe]),
      'POST /recipes/17/missing-to-cart': () => [503, { detail: 'Store handoff is temporarily unavailable.' }],
    } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Recipes');
    const shop = await openShop(recipe.name);
    const submit = shop.getByRole('button', { name: 'Add Missing to List & Carts' });
    fireEvent.click(submit);
    expect(await shop.findByRole('alert')).toHaveTextContent('Store handoff is temporarily unavailable.');
    expect(submit.previousElementSibling).toBe(shop.getByRole('alert'));
    expect(submit).toHaveAttribute('aria-disabled', 'false');
  });
});

describe('recipes and meal planner', () => {
  const previouslyFocused = new WeakMap<HTMLDialogElement, Element | null>();
  const dialogMethods = {
    showModal(this: HTMLDialogElement) {
      previouslyFocused.set(this, document.activeElement);
      this.open = true;
      this.querySelector<HTMLElement>('input')?.focus();
    },
    close(this: HTMLDialogElement) {
      if (!this.open) return;
      this.open = false;
      const previous = previouslyFocused.get(this);
      if (this.isConnected && previous instanceof HTMLElement) previous.focus();
    },
  };
  beforeAll(() => {
    for (const [name, method] of Object.entries(dialogMethods)) {
      Object.defineProperty(HTMLDialogElement.prototype, name, { configurable: true, value: method });
    }
  });
  afterAll(() => {
    for (const name of Object.keys(dialogMethods)) Reflect.deleteProperty(HTMLDialogElement.prototype, name);
  });

  it('previews a recipe URL, saves edited details, and shows them on the saved card', async () => {
    const preview = {
      name: 'Bean Bowl', url: 'https://example.com/bean-bowl', source: 'example.com',
      ingredients: [{ original: '2 cups of cooked beans', name: 'beans' }, { original: '1 cup rice', name: 'rice' }],
      servings: '2 bowls', instructions: ['Simmer the beans.', 'Serve over rice.'],
    } satisfies RecipePreview;
    const loading = deferredReply();
    const saving = deferredReply();
    const api = fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/import/preview': loading.handler,
      'POST /recipes': saving.handler,
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    field('Recipe URL', preview.url);
    const trigger = screen.getByRole('button', { name: 'Preview recipe' });
    trigger.focus();
    fireEvent.click(trigger);
    const loadingButton = screen.getByRole('button', { name: 'Loading preview…' });
    expect(loadingButton).toHaveAttribute('aria-disabled', 'true');
    expect(loadingButton).toBeEnabled();
    fireEvent.click(loadingButton);
    expect(loading.handler).toHaveBeenCalledTimes(1);
    expect(api.request('/recipes/import/preview', 'POST')?.body).toEqual({ url: preview.url });
    await act(async () => { loading.respond([200, preview]); });

    const dialog = within(await screen.findByRole('dialog', { name: 'Review recipe' }));
    expect(api.request('/recipes', 'POST')).toBeUndefined();
    const previewSource = dialog.getByRole('link', { name: preview.url });
    expect(previewSource).toHaveAttribute('href', preview.url);
    expect(previewSource).toHaveAttribute('target', '_blank');
    expect(previewSource).toHaveAttribute('rel', 'noopener noreferrer');
    expect(dialog.getByLabelText('Ingredient 1')).toHaveValue('beans');
    expect(dialog.getByLabelText('Ingredient 1')).toHaveAccessibleDescription('2 cups of cooked beans');
    field('Recipe title', 'Weeknight Bean Bowl', dialog);
    field('Servings', '4 bowls', dialog);
    field('Ingredient 1', 'black beans', dialog);
    fireEvent.click(dialog.getByRole('button', { name: 'Remove ingredient 2' }));
    fireEvent.click(dialog.getByRole('button', { name: 'Add ingredient' }));
    field('Ingredient 2', '  cilantro  ', dialog);
    field('Step 1', 'Warm the beans.', dialog);
    fireEvent.click(dialog.getByRole('button', { name: 'Remove step 2' }));
    fireEvent.click(dialog.getByRole('button', { name: 'Add step' }));
    field('Step 2', 'Top with cilantro.', dialog);
    fireEvent.click(dialog.getByRole('button', { name: 'Save recipe' }));
    const savingButton = dialog.getByRole('button', { name: 'Saving…' });
    expect(savingButton).toHaveAttribute('aria-disabled', 'true');
    expect(savingButton).toBeEnabled();
    fireEvent.click(savingButton);
    expect(saving.handler).toHaveBeenCalledTimes(1);
    const edited = {
      name: 'Weeknight Bean Bowl', url: preview.url, source: preview.source,
      ingredients: ['black beans', 'cilantro'], servings: '4 bowls', instructions: ['Warm the beans.', 'Top with cilantro.'],
    };
    expect(api.request('/recipes', 'POST')?.body).toEqual(edited);
    await act(async () => { saving.respond([201, { ...recipe, ...edited }]); });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
    const card = within(await screen.findByRole('article', { name: edited.name }));
    expect(card.getByText('4 bowls')).toBeVisible();
    const instructions = card.getByText('Instructions');
    fireEvent.click(instructions);
    expect(card.getByText('Warm the beans.')).toBeVisible();
    expect(card.getByText('Top with cilantro.')).toBeVisible();
    const source = card.getByRole('link', { name: 'View recipe' });
    expect(source).toHaveAttribute('href', preview.url);
    expect(source).toHaveAttribute('rel', 'noopener noreferrer');
  });

  it('restores focus to the URL import form when canceling the preview', async () => {
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/import/preview': success({
        name: 'Bean Bowl', url: 'https://example.com/recipe', source: 'example.com',
        ingredients: [], servings: null, instructions: null,
      } satisfies RecipePreview),
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    field('Recipe URL', 'https://example.com/recipe');
    const trigger = screen.getByRole('button', { name: 'Preview recipe' });
    trigger.focus();
    fireEvent.click(trigger);
    const dialog = await screen.findByRole('dialog', { name: 'Review recipe' });
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Cancel' }));
    expect(dialog).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });

  it.each(['http://example.com/recipe', 'not a URL'])('shows the preview source %s as plain text', async (url) => {
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/import/preview': success({
        name: 'Bean Bowl', url, source: 'example.com', ingredients: [], servings: null, instructions: null,
      } satisfies RecipePreview),
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    field('Recipe URL', 'https://example.com/recipe');
    click('Preview recipe');
    const dialog = within(await screen.findByRole('dialog', { name: 'Review recipe' }));
    expect(dialog.getByText(url)).toBeVisible();
    expect(dialog.queryByRole('link', { name: url })).not.toBeInTheDocument();
  });

  it('moves focus after removing an ingredient or step from the preview', async () => {
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/import/preview': success({
        name: 'Bean Bowl', url: 'https://example.com/recipe', source: 'example.com',
        ingredients: ['beans', 'rice', 'parsley'].map((name) => ({ name, original: name })),
        servings: null, instructions: ['Warm the beans.', 'Cook the rice.', 'Top with parsley.'],
      } satisfies RecipePreview),
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    field('Recipe URL', 'https://example.com/recipe');
    click('Preview recipe');
    const dialog = within(await screen.findByRole('dialog', { name: 'Review recipe' }));
    for (const row of ['Ingredient', 'Step']) {
      function remove(index: number) {
        const button = dialog.getByRole('button', { name: `Remove ${row.toLowerCase()} ${index}` });
        button.focus();
        fireEvent.click(button);
        expect(button).not.toBeInTheDocument();
        expect(document.body).not.toHaveFocus();
      }
      const [first, third] = [1, 3].map((index) => dialog.getByLabelText(`${row} ${index}`));
      remove(2);
      expect(third).toHaveFocus();
      remove(2);
      expect(first).toHaveFocus();
      remove(1);
      expect(dialog.getByRole('button', { name: `Add ${row.toLowerCase()}` })).toHaveFocus();
    }
  });

  it.each([
    [401, 'Sign-in required.'],
    [403, 'Cross-origin request rejected.'],
    [422, 'No recipe was found on that page.'],
    [502, 'The recipe page could not be downloaded.'],
  ])('shows the backend preview error inline for %s', async (status, detail) => {
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/import/preview': () => [status, { detail }],
    } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    field('Recipe URL', 'https://example.com/recipe');
    click('Preview recipe');
    expect(await screen.findByRole('alert')).toHaveTextContent(detail);
    expect(screen.getByLabelText('Recipe URL')).toHaveAccessibleDescription(detail);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Preview recipe' })).toBeEnabled();
  });

  async function openRecipeScanner() {
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    await screen.findByText('No recipes saved yet.');
    const scanner = within(screen.getByRole('region', { name: 'Recipe photo scanner' }));
    const trigger = scanner.getByRole('button', { name: 'Scan Recipe Photo' });
    expect(trigger).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(trigger);
    expect(trigger).toHaveAttribute('aria-expanded', 'true');
    return scanner;
  }

  it('sends just the chosen photo and saves only after reviewing the editable preview', async () => {
    const photo = new File(['photo'], 'recipe.webp', { type: 'image/webp' });
    const preview: RecipePreview = {
      name: 'Bean Bowl', source: 'Photo', url: null, servings: '2 bowls', instructions: ['Simmer beans.'],
      ingredients: [{ original: '2 cups of beans', name: 'beans' }],
    };
    const scan = deferredReply();
    const api = fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/scan-photo': scan.handler,
      'POST /recipes': (body) => [201, { ...recipe, ...(body as object) }],
    } });
    const scanner = await openRecipeScanner();
    expect(scanner.getByText(/sends the photo to your configured AI provider.*third-party service.*does not store the photo/i))
      .toBeVisible();
    const camera = scanner.getByLabelText('Take recipe photo');
    const gallery = scanner.getByLabelText('Choose recipe photo from gallery');
    for (const picker of [camera, gallery]) expect(picker).toHaveAttribute('accept', 'image/jpeg,image/png,image/webp');
    expect(camera).toHaveAttribute('capture', 'environment');
    expect(gallery).not.toHaveAttribute('capture');
    fireEvent.change(camera, { target: { files: [new File(['other'], 'other.jpg', { type: 'image/jpeg' })] } });
    fireEvent.change(gallery, { target: { files: [photo] } });
    const button = scanner.getByRole('button', { name: 'Scan for recipe' });
    button.focus();
    fireEvent.click(button);
    expect(button).toBeEnabled();
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleName('Scanning recipe…');
    fireEvent.click(button);
    fireEvent.click(scanner.getByRole('button', { name: 'Scan Recipe Photo' }));
    expect(button).toBeVisible();
    expect(scan.handler).toHaveBeenCalledTimes(1);
    const request = api.fetcher.mock.calls.find(([url]) => url === '/api/recipes/scan-photo')?.[1];
    expect(request).toMatchObject({ method: 'POST', credentials: 'include' });
    expect(request?.headers).toBeUndefined();
    expect(request?.body).toBeInstanceOf(FormData);
    expect(Array.from((request?.body as FormData).entries())).toEqual([['image', photo]]);
    await act(async () => { scan.respond([200, preview]); });
    const dialog = within(await screen.findByRole('dialog', { name: 'Review recipe' }));
    expect(dialog.getByText('Photo')).toBeVisible();
    expect(dialog.queryByText('Source URL')).not.toBeInTheDocument();
    expect(dialog.getByLabelText('Ingredient 1')).toHaveValue('beans');
    expect(dialog.getByLabelText('Ingredient 1')).toHaveAccessibleDescription('2 cups of beans');
    expect(api.request('/recipes', 'POST')).toBeUndefined();
    field('Recipe title', 'Black Bean Bowl', dialog);
    field('Servings', '4 bowls', dialog);
    field('Ingredient 1', 'black beans', dialog);
    field('Step 1', 'Warm the beans.', dialog);
    fireEvent.click(dialog.getByRole('button', { name: 'Save recipe' }));
    expect(await screen.findByRole('article', { name: 'Black Bean Bowl' })).toBeVisible();
    expect(api.request('/recipes', 'POST')?.body).toEqual({
      name: 'Black Bean Bowl', source: 'Photo', url: null, servings: '4 bowls',
      ingredients: ['black beans'], instructions: ['Warm the beans.'],
    });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute('aria-disabled', 'true');
  });

  it('blocks empty, unsupported, and oversized selections before uploading', async () => {
    const scan = vi.fn(success({}));
    fakeApi({ routes: { 'GET /recipes': success([]), 'POST /recipes/scan-photo': scan } });
    const scanner = await openRecipeScanner();
    const button = scanner.getByRole('button', { name: 'Scan for recipe' });
    const camera = scanner.getByLabelText('Take recipe photo');
    expect(button).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(button);
    fireEvent.change(camera, { target: { files: [new File(['photo'], 'recipe.gif', { type: 'image/gif' })] } });
    expect(scanner.getByRole('alert')).toHaveTextContent('Choose a JPEG, PNG, or WebP photo.');
    fireEvent.click(button);
    fireEvent.change(camera, {
      target: { files: [new File([new Uint8Array(10 * 1024 * 1024 + 1)], 'recipe.png', { type: 'image/png' })] },
    });
    expect(scanner.getByRole('alert')).toHaveTextContent('Choose a photo that is 10 MiB or smaller.');
    expect(button).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(button);
    expect(scan).not.toHaveBeenCalled();
    fireEvent.change(camera, {
      target: { files: [new File([new Uint8Array(10 * 1024 * 1024)], 'recipe.png', { type: 'image/png' })] },
    });
    expect(scanner.queryByRole('alert')).not.toBeInTheDocument();
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });

  it('clears the previous selection when a picker is opened and canceled, and lets the same file be selected after an error', async () => {
    const photo = new File(['photo'], 'recipe.jpg', { type: 'image/jpeg' });
    const scan = vi.fn<Handler>(() => [422, { detail: { code: 'no_recipe_found', message: 'No recipe found.' } }]);
    fakeApi({ routes: { 'GET /recipes': success([]), 'POST /recipes/scan-photo': scan } });
    const scanner = await openRecipeScanner();
    const camera = scanner.getByLabelText('Take recipe photo');
    const gallery = scanner.getByLabelText('Choose recipe photo from gallery');
    const submit = scanner.getByRole('button', { name: 'Scan for recipe' });
    fireEvent.change(camera, { target: { files: [photo] } });
    expect(submit).toHaveAttribute('aria-disabled', 'false');
    fireEvent.click(gallery);
    fireEvent(gallery, new Event('cancel', { bubbles: true }));
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(submit);
    expect(scan).not.toHaveBeenCalled();
    fireEvent.change(gallery, { target: { files: [photo] } });
    fireEvent.click(submit);
    expect(await scanner.findByRole('alert')).toHaveTextContent('No recipe found.');
    fireEvent.click(submit);
    expect(scan).toHaveBeenCalledTimes(1);
    fireEvent.click(gallery);
    fireEvent.change(gallery, { target: { files: [photo] } });
    expect(scanner.queryByRole('alert')).not.toBeInTheDocument();
    expect(submit).toHaveAttribute('aria-disabled', 'false');
    fireEvent.click(submit);
    expect(await scanner.findByRole('alert')).toHaveTextContent('No recipe found.');
    expect(scan).toHaveBeenCalledTimes(2);
    expect((scan.mock.calls[1][0] as FormData).get('image')).toEqual(photo);
  });

  it.each([
    [200, { name: 'Discarded Photo', source: 'Photo', url: null, servings: null, instructions: null, ingredients: [] }],
    [503, { detail: { code: 'ai_not_configured', message: 'Stale scan error.' } }],
  ])('ignores a stale scan response (%s) after leaving Recipes, without interfering with a new scan', async (status, response) => {
    const oldScan = deferredReply();
    const newScan = deferredReply();
    const scan = vi.fn<Handler>().mockImplementationOnce(oldScan.handler).mockImplementationOnce(newScan.handler);
    fakeApi({ routes: { 'GET /recipes': success([]), 'POST /recipes/scan-photo': scan } });
    const photo = new File(['photo'], 'recipe.jpg', { type: 'image/jpeg' });
    const initialScanner = await openRecipeScanner();
    fireEvent.change(initialScanner.getByLabelText('Take recipe photo'), { target: { files: [photo] } });
    fireEvent.click(initialScanner.getByRole('button', { name: 'Scan for recipe' }));
    expect(oldScan.handler).toHaveBeenCalledTimes(1);
    selectPage('Pantry');
    expect(screen.queryByRole('region', { name: 'Recipe photo scanner' })).not.toBeInTheDocument();
    selectPage('Recipes');
    const scanner = within(screen.getByRole('region', { name: 'Recipe photo scanner' }));
    const submit = scanner.getByRole('button', { name: 'Scan for recipe' });
    expect(submit).toHaveAttribute('aria-disabled', 'true');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    fireEvent.change(scanner.getByLabelText('Take recipe photo'), { target: { files: [photo] } });
    submit.focus();
    fireEvent.click(submit);
    expect(newScan.handler).toHaveBeenCalledTimes(1);
    await act(async () => { oldScan.respond([status, response]); });
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(scanner.queryByRole('alert')).not.toBeInTheDocument();
    expect(submit).toHaveAccessibleName('Scanning recipe…');
    expect(submit).toHaveFocus();
    await act(async () => {
      newScan.respond([200, {
        name: 'Fresh Photo', source: 'Photo', url: null, servings: null, instructions: null, ingredients: [],
      } satisfies RecipePreview]);
    });
    const dialog = within(await screen.findByRole('dialog', { name: 'Review recipe' }));
    expect(dialog.getByLabelText('Recipe title')).toHaveValue('Fresh Photo');
    fireEvent.click(dialog.getByRole('button', { name: 'Cancel' }));
    expect(submit).toHaveFocus();
  });

  it.each([
    [401, null, 'Sign in to continue.'],
    [409, 'vision_not_supported', 'This model does not support images.'],
    [413, 'image_too_large', 'The image exceeds 10 MiB.'],
    [415, 'invalid_media_type', 'Submit a multipart upload.'],
    [415, 'unsupported_image', 'Choose a JPEG, PNG, or WebP image.'],
    [422, 'invalid_upload', 'The photo could not be read.'],
    [422, 'no_recipe_found', 'No recipe was found in this photo.'],
    [502, 'invalid_model_output', 'The AI did not return a valid recipe.'],
    [502, 'ai_provider_unavailable', 'The provider could not scan the image.'],
    [503, 'ai_not_configured', 'Set up a vision provider first.'],
  ])('shows the backend scan error for %s %s', async (status, code, message) => {
    const api = fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /recipes/scan-photo': () => [status, { detail: code ? { code, message } : message }],
      'GET /setup/status': success(setupStatus),
      'GET /setup/credentials': success(credentialStatus),
      'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
      'GET /sync/keep/config': success(keepConfig),
    } });
    const scanner = await openRecipeScanner();
    fireEvent.change(scanner.getByLabelText('Take recipe photo'), {
      target: { files: [new File(['photo'], 'recipe.jpg', { type: 'image/jpeg' })] },
    });
    fireEvent.click(scanner.getByRole('button', { name: 'Scan for recipe' }));
    expect(await scanner.findByRole('alert')).toHaveTextContent(message);
    expect(scanner.getByRole('button', { name: 'Scan for recipe' })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(api.request('/recipes', 'POST')).toBeUndefined();
    if (code === 'ai_not_configured') {
      expect(scanner.getByRole('alert')).toHaveTextContent('Settings → AI / Vision Provider');
      fireEvent.click(scanner.getByRole('button', { name: 'Open AI Settings' }));
      expect(await screen.findByRole('heading', { name: 'AI / Vision Provider' })).toHaveFocus();
    } else {
      expect(scanner.queryByRole('button', { name: 'Open AI Settings' })).not.toBeInTheDocument();
    }
  });

  it('does not link to HTTP or malformed recipe URLs', async () => {
    fakeApi({ routes: { 'GET /recipes': success([
      { ...recipe, url: 'http://example.com/recipe' },
      { ...recipe, id: 18, name: 'Other Recipe', url: 'not a URL' },
    ]) } });
    render(<App />);
    fireEvent.click(await screen.findByRole('button', { name: 'Recipes' }));
    for (const name of [recipe.name, 'Other Recipe']) {
      const card = within(await screen.findByRole('article', { name }));
      expect(card.queryByRole('link', { name: 'View recipe' })).not.toBeInTheDocument();
    }
  });

  it('refreshes the submitted recipe search after a pantry edit without interrupting AI suggestions', async () => {
    const pending = deferredReply();
    const updated = { ...recipe, score: 1, found_ingredients: ['rice', 'peas'], missing_ingredients: [] };
    const search = vi.fn(success({ recipes: [updated], warning: null }))
      .mockImplementationOnce(success({ recipes: [recipe], warning: null }));
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'GET /recipes/search?q=rice': search,
      'POST /suggestions/searches': pending.handler,
      'POST /suggestions/meals': success([{ name: 'Pea Soup', ingredients: [], reason: null }]),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    field('Search recipes', 'rice');
    click('Search');
    expect(await screen.findByText('50% on hand')).toBeVisible();
    expect(row('Rice Bowl').getByText('Missing')).toBeVisible();
    field('Search recipes', 'unsubmitted draft');
    click('Suggest meals');
    expect(await screen.findByText('Pea Soup')).toBeVisible();
    click('Suggest search terms');
    selectPage('Pantry');
    field('Item name', 'Peas');
    click('Add item');
    await screen.findByRole('article', { name: 'Peas' });
    selectPage('Recipes');
    expect(await screen.findByText('100% on hand')).toBeVisible();
    expect(row('Rice Bowl').getByText('peas')).toBeVisible();
    expect(row('Rice Bowl').queryByText('Missing')).not.toBeInTheDocument();
    expect(search).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Pea Soup')).toBeVisible();
    expect(screen.getByText(/Generating search suggestions/)).toBeVisible();
    await act(async () => pending.respond([200, ['pea dinner']]));
    expect(screen.getByRole('button', { name: 'pea dinner' })).toBeVisible();
  });

  it.each([
    ['an empty query', '', success({ recipes: [recipe], warning: null })],
    ['a refresh failure', 'rice', unavailable],
  ] as const)('falls back to saved recipes on return after %s', async (_kind, query, refresh) => {
    const search = vi.fn(refresh).mockImplementationOnce(success({ recipes: [recipe], warning: null }));
    fakeApi({ routes: { 'GET /recipes': success([]), ['GET /recipes/search?q=' + query]: search } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    field('Search recipes', query);
    click('Search');
    await screen.findByRole('article', { name: 'Rice Bowl' });
    selectPage('Pantry');
    selectPage('Recipes');
    expect(await screen.findByRole('heading', { name: 'Saved recipes' })).toBeVisible();
    expect(screen.queryByRole('article', { name: 'Rice Bowl' })).not.toBeInTheDocument();
    expect(search).toHaveBeenCalledTimes(query ? 2 : 1);
    if (query) expect(screen.getByRole('alert')).toHaveTextContent('Not configured');
  });

  it.each([
    ['meals', 'Suggest meals', [200, [{ name: 'Pea Soup', ingredients: [], reason: null }]], 'Pea Soup'],
    ['searches', 'Suggest search terms', [200, ['rice bowl']], 'rice bowl'],
    ['meals', 'Suggest meals', [200, []], /No meal suggestions were returned/],
    ['searches', 'Suggest search terms', [503, { detail: aiSetupHint }], `${aiSetupHint} You can still search by typing a term.`],
  ] satisfies [string, string, Reply, string | RegExp][])(
    'keeps the %s response when it completes on another tab: %s (%j)',
    async (kind, trigger, response, result) => {
      const pending = deferredReply();
      fakeApi({ routes: {
        'GET /recipes': success([]),
        ['POST /suggestions/' + kind]: pending.handler,
      } });
      render(<App />);
      await screen.findByRole('heading', { name: 'Cart Decisions' });
      selectPage('Recipes');
      click(trigger);
      expect(pending.handler).toHaveBeenCalledTimes(1);
      selectPage('Pantry');
      expect(screen.queryByRole('heading', { name: 'Recipes & Suggestions' })).not.toBeInTheDocument();
      await act(async () => pending.respond(response));
      selectPage('Recipes');
      expect(await screen.findByText(result)).toBeVisible();
      expect(screen.getByRole('button', { name: trigger })).toBeEnabled();
    },
  );

  it.each([
    ['meals', 'Suggest meals', /Generating meal suggestions/, [200, [{ name: 'Pea Soup', ingredients: [], reason: null }]], 'Pea Soup'],
    ['searches', 'Suggest search terms', /Generating search suggestions/, [503, { detail: 'Search suggestions are unavailable.' }], 'Search suggestions are unavailable. You can still search by typing a term.'],
  ] satisfies [string, string, RegExp, Reply, string | RegExp][])(
    'explains slow %s suggestions, prevents duplicates, and clears progress when the request settles',
    async (kind, trigger, message, reply, result) => {
      const pending = deferredReply();
      const other = vi.fn(success([]));
      fakeApi({ routes: {
        'GET /recipes': success([]),
        'POST /suggestions/meals': kind === 'meals' ? pending.handler : other,
        'POST /suggestions/searches': kind === 'searches' ? pending.handler : other,
      } });
      render(<App />);
      await screen.findByRole('heading', { name: 'Cart Decisions' });
      selectPage('Recipes');
      click(trigger);
      const progress = screen.getByText(message);
      expect(progress).toHaveAttribute('role', 'status');
      expect(progress).toHaveTextContent('The local model can take a minute or two.');
      selectPage('Pantry');
      selectPage('Recipes');
      for (const button of ['Suggest meals', 'Suggest search terms']) {
        expect(screen.getByRole('button', { name: button })).toBeDisabled();
        click(button);
      }
      expect(pending.handler).toHaveBeenCalledTimes(1);
      expect(other).not.toHaveBeenCalled();
      pending.respond(reply);
      expect(await screen.findByText(result)).toBeInTheDocument();
      expect(progress).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: trigger })).toBeEnabled();
    },
  );

  it('warns about scheduled meals, honors cancellation, and reports the cascade on confirmation', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true);
    const plan: MealPlan = { id: 5, scheduled_date: '2026-12-30', recipe };
    const api = fakeApi({ routes: {
      'GET /recipes': success([recipe]),
      'GET /meal-plans': success([plan, { ...plan, id: 6 }, { ...plan, id: 7, recipe: { ...recipe, id: 18 } }]),
      'DELETE /recipes/17': () => [204],
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    await screen.findByRole('article', { name: 'Rice Bowl' });
    click('Delete recipe');
    await waitFor(() => expect(confirm).toHaveBeenCalledWith(expect.stringMatching(/Rice Bowl.*2 scheduled meals/)));
    expect(api.request('/recipes/17', 'DELETE')).toBeUndefined();
    await waitFor(() => expect(screen.getByRole('button', { name: 'Delete recipe' })).toBeEnabled());
    click('Delete recipe');
    expect(await screen.findByText('Removed Rice Bowl and 2 scheduled meals.')).toBeInTheDocument();
    expect(api.request('/recipes/17', 'DELETE')).toBeDefined();
    expect(screen.queryByRole('article', { name: 'Rice Bowl' })).not.toBeInTheDocument();
  });

  it.each([
    ['no plans', success([]), 'Removed Rice Bowl.'],
    ['lookup error', unavailable, 'Not configured'],
  ] as const)('handles recipe deletion with %s', async (kind, handler, message) => {
    const confirm = vi.spyOn(window, 'confirm');
    const api = fakeApi({ routes: {
      'GET /recipes': success([recipe]),
      'GET /meal-plans': handler,
      'DELETE /recipes/17': () => [204],
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    await screen.findByRole('article', { name: 'Rice Bowl' });
    click('Delete recipe');
    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(confirm).not.toHaveBeenCalled();
    if (kind === 'lookup error') expect(api.request('/recipes/17', 'DELETE')).toBeUndefined();
    else expect(api.request('/recipes/17', 'DELETE')).toBeDefined();
  });

  it('searches from a suggested term, shows coverage, and adds ingredients', async () => {
    const api = fakeApi({ routes: {
      'GET /recipes': success([recipe]),
      'POST /suggestions/searches': success(['rice bowl']),
      'GET /recipes/search?q=rice%20bowl': success({ recipes: [recipe], warning: 'External recipe search is unavailable.' }),
      'POST /recipes/17/add-missing-to-grocery': success({ added: ['peas'] }),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    await screen.findByRole('article', { name: 'Rice Bowl' });
    expect(screen.getByText('50% on hand')).toBeInTheDocument();
    expect(row('Rice Bowl').getByText('peas')).toBeInTheDocument();
    field('Preferences', 'cheap');
    click('Suggest search terms');
    fireEvent.click(await screen.findByRole('button', { name: 'rice bowl' }));
    expect(await screen.findByText('External recipe search is unavailable.')).toBeInTheDocument();
    expect(api.request('/suggestions/searches', 'POST')?.body).toEqual({ source: 'recipes', preferences: 'cheap' });
    click('Add missing to grocery');
    expect(await screen.findByText('Added to grocery: peas.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Schedule' })).not.toBeInTheDocument();
  });

  it('saves a custom recipe and an AI meal suggestion', async () => {
    const api = fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /suggestions/meals': success([{ name: 'Pea Soup', ingredients: ['peas'], reason: 'Uses pantry staples.' }]),
      'POST /recipes': (body) => [201, { ...recipe, ...(body as object) }],
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    expect(await screen.findByText('No recipes saved yet.')).toBeInTheDocument();
    field('Recipe name', 'Rice Bowl');
    field('Ingredients', 'rice, peas');
    click('Save custom recipe');
    await screen.findByRole('article', { name: 'Rice Bowl' });
    expect(api.request('/recipes', 'POST')?.body).toEqual({ name: 'Rice Bowl', ingredients: ['rice', 'peas'] });
    click('Suggest meals');
    expect(await screen.findByText('Uses pantry staples.')).toBeInTheDocument();
    click('Save as recipe');
    expect(await screen.findByText('Saved Pea Soup.')).toBeInTheDocument();
  });

  it('keeps recipe tools usable when suggestions are unavailable or empty', async () => {
    fakeApi({ routes: {
      'GET /recipes': success([]),
      'POST /suggestions/meals': aiNotConfigured,
      'POST /suggestions/searches': success([]),
      'GET /recipes/search?q=beans': success({ recipes: [], warning: null }),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Recipes');
    click('Suggest meals');
    expect(await screen.findByText(`${aiSetupHint} You can still search or create a recipe.`)).toBeInTheDocument();
    click('Suggest search terms');
    expect(await screen.findByText(/No search suggestions/)).toBeInTheDocument();
    field('Search recipes', 'beans');
    click('Search');
    expect(await screen.findByText('No matching recipes found.')).toBeInTheDocument();
  });

});

describe('Shopping store carts', () => {
  const approval = (simpleId: string, productId: number, provider: Product['provider'], description: string) =>
    ({ status: 'approved', simpleId, productId, match: { provider, description } });
  const azureCart = () => within(screen.getByRole('region', { name: 'Azure Standard Cart' }));
  const pushLabel = 'Push to Azure Standard Cart';
  const pushPath = azureBase + '/cart/push';
  const pushedCartUrl = 'https://azurestandard.com/cart?order=123';
  const pushMessage = 'Added 1, updated 0, skipped 0 in your Azure Standard cart.';
  const pushResult = {
    order_id: '123', order_created: false, cart_url: pushedCartUrl, message: pushMessage, pushed: 1, updated: 0, skipped: 0,
    items: [{ item_id: 1, name: 'Rice', status: 'pushed', product_url: azureProductUrl }],
  };

  function approvedAzureItems(...names: string[]) {
    const grocery = names.map((name, index) => item(index + 1, name, {
      product_id: index + 11, product_url: index ? 'http://example.org/unsafe' : azureProductUrl,
    }));
    localStorage.setItem('pantrydb.cart-decisions.9', JSON.stringify(Object.fromEntries(
      grocery.map((row) => [row.id, approval(row.simple_id, row.product_id!, 'azure_standard', row.name + ' pack')]),
    )));
    return grocery;
  }

  async function openShopping() {
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Shopping');
    return screen.findByRole('heading', { name: 'Shopping' });
  }

  it('shows four store carts and the empty grocery estimate', async () => {
    fakeApi();
    await openShopping();
    for (const store of ['Azure Standard', 'Kroger', 'Whole Foods', 'Walmart']) {
      expect(screen.getByRole('region', { name: store + ' Cart' })).toBeVisible();
    }
    const total = within(screen.getByRole('region', { name: 'Estimated grocery total' }));
    expect(total.getByText('$0.00')).toBeVisible();
    expect(total.getByText('0 items on your grocery list')).toBeVisible();
    expect(screen.queryByRole('region', { name: 'Unassigned / Manual' })).not.toBeInTheDocument();
    expect(azureCart().queryByRole('button', { name: pushLabel })).not.toBeInTheDocument();
  });

  it('pushes only approved Azure Standard items and reports successes and skipped items', async () => {
    const grocery = [...approvedAzureItems('Rice', 'Flour', 'Oats', 'Beans'), item(5, 'Manual item')];
    const push = deferredReply();
    const mock = fakeApi({ grocery, routes: { ['POST ' + pushPath]: push.handler } });
    await openShopping();
    const azure = azureCart();
    const productLink = azure.getByRole('link', { name: 'Open at Azure Standard: Rice' });
    expect(productLink).toHaveAttribute('href', azureProductUrl);
    expect(productLink).toHaveAttribute('target', '_blank');
    expect(productLink).toHaveAttribute('rel', 'noopener noreferrer');
    expect(azure.queryByRole('link', { name: 'Open at Azure Standard: Flour' })).not.toBeInTheDocument();
    expect(screen.getByText('Push approved Azure Standard items to your signed-in account cart. Kroger and Whole Foods are link-only.')).toBeVisible();
    const button = azure.getByRole('button', { name: pushLabel });
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toBeEnabled();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(button);
    expect(push.handler).toHaveBeenCalledTimes(1);
    expect(mock.request(pushPath, 'POST')?.body).toEqual({ item_ids: [1, 2, 3, 4] });

    const summary = 'Added 1, updated 1, skipped 2 in your Azure Standard cart.';
    const cartUrl = 'https://www.azurestandard.com/cart?order=123';
    const row = (item_id: number, name: string, status: AzureCartPushItem['status'], reason: string | null = null, message: string | null = null): AzureCartPushItem =>
      ({ item_id, name, status, reason, message, sku: null, cart_quantity: null, previous_quantity: null, product_url: null });
    push.respond([200, {
      order_id: '123', order_created: false, cart_url: cartUrl, pushed: 1, updated: 1, skipped: 2, message: summary,
      items: [row(1, 'Rice', 'pushed'), row(2, 'Flour', 'updated'), row(3, 'Oats', 'skipped', 'already_in_cart'),
        row(4, 'Beans', 'skipped', 'price_increased', 'Review the higher price in your cart.')],
    }]);
    expect(await azure.findByText(summary)).toBeVisible();
    const rows = azure.getAllByRole('listitem');
    expect(rows.map((result) => result.textContent)).toEqual([
      'Rice: Pushed', 'Flour: Updated', 'Oats: Already in cart', 'Beans: Skipped — Review the higher price in your cart.',
    ]);
    const cartLink = azure.getByRole('link', { name: 'Open Azure Standard Cart' });
    expect(cartLink).toHaveAttribute('href', cartUrl);
    expect(cartLink).toHaveAttribute('target', '_blank');
    expect(cartLink).toHaveAttribute('rel', 'noopener noreferrer');
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });

  it('shows a recovered Azure Standard product link for the matching item after pushing', async () => {
    const grocery = approvedAzureItems('Rice', 'Flour');
    const message = 'Added 2, updated 0, skipped 0 in your Azure Standard cart.';
    grocery.forEach((row) => { row.product_url = null; });
    fakeApi({ grocery, routes: {
      ['POST ' + pushPath]: success({
        order_id: '123', order_created: false, cart_url: 'https://www.azurestandard.com/cart',
        pushed: 2, updated: 0, skipped: 0, message,
        items: grocery.map(({ id, name }) => ({
          item_id: id, name, status: 'pushed', reason: null, message: null, sku: null,
          cart_quantity: 2, previous_quantity: null, product_url: id === 1 ? azureProductUrl : 'http://example.org/unsafe',
        })),
      }),
    } });
    await openShopping();
    const azure = azureCart();
    const name = 'Open at Azure Standard: Rice';
    expect(azure.queryByRole('link', { name })).not.toBeInTheDocument();
    fireEvent.click(azure.getByRole('button', { name: pushLabel }));
    const link = await azure.findByRole('link', { name });
    expect(link).toHaveAttribute('href', azureProductUrl);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(azure.queryByRole('link', { name: 'Open at Azure Standard: Flour' })).not.toBeInTheDocument();
  });

  it('ignores an unsafe cart response URL and omits an empty results list', async () => {
    const message = 'Added 0, updated 0, skipped 0 in your Azure Standard cart.';
    fakeApi({ grocery: approvedAzureItems('Rice'), routes: {
      ['POST ' + pushPath]: success({ message, items: [], cart_url: 'http://example.org/unsafe' }),
    } });
    await openShopping();
    const azure = azureCart();
    fireEvent.click(azure.getByRole('button', { name: pushLabel }));
    expect(await azure.findByText(message)).toBeVisible();
    expect(azure.getByRole('link', { name: 'Open Azure Standard Cart' })).toHaveAttribute('href', 'https://www.azurestandard.com/cart');
    expect(azure.queryByRole('list')).not.toBeInTheDocument();
  });

  it('rejects spoofed Azure Standard grocery, recovered product and cart links', async () => {
    const grocery = approvedAzureItems('Rice', 'Flour');
    grocery[0].product_url = null;
    grocery[1].product_url = azureSpoofedProductUrl;
    fakeApi({ grocery, routes: {
      ['POST ' + pushPath]: success({
        ...pushResult, cart_url: azureSpoofedCartUrl,
        items: [{ ...pushResult.items[0], product_url: azureSpoofedProductUrl }],
      }),
    } });
    await openShopping();
    const azure = azureCart();
    expect(azure.queryByRole('link', { name: 'Open at Azure Standard: Flour' })).not.toBeInTheDocument();
    fireEvent.click(azure.getByRole('button', { name: pushLabel }));
    expect(await azure.findByText(pushMessage)).toBeVisible();
    expect(azure.queryByRole('link', { name: 'Open at Azure Standard: Rice' })).not.toBeInTheDocument();
    expect(azure.getByRole('link', { name: 'Open Azure Standard Cart' })).toHaveAttribute('href', 'https://www.azurestandard.com/cart');
  });

  it('clears a finished Azure push and its links after marking another Azure item purchased', async () => {
    const grocery = approvedAzureItems('Rice', 'Flour');
    grocery[0].product_url = null;
    fakeApi({ grocery, routes: { ['POST ' + pushPath]: success(pushResult) } });
    await openShopping();
    const azure = azureCart();
    const cartLink = azure.getByRole('link', { name: 'Open Azure Standard Cart' });
    fireEvent.click(azure.getByRole('button', { name: pushLabel }));
    expect(await azure.findByText(pushMessage)).toBeVisible();
    expect(await azure.findByRole('link', { name: 'Open at Azure Standard: Rice' })).toBeVisible();
    expect(cartLink).toHaveAttribute('href', pushedCartUrl);

    fireEvent.click(azure.getByRole('button', { name: /mark purchased.*: Flour/i }));
    await waitFor(() => expect(azure.queryByRole('article', { name: 'Flour' })).not.toBeInTheDocument());
    expect(azure.queryByText(pushMessage)).not.toBeInTheDocument();
    expect(azure.queryByRole('link', { name: 'Open at Azure Standard: Rice' })).not.toBeInTheDocument();
    expect(cartLink).toHaveAttribute('href', 'https://www.azurestandard.com/cart');
  });

  it.each([200, 502])('drops a stale Azure push HTTP %i after the Azure cart changes', async (httpStatus) => {
    const pending = deferredReply();
    const current = deferredReply();
    const push = vi.fn<Handler>().mockImplementationOnce(pending.handler).mockImplementationOnce(current.handler);
    fakeApi({ grocery: approvedAzureItems('Rice', 'Flour'), routes: { ['POST ' + pushPath]: push } });
    await openShopping();
    const azure = azureCart();
    const button = azure.getByRole('button', { name: pushLabel });
    fireEvent.click(button);
    fireEvent.click(azure.getByRole('button', { name: /mark purchased.*: Flour/i }));
    await waitFor(() => expect(azure.queryByRole('article', { name: 'Flour' })).not.toBeInTheDocument());
    expect(button).toHaveAttribute('aria-disabled', 'false');
    fireEvent.click(button);
    expect(push).toHaveBeenNthCalledWith(2, { item_ids: [1] });
    await act(async () => pending.respond(httpStatus === 200 ? [200, pushResult] : [502, { detail: 'Stale cart error' }]));
    expect(azure.queryByText(pushMessage)).not.toBeInTheDocument();
    expect(azure.queryByRole('alert')).not.toBeInTheDocument();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    current.respond([200, pushResult]);
    expect(await azure.findByText(pushMessage)).toBeVisible();
  });

  it('clears a push error when an approved Azure item quantity is edited', async () => {
    const rice = item(1, 'Rice', { product_id: 11 });
    const detail = 'Could not reach Azure Standard. Try again later.';
    fakeApi({ routes: { ['POST ' + pushPath]: () => [502, { detail }] } });
    const props = {
      summary: { estimated_total: 0, unpriced_items: 1, categories: {} },
      decisions: { 1: { status: 'approved', simpleId: 'rice', productId: 11,
        match: { provider: 'azure_standard', description: 'Rice pack' } } } as const,
      busy: false, onPurchase: async () => true, onReviewItem: vi.fn(),
    };
    const shopping = render(<Shopping {...props} items={[rice]} />);
    const azure = azureCart();
    fireEvent.click(azure.getByRole('button', { name: pushLabel }));
    expect(await azure.findByRole('alert')).toHaveTextContent(detail);
    shopping.rerender(<Shopping {...props} items={[{ ...rice, quantity: 3 }]} />);
    expect(azure.getByText(/Qty 3/)).toBeVisible();
    expect(azure.queryByRole('alert')).not.toBeInTheDocument();
  });

  it.each([
    [409, 'Your Azure Standard session expired.', true],
    [409, 'Another Azure Standard request is already running. Try again shortly.', false],
    [502, 'Could not reach Azure Standard. Try again later.', false],
  ] as const)('handles an Azure Standard cart push HTTP %i (%s)', async (status, detail, promptSignIn) => {
    fakeApi({ grocery: approvedAzureItems('Rice'), routes: { ['POST ' + pushPath]: () => [status, { detail }] } });
    await openShopping();
    const azure = azureCart();
    const button = azure.getByRole('button', { name: pushLabel });
    fireEvent.click(button);
    const alert = await azure.findByRole('alert');
    expect(alert).toHaveTextContent(detail);
    if (promptSignIn) expect(alert).toHaveTextContent('Sign in again in Settings → Azure Standard');
    else expect(alert).not.toHaveTextContent('Settings → Azure Standard');
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });

  it('only uses current approvals and Whole Foods links, and estimates quantities without double counting', async () => {
    const grocery = [
      item(1, 'Flour', { product_id: 11, price: '3.25', size: '2 lb' }),
      item(2, 'Milk', { product_id: 12 }),
      item(3, 'Spinach', { product_id: 13, price: '1.25', product_url: wholeFoodsUrl }),
      item(4, 'Yogurt', { product_id: 14, price: '2.50' }),
      item(5, 'Tea', { product_id: 15, price: '2.00', product_url: 'https://www.amazon.com.example.org/tea' }),
      item(6, 'Eggs', { product_id: 16, price: '3.00', product_url: wholeFoodsUrl }),
    ];
    localStorage.setItem('pantrydb.cart-decisions.9', JSON.stringify({
      1: approval('flour', 11, 'azure_standard', 'Unbleached flour'),
      2: approval('milk', 12, 'kroger', 'Organic milk'),
      4: approval('yogurt', 99, 'kroger', 'Stale product'),
      6: approval('eggs', 16, 'kroger', 'Large eggs'),
    }));
    fakeApi({ grocery });
    await openShopping();
    const store = (name: string) => within(screen.getByRole('region', { name: name + ' Cart' }));
    const azure = store('Azure Standard');
    expect(azure.getByText('Unbleached flour')).toBeVisible();
    expect(azure.getByText('Qty 2 · 2 lb · $3.25 each · $6.50 total')).toBeVisible();
    expect(azure.getByText('$6.50')).toBeVisible();
    const kroger = store('Kroger');
    expect(kroger.getByText('Subtotal excludes items without a price.')).toBeVisible();
    expect(kroger.getByText('$6.00')).toBeVisible();
    expect(kroger.getByRole('article', { name: 'Eggs' })).toBeVisible();
    const wholeFoods = store('Whole Foods');
    expect(wholeFoods.getByText('$2.50')).toBeVisible();
    expect(wholeFoods.queryByRole('article', { name: 'Eggs' })).not.toBeInTheDocument();
    const link = wholeFoods.getByRole('link', { name: 'Open at Whole Foods: Spinach' });
    expect(link).toHaveAttribute('href', wholeFoodsUrl);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    const manual = within(screen.getByRole('region', { name: 'Unassigned / Manual' }));
    expect(manual.getByRole('article', { name: 'Yogurt' })).toBeVisible();
    expect(manual.getByRole('article', { name: 'Tea' })).toBeVisible();
    const total = within(screen.getByRole('region', { name: 'Estimated grocery total' }));
    expect(total.getByText('$24.00')).toBeVisible();
    expect(total.getByText('6 items on your grocery list · 1 item without prices')).toBeVisible();
    fireEvent.click(manual.getByRole('button', { name: 'Review for Cart: Yogurt' }));
    expect(await screen.findByRole('heading', { name: 'Cart Decisions' })).toBeVisible();
    expect(screen.getByRole('article', { name: 'Yogurt' })).toHaveFocus();
  });

  it('moves purchased items to the pantry and refreshes the Shopping estimate', async () => {
    const mock = fakeApi({ grocery: [item(3, 'Spinach', { product_url: wholeFoodsUrl, price: '1.25' })] });
    await openShopping();
    click('Mark Purchased → Move to Pantry: Spinach');
    await waitFor(() => expect(screen.queryByRole('article', { name: 'Spinach' })).not.toBeInTheDocument());
    expect(mock.request('/grocery/3/check', 'POST')).toEqual({ body: undefined });
    expect(screen.getByText('0 items on your grocery list')).toBeVisible();
    selectPage('Pantry');
    expect(screen.getByRole('article', { name: 'Spinach' })).toBeVisible();
  });

  it('keeps the purchase button focusable and surfaces errors from the grocery endpoint', async () => {
    const response = deferredReply();
    fakeApi({
      grocery: [item(3, 'Spinach', { product_url: wholeFoodsUrl })],
      routes: { 'POST /grocery/3/check': response.handler },
    });
    await openShopping();
    const button = screen.getByRole('button', { name: 'Mark Purchased → Move to Pantry: Spinach' });
    button.focus();
    fireEvent.click(button);
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    response.respond([409, { detail: 'This item could not be moved.' }]);
    expect(await screen.findByRole('alert')).toHaveTextContent('This item could not be moved.');
    expect(response.handler).toHaveBeenCalledTimes(1);
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });
});

describe('Gmail Receipt Sync', () => {
  const settings = withinPanel('Gmail Receipt Sync');

  async function renderGmail(routes: Record<string, Handler> = {}) {
    const mock = fakeApi({ routes });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Settings');
    return mock;
  }

  it('shows when credentials are missing and copies the Google Cloud redirect URI', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    await renderGmail();
    expect(await settings().findByText(/Shared Google OAuth client credentials are not configured/)).toBeVisible();
    expect(settings().getByText('Gmail: Not connected')).toBeVisible();
    expect(settings().getByText('Gmail read access: Not granted')).toBeVisible();
    expect(settings().getByText('Last receipt sync: Never')).toBeVisible();
    expect(settings().getByRole('button', { name: 'Connect Gmail' })).toBeDisabled();
    expect(settings().getByText(gmailDisconnected.redirect_uri)).toBeVisible();
    const copy = settings().getByRole('button', { name: 'Copy redirect URI for Gmail OAuth' });
    expect(copy).toHaveTextContent('Copy redirect URI');
    fireEvent.click(copy);
    expect(writeText).toHaveBeenCalledWith(gmailDisconnected.redirect_uri);
    expect(await settings().findByText('Redirect URI copied.')).toBeVisible();
  });

  it('offers reconnect without enabling receipt sync when read access is missing', async () => {
    await renderGmail({ ['GET ' + gmailBase + '/status']: success({ ...gmailConnected, scope_granted: false }) });
    expect(await settings().findByText('Gmail: Connected')).toBeVisible();
    expect(settings().getByText('Gmail read access: Not granted')).toBeVisible();
    expect(settings().getByRole('button', { name: 'Reconnect Gmail' })).toBeEnabled();
    expect(settings().queryByRole('button', { name: 'Sync Receipts' })).not.toBeInTheDocument();
  });

  it.each([
    ['connected', 'status', 'Gmail connected. You can now sync receipts.'],
    ['denied', 'alert', 'Gmail wasn’t connected. Try connecting again when you’re ready.'],
  ])('opens Settings and clears the Gmail OAuth result %s', async (result, role, message) => {
    window.history.replaceState({ preserved: true }, '', '/?gmail=' + result + '&source=phone#workspace');
    fakeApi({ routes: { ['GET ' + gmailBase + '/status']: success(result === 'connected' ? gmailConnected : gmailDisconnected) } });
    render(<App />);
    expect(await screen.findByRole('heading', { name: 'Settings & Sync' })).toBeVisible();
    expect(await settings().findByText(message)).toHaveAttribute('role', role);
    expect(window.location.search + window.location.hash).toBe('?source=phone#workspace');
    expect(window.history.state).toEqual({ preserved: true });
    selectPage('Grocery');
    selectPage('Settings');
    expect(settings().queryByText(message)).not.toBeInTheDocument();
  });

  it.each([
    '/relative',
    'http://accounts.google.com/o/oauth2/v2/auth',
    'https://accounts.google.com.example.com/o/oauth2/v2/auth',
    'https://accounts.google.com@example.com/o/oauth2/v2/auth',
    'https://accounts.google.com:444/o/oauth2/v2/auth',
  ])('rejects an invalid Gmail OAuth destination: %s', async (auth_url) => {
    const oauth = deferredReply();
    await renderGmail({
      ['GET ' + gmailBase + '/status']: success({ ...gmailDisconnected, configured: true }),
      ['GET ' + gmailBase + '/oauth/start']: oauth.handler,
    });
    const button = await settings().findByRole('button', { name: 'Connect Gmail' });
    const initialUrl = window.location.href;
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveFocus();
    fireEvent.click(button);
    expect(oauth.handler).toHaveBeenCalledTimes(1);
    oauth.respond([200, { auth_url, redirect_uri: gmailDisconnected.redirect_uri }]);
    expect(await settings().findByRole('alert')).toHaveTextContent('Could not open Google authorization.');
    expect(window.location.href).toBe(initialUrl);
  });

  it.each([false, true])('opens a valid Gmail OAuth URL only if Settings is still mounted (left: %s)', async (leftSettings) => {
    const oauth = deferredReply();
    const { jsdom } = globalThis as typeof globalThis & { jsdom: { virtualConsole: EventEmitter } };
    const browserEvents = vi.spyOn(jsdom.virtualConsole, 'emit');
    await renderGmail({
      ['GET ' + gmailBase + '/status']: success({ ...gmailDisconnected, configured: true }),
      ['GET ' + gmailBase + '/oauth/start']: oauth.handler,
    });
    fireEvent.click(await settings().findByRole('button', { name: 'Connect Gmail' }));
    expect(oauth.handler).toHaveBeenCalledTimes(1);
    if (leftSettings) {
      selectPage('Grocery');
      expect(screen.queryByRole('region', { name: 'Gmail Receipt Sync' })).not.toBeInTheDocument();
    }

    await act(async () => {
      oauth.respond([200, { auth_url: 'https://accounts.google.com/o/oauth2/v2/auth', redirect_uri: gmailDisconnected.redirect_uri }]);
    });
    const navigationAttempts = browserEvents.mock.calls.filter(([event, error]) =>
      event === 'jsdomError' && String(error).includes('Not implemented: navigation to another Document'));
    expect(navigationAttempts).toHaveLength(leftSettings ? 0 : 1);
  });

  it('explains when Google credentials disappear before starting OAuth', async () => {
    const detail = 'Configure the Google OAuth client ID and secret to connect Gmail.';
    await renderGmail({
      ['GET ' + gmailBase + '/status']: success({ ...gmailDisconnected, configured: true }),
      ['GET ' + gmailBase + '/oauth/start']: () => [503, { detail }],
    });
    fireEvent.click(await settings().findByRole('button', { name: 'Connect Gmail' }));
    expect(await settings().findByRole('alert')).toHaveTextContent(detail);
  });

  it('disconnects Gmail and clears the connection status and last sync', async () => {
    const mock = await renderGmail({
      ['GET ' + gmailBase + '/status']: success({ ...gmailConnected, last_synced_at: gmailSyncResult.last_synced_at }),
      ['DELETE ' + gmailBase + '/connection']: () => [204],
    });
    const button = await settings().findByRole('button', { name: 'Disconnect Gmail' });
    button.focus();
    fireEvent.click(button);
    expect(await settings().findByText('Gmail disconnected.')).toBeVisible();
    expect(mock.request(gmailBase + '/connection', 'DELETE')).toEqual({ body: undefined });
    expect(settings().getByRole('heading', { name: 'Gmail Receipt Sync' })).toHaveFocus();
    expect(settings().getByText('Gmail: Not connected')).toBeVisible();
    expect(settings().getByText('Gmail read access: Not granted')).toBeVisible();
    expect(settings().getByText('Last receipt sync: Never')).toBeVisible();
    expect(settings().queryByRole('button', { name: 'Sync Receipts' })).not.toBeInTheDocument();
  });

  it('syncs receipts with the entered limits, displays totals, and refreshes the pantry', async () => {
    let synced = false;
    const mock = await renderGmail({
      ['GET ' + gmailBase + '/status']: success(gmailConnected),
      ['POST ' + gmailBase + '/sync']: () => { synced = true; return [200, gmailSyncResult]; },
      'GET /pantry': () => [200, synced ? [item(50, 'Receipt apples')] : []],
    });
    const button = await settings().findByRole('button', { name: 'Sync Receipts' });
    expect(settings().getByLabelText('Lookback days')).toHaveValue(30);
    expect(settings().getByLabelText('Max messages')).toHaveValue(25);
    field('Lookback days', '60', settings());
    field('Max messages', '12', settings());
    fireEvent.click(button);
    const summary = (await settings().findByRole('heading', { name: 'Receipt sync complete' })).parentElement;
    expect(summary).toHaveAttribute('role', 'status');
    for (const line of ['Messages scanned: 7', 'Receipts imported: 3', 'Receipts skipped: 4', 'Items added: 5',
      'Items updated: 2', 'Walmart item IDs captured: 1', 'Pantry updated.']) {
      expect(summary).toHaveTextContent(line);
    }
    expect(settings().getByText('Last receipt sync: ' + new Date(gmailSyncResult.last_synced_at!).toLocaleString())).toBeVisible();
    expect(mock.request(gmailBase + '/sync', 'POST')).toEqual({ body: { lookback_days: 60, max_messages: 12 } });
    selectPage('Pantry');
    expect(await screen.findByRole('article', { name: 'Receipt apples' })).toBeVisible();
  });

  it('shows a zero-result sync summary without treating it as an error', async () => {
    await renderGmail({
      ['GET ' + gmailBase + '/status']: success(gmailConnected),
      ['POST ' + gmailBase + '/sync']: success({
        ...gmailSyncResult, scanned_messages: 0, imported_receipts: 0, skipped_receipts: 0,
        items_added: 0, items_updated: 0, walmart_item_ids_captured: 0, message: null,
      }),
    });
    fireEvent.click(await settings().findByRole('button', { name: 'Sync Receipts' }));
    expect(await settings().findByText('Receipts imported: 0')).toBeVisible();
    expect(settings().queryByRole('alert')).not.toBeInTheDocument();
  });

  it('reloads connection status when a sync reports not configured', async () => {
    let connected = true;
    await renderGmail({
      ['GET ' + gmailBase + '/status']: () => [200, connected ? gmailConnected : gmailDisconnected],
      ['POST ' + gmailBase + '/sync']: () => {
        connected = false;
        return [200, { ...gmailSyncResult, status: 'not_configured', message: 'Connect Gmail before syncing receipts.' }];
      },
    });
    fireEvent.click(await settings().findByRole('button', { name: 'Sync Receipts' }));
    expect(await settings().findByRole('alert')).toHaveTextContent('Connect Gmail before syncing receipts.');
    expect(await settings().findByText('Gmail: Not connected')).toBeVisible();
    expect(settings().queryByRole('heading', { name: 'Receipt sync complete' })).not.toBeInTheDocument();
  });

  it.each([
    [409, 'Gmail connection changed during sync. Try again.', 'Gmail connection changed during sync. Try again.'],
    [422, [{ loc: ['body', 'max_messages'], msg: 'Input should be less than or equal to 100' }], 'max_messages: Input should be less than or equal to 100'],
    [502, 'Gmail could not be reached. Reconnect Gmail and try again.', 'Gmail could not be reached. Reconnect Gmail and try again.'],
  ])('shows HTTP %i sync detail and allows retrying', async (status, detail, message) => {
    await renderGmail({
      ['GET ' + gmailBase + '/status']: success(gmailConnected),
      ['POST ' + gmailBase + '/sync']: () => [status, { detail }],
    });
    const button = await settings().findByRole('button', { name: 'Sync Receipts' });
    fireEvent.click(button);
    expect(await settings().findByRole('alert')).toHaveTextContent(message);
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });
});

function withinPanel(name: string) {
  return () => within(screen.getByRole('region', { name }));
}

describe('Walmart cart from groceries', () => {
  const panel = withinPanel('Walmart Cart');
  const cart: WalmartGroceryCartResult = {
    cart_url: 'https://affil.walmart.com/cart/addToCart?items=12345|2',
    included_items: [{ grocery_item_id: 1, name: 'Apples', us_item_id: '12345', quantity: 2 }],
    skipped_items: [
      { grocery_item_id: 2, name: 'Carrots', reason: 'no_walmart_item_id' },
      { grocery_item_id: 3, name: 'Spinach', reason: 'invalid_quantity' },
      { grocery_item_id: 4, name: 'Peaches', reason: 'cart_limit' },
    ],
  };

  async function openGrocery(handler: Handler, grocery: Item[] = []) {
    const mock = fakeApi({ grocery, routes: { ['POST ' + walmartCartPath]: handler } });
    render(<App />);
    await screen.findByRole('navigation');
    expect(screen.queryByRole('button', { name: 'Open Walmart Cart' })).not.toBeInTheDocument();
    selectPage('Grocery');
    return { mock, button: await screen.findByRole('button', { name: 'Open Walmart Cart' }) };
  }

  it('previews included and skipped groceries before offering a secure Walmart link', async () => {
    const response = deferredReply();
    const { mock, button } = await openGrocery(response.handler);
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(button);
    expect(response.handler).toHaveBeenCalledTimes(1);
    expect(mock.request(walmartCartPath, 'POST')).toEqual({ body: undefined });
    response.respond([200, cart]);
    const link = await panel().findByRole('link', { name: 'Continue to Walmart' });
    expect(link).toHaveAttribute('href', cart.cart_url);
    expect(link).toHaveAttribute('target', '_blank');
    expect(link).toHaveAttribute('rel', 'noopener noreferrer');
    expect(panel().getByText('Apples · Qty 2')).toBeVisible();
    expect(panel().getByText(/No Walmart product match/)).toHaveTextContent('Carrots');
    expect(panel().getByText(/whole-number quantity from 1 to 99/)).toHaveTextContent('Spinach');
    expect(panel().getByText(/exceed Walmart’s cart limits/)).toHaveTextContent('Peaches');
  });

  it('shows skipped groceries and no link if no items could be added', async () => {
    const { button } = await openGrocery(success({ ...cart, cart_url: null, included_items: [] }));
    fireEvent.click(button);
    expect(await panel().findByRole('status')).toHaveTextContent('No grocery items could be added to a Walmart cart.');
    expect(panel().getByText('Carrots:')).toBeVisible();
    expect(panel().queryByRole('link')).not.toBeInTheDocument();
    expect(panel().queryByRole('alert')).not.toBeInTheDocument();
  });

  it.each(['edit', 'delete'])('clears the generated cart after a grocery %s', async (change) => {
    const { button } = await openGrocery(success(cart), [item(1, 'Apples')]);
    fireEvent.click(button);
    expect(await panel().findByRole('link', { name: 'Continue to Walmart' })).toBeVisible();

    if (change === 'edit') {
      fireEvent.click(row('Apples').getByRole('button', { name: 'Edit' }));
      field('Quantity', '4', row('Apples'));
      fireEvent.click(row('Apples').getByRole('button', { name: 'Save changes' }));
      expect(await row('Apples').findByText(/Qty 4/)).toBeVisible();
    } else {
      fireEvent.click(row('Apples').getByRole('button', { name: 'Delete' }));
      await waitFor(() => expect(screen.queryByRole('article', { name: 'Apples' })).not.toBeInTheDocument());
    }

    expect(panel().queryByRole('link', { name: 'Continue to Walmart' })).not.toBeInTheDocument();
    expect(panel().queryByRole('heading', { name: 'Included in the cart' })).not.toBeInTheDocument();
    expect(panel().queryByRole('heading', { name: 'Skipped — add these manually' })).not.toBeInTheDocument();
  });

  it.each(['http://www.walmart.com/cart', 'javascript:alert(1)', '/cart'])('does not render an unsafe cart link: %s', async (cart_url) => {
    const { button } = await openGrocery(success({ ...cart, cart_url }));
    fireEvent.click(button);
    expect(await panel().findByRole('alert')).toHaveTextContent('The Walmart cart link is not a valid HTTPS URL');
    expect(panel().queryByRole('link')).not.toBeInTheDocument();
  });

  it('shows a cart API error and allows retrying', async () => {
    const { button } = await openGrocery(() => [502, { detail: 'Could not prepare a cart. Try again.' }]);
    fireEvent.click(button);
    expect(await panel().findByRole('alert')).toHaveTextContent('Could not prepare a cart. Try again.');
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });

  it('shows Walmart quantities without grocery prices and resets when groceries change', async () => {
    fakeApi({
      grocery: [item(1, 'Apples', { price: '1.50' }), item(2, 'Carrots', { product_url: wholeFoodsUrl })],
      routes: { ['POST ' + walmartCartPath]: success(cart) },
    });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Shopping');
    fireEvent.click(await screen.findByRole('button', { name: 'Open Walmart Cart' }));
    const link = await panel().findByRole('link', { name: 'Continue to Walmart' });
    expect(link).toHaveAttribute('href', cart.cart_url);
    expect(panel().getByText('Apples · Qty 2')).toBeVisible();
    expect(panel().getByText(/No Walmart product match/)).toHaveTextContent('Carrots');
    click('Mark Purchased → Move to Pantry: Carrots');
    await waitFor(() => expect(link).not.toBeInTheDocument());
    expect(panel().queryByRole('status')).not.toBeInTheDocument();
  });

  it('ignores results from requests started before leaving Shopping', async () => {
    const pending = deferredReply();
    const handler = vi.fn<Handler>().mockImplementationOnce(pending.handler)
      .mockImplementationOnce(() => [503, { detail: { code: 'service_unavailable', message: 'Walmart matching is unavailable.' } }])
      .mockImplementationOnce(success({ ...cart, cart_url: 'http://www.walmart.com/cart' }));
    fakeApi({ routes: { ['POST ' + walmartCartPath]: handler } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Shopping');
    fireEvent.click(await screen.findByRole('button', { name: 'Open Walmart Cart' }));
    selectPage(/^Decisions/);
    selectPage('Shopping');
    await act(async () => pending.respond([200, cart]));
    expect(panel().queryByRole('link', { name: 'Continue to Walmart' })).not.toBeInTheDocument();
    expect(panel().queryByRole('status')).not.toBeInTheDocument();
    click('Open Walmart Cart');
    expect(await panel().findByRole('alert')).toHaveTextContent('Walmart matching is unavailable.');
    click('Open Walmart Cart');
    expect(await panel().findByRole('alert')).toHaveTextContent('The Walmart cart link is not a valid HTTPS URL');
    expect(panel().queryByRole('link', { name: 'Continue to Walmart' })).not.toBeInTheDocument();
  });
});

describe('AI / Vision Provider settings', () => {
  const credentials: SetupCredentials = { ...credentialStatus, llm_provider: '', llm_base_url: '', llm_model: '', llm_api_key: notSaved };
  const savedKey = { configured: true, hint: '••••1234' };
  const savedGemini: SetupCredentials = { ...credentials, llm_provider: 'gemini', llm_api_key: savedKey };
  const status = (state: ProviderCheck['status']) => ({
    ...setupStatus, providers: { ...setupStatus.providers, ai_vision: integrationCheck('ai_vision', state) },
  });

  async function openVision(saved = credentials, routes: Record<string, Handler> = {}) {
    const api = fakeApi({ routes: {
      'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
      'GET /sync/keep/config': success(keepConfig),
      'GET /setup/credentials': success(saved),
      'GET /setup/status': success(status(saved.llm_provider ? 'ok' : 'not_configured')),
      ...routes,
    } });
    render(<App />);
    await screen.findByRole('navigation');
    selectPage('Settings');
    const panel = within(screen.getByRole('region', { name: 'AI / Vision Provider' }));
    const select = await panel.findByLabelText('Vision provider');
    const choose = (value: string) => fireEvent.change(select, { target: { value } });
    const save = panel.getByRole('button', { name: 'Save AI settings' });
    const test = panel.getByRole('button', { name: 'Test Vision' });
    return { api, panel, select, choose, save, test };
  }

  it('lists the fallback presets first and exposes only a safe HTTPS key link', async () => {
    const { panel, choose, select } = await openVision();
    expect(select).toHaveValue('');
    expect(panel.getByText('Not configured')).toBeInTheDocument();
    expect(panel.getAllByRole('option').map((option) => option.textContent)).toEqual([
      'Google Gemini (Free)', 'Groq (Free Vision)', 'OpenRouter (Free Vision)', 'OpenAI-compatible API', 'Local Ollama (optional)', 'Off',
    ]);
    expect(panel.queryByLabelText('API key')).not.toBeInTheDocument();
    choose('gemini');
    const docs = panel.getByRole('link', { name: 'Get free API key' });
    expect(docs).toHaveAttribute('href', 'https://aistudio.google.com/apikey');
    expect(docs).toHaveAttribute('target', '_blank');
    expect(docs).toHaveAttribute('rel', 'noopener noreferrer');
    expect(panel.getByLabelText('Model (optional)')).toHaveAttribute('placeholder', 'gemini-3.5-flash-lite');
    expect(panel.queryByLabelText(/Base URL/)).not.toBeInTheDocument();
  });

  it('uses backend-provided presets without linking to an unsafe docs URL', async () => {
    const { panel } = await openVision({ ...savedGemini, ai_presets: [{
      id: 'gemini', label: 'Server Gemini', base_url: 'https://vision.example.com/v1', default_model: 'vision-model',
      requires_api_key: true, docs_url: 'javascript:void(0)',
    }] });
    expect(panel.getByRole('option', { name: 'Server Gemini' })).toBeInTheDocument();
    expect(panel.getByLabelText('Model (optional)')).toHaveAttribute('placeholder', 'vision-model');
    expect(panel.queryByRole('link', { name: 'Get free API key' })).not.toBeInTheDocument();
  });

  it('saves a hosted preset and keeps the API key write-only', async () => {
    const update = deferredReply();
    const { panel, choose, save } = await openVision(credentials, { 'PUT /setup/credentials': update.handler });
    choose('gemini');
    const key = panel.getByLabelText('API key');
    expect(key).toHaveAttribute('type', 'password');
    expect(key).toHaveAttribute('autocomplete', 'new-password');
    expect(panel.getByText(/No API key saved/)).toBeInTheDocument();
    field('API key', ' fake-test-key ', panel);
    save.focus();
    fireEvent.click(save);
    fireEvent.click(save);
    expect(update.handler).toHaveBeenCalledExactlyOnceWith({ llm_provider: 'gemini', llm_api_key: 'fake-test-key' });
    expect(save).toHaveAttribute('aria-disabled', 'true');
    expect(save).toHaveFocus();
    update.respond([200, savedGemini]);
    expect(await panel.findByText('Settings saved.')).toBeInTheDocument();
    expect(panel.getByText('Saved · ••••1234')).toBeInTheDocument();
    expect(key).toHaveValue('');
  });

  it('omits unchanged overrides and the saved key, and clears the key only on explicit request', async () => {
    const saved = { ...savedGemini, llm_base_url: 'https://generativelanguage.googleapis.com/v1beta/openai' };
    const update = vi.fn<Handler>()
      .mockImplementationOnce(success({ ...saved, llm_model: 'custom-model' }))
      .mockImplementationOnce(success({ ...saved, llm_model: 'custom-model', llm_api_key: notSaved }));
    const { panel, save } = await openVision(saved, { 'PUT /setup/credentials': update });
    fireEvent.click(save);
    expect(update).not.toHaveBeenCalled();
    field('Model (optional)', ' custom-model ', panel);
    fireEvent.click(save);
    await waitFor(() => expect(save).toHaveAttribute('aria-disabled', 'false'));
    expect(update).toHaveBeenNthCalledWith(1, { llm_model: 'custom-model' });
    fireEvent.click(panel.getByRole('button', { name: 'Clear API key' }));
    expect(await panel.findByText(/No API key saved/)).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(2, { llm_api_key: '' });
    expect(panel.queryByRole('button', { name: 'Clear API key' })).not.toBeInTheDocument();
  });

  it.each([
    ['groq', { llm_provider: 'groq' }],
    ['openrouter', { llm_provider: 'openrouter' }],
    ['ollama', { llm_provider: 'ollama', ollama_enabled: true }],
    ['', { llm_provider: '' }],
  ])('switches to provider %j without carrying old credentials forward', async (provider, expected) => {
    const saved: SetupCredentials = {
      ...savedGemini, llm_provider: 'openai_compatible', llm_model: 'old-model', llm_base_url: 'https://old.example.com/v1',
    };
    const { api, panel, choose, save } = await openVision(saved, {
      'PUT /setup/credentials': success({ ...credentials, llm_provider: provider }),
    });
    choose(provider);
    if (provider) {
      expect(panel.getByLabelText('Model (optional)')).toHaveValue('');
      expect(panel.getByLabelText('API key')).toHaveValue('');
    }
    if (provider === 'ollama') {
      expect(panel.getByLabelText('Base URL (optional)')).toHaveValue('');
      expect(panel.getByText(/not recommended on the free VM/)).toBeInTheDocument();
    } else {
      expect(panel.queryByLabelText(/Base URL/)).not.toBeInTheDocument();
    }
    fireEvent.click(save);
    expect(await panel.findByText('Settings saved.')).toBeInTheDocument();
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual(expected);
  });

  it('does not write credentials when saving unchanged enabled Ollama settings', async () => {
    const saved: SetupCredentials = { ...credentials, llm_provider: 'ollama', toggles: { ...credentials.toggles, ollama: true } };
    const { api, save, select } = await openVision(saved);
    expect(select).toHaveValue('ollama');
    fireEvent.click(save);
    expect(api.request('/setup/credentials', 'PUT')).toBeUndefined();
  });

  it('requires an HTTPS OpenAI-compatible base URL without requiring a key', async () => {
    const { api, panel, choose, save } = await openVision(credentials, { 'PUT /setup/credentials': success(credentials) });
    choose('openai_compatible');
    fireEvent.click(save);
    expect(panel.getByRole('alert')).toHaveTextContent('Enter the API base URL');
    for (const invalid of ['http://vision.example.com/v1', 'ftp://vision.example.com', 'https://user@vision.example.com/v1', 'https://vision.example.com/v1?x=y']) {
      field('Base URL (required)', invalid, panel);
      fireEvent.click(save);
      expect(panel.getByRole('alert')).toHaveTextContent('Enter an HTTPS API base URL');
      expect(api.request('/setup/credentials', 'PUT')).toBeUndefined();
    }
    field('Base URL (required)', 'https://vision.example.com/v1', panel);
    fireEvent.click(save);
    expect(await panel.findByText('Settings saved.')).toBeInTheDocument();
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual({
      llm_provider: 'openai_compatible', llm_base_url: 'https://vision.example.com/v1',
    });
  });

  it('accepts an HTTP base URL for local Ollama', async () => {
    const url = 'http://localhost:11434';
    const saved: SetupCredentials = {
      ...credentials, llm_provider: 'ollama', llm_base_url: url, toggles: { ...credentials.toggles, ollama: true },
    };
    const { api, panel, choose, save } = await openVision(credentials, { 'PUT /setup/credentials': success(saved) });
    choose('ollama');
    field('Base URL (optional)', url, panel);
    fireEvent.click(save);
    expect(await panel.findByText('Settings saved.')).toBeInTheDocument();
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual({
      llm_provider: 'ollama', ollama_enabled: true, llm_base_url: url,
    });
  });

  it.each([
    ['openai_compatible', 'Base URL (required)'],
    ['ollama', 'Base URL (optional)'],
  ] as const)('warns that changing the %s URL without a new key clears the saved key', async (provider, label) => {
    const saved: SetupCredentials = {
      ...savedGemini, llm_provider: provider, llm_base_url: 'https://vision.example.com/v1',
      toggles: { ...credentials.toggles, ollama: provider === 'ollama' },
    };
    const newUrl = 'https://new.example.com/v1';
    const { api, panel, save } = await openVision(saved, {
      'PUT /setup/credentials': success({ ...saved, llm_base_url: newUrl, llm_api_key: notSaved }),
    });
    const warning = /Changing the Base URL clears the saved API key/;
    expect(panel.queryByText(warning)).not.toBeInTheDocument();
    field(label, 'https://vision.example.com/v1/', panel);
    expect(panel.queryByText(warning)).not.toBeInTheDocument();
    field(label, newUrl, panel);
    expect(panel.getByText(warning)).toHaveAttribute('role', 'status');
    field('API key', 'fake-new-key', panel);
    expect(panel.queryByText(warning)).not.toBeInTheDocument();
    field('API key', '', panel);
    expect(panel.getByText(warning)).toBeInTheDocument();
    fireEvent.click(save);
    expect(await panel.findByText('No API key saved')).toBeInTheDocument();
    expect(panel.queryByText(warning)).not.toBeInTheDocument();
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual({ llm_base_url: newUrl });
  });

  it('tests saved settings, reports latency and handles an unsuccessful probe result', async () => {
    const probe = deferredReply();
    const request = vi.fn<Handler>().mockImplementationOnce(probe.handler)
      .mockImplementationOnce(success({ ...integrationCheck('ai_vision', 'error', 55), message: 'Provider rejected the API key.' }))
      .mockImplementationOnce(success({ ...integrationCheck('ai_vision', 'not_configured'), message: 'Provider is not configured.' }));
    const { panel, choose, test } = await openVision(savedGemini, { 'POST /setup/test/ai_vision': request });
    expect(panel.getByText('Configured')).toBeInTheDocument();
    test.focus();
    fireEvent.click(test);
    fireEvent.click(test);
    expect(request).toHaveBeenCalledTimes(1);
    expect(test).toHaveAttribute('aria-disabled', 'true');
    expect(test).toHaveFocus();
    probe.respond([200, { ...integrationCheck('ai_vision', 'ok', 28), message: 'Vision provider responded.' }]);
    expect(await panel.findByText('Vision provider responded.')).toHaveAttribute('role', 'status');
    expect(panel.getByText('Connected')).toBeInTheDocument();
    expect(panel.getByText('28 ms')).toBeInTheDocument();
    choose('groq');
    expect(panel.getByText('Configured')).toBeInTheDocument();
    expect(panel.queryByText('Vision provider responded.')).not.toBeInTheDocument();
    expect(panel.queryByText('28 ms')).not.toBeInTheDocument();
    fireEvent.click(test);
    expect(await panel.findByRole('alert')).toHaveTextContent('Provider rejected the API key.');
    expect(panel.getByText('Needs attention')).toBeInTheDocument();
    expect(panel.getByText('55 ms')).toBeInTheDocument();
    fireEvent.click(test);
    await waitFor(() => expect(panel.getByRole('alert')).toHaveTextContent('Provider is not configured.'));
    expect(panel.getByText('Not configured')).toBeInTheDocument();
    expect(panel.queryByText('55 ms')).not.toBeInTheDocument();
  });

  it.each([401, 403, 409, 422, 502, 503])('surfaces backend HTTP %s detail for both save and test', async (code) => {
    const details = (operation: string): Handler => () => [code, { detail: operation + ' needs attention.' }];
    const { panel, save, test, choose } = await openVision(credentials, {
      'PUT /setup/credentials': details('Save'), 'POST /setup/test/ai_vision': details('Test'),
    });
    choose('gemini');
    fireEvent.click(save);
    expect(await panel.findByText('Save needs attention.')).toHaveAttribute('role', 'alert');
    fireEvent.click(test);
    expect(await panel.findByText('Test needs attention.')).toHaveAttribute('role', 'alert');
  });

  it('does not refresh setup after a pending AI save finishes on another page', async () => {
    const update = deferredReply();
    const fetchStatus = vi.fn(success(status('not_configured')));
    const { choose, save } = await openVision(credentials, {
      'GET /setup/status': fetchStatus, 'PUT /setup/credentials': update.handler,
    });
    choose('gemini');
    fireEvent.click(save);
    selectPage('Grocery');
    await act(async () => update.respond([200, savedGemini]));
    expect(fetchStatus).toHaveBeenCalledTimes(1);
  });
});

describe('settings', () => {
  const withWholeFoods = { ...runtimeConfig, features: { ...runtimeConfig.features, whole_foods: false } };
  const wholeFoodsStatus = { ...setupStatus, providers: { ...setupStatus.providers, whole_foods: integrationCheck('whole_foods', 'not_configured') } };
  const wholeFoodsCredentials = { ...credentialStatus, whole_foods_store_id: '', toggles: { ...credentialStatus.toggles, whole_foods: false } };

  async function openWholeFoods(routes: Record<string, Handler> = {}) {
    const { api } = await openChecklist({
      'GET /config': success(withWholeFoods),
      'GET /setup/status': success(wholeFoodsStatus),
      'GET /setup/credentials': success(wholeFoodsCredentials),
      ...routes,
    });
    const panel = await screen.findByRole('article', { name: 'Whole Foods' });
    return { api, panel: within(panel), providers: within(screen.getByRole('region', { name: 'Grocery Providers' })) };
  }

  it('offers Whole Foods even when the backend reports it is not configured, and saves it as the default', async () => {
    const { api, panel, providers } = await openWholeFoods({ 'PUT /settings/grocery-provider': (body) => [200, body] });
    expect(await panel.findByText('Not configured')).toBeInTheDocument();
    fireEvent.change(await providers.findByLabelText('Default store'), { target: { value: 'whole_foods' } });
    fireEvent.click(providers.getByRole('button', { name: 'Save store' }));
    expect(await screen.findByText('Default store set to Whole Foods.')).toBeInTheDocument();
    expect(api.request('/settings/grocery-provider', 'PUT')?.body).toEqual({ provider: 'whole_foods' });
    expect(api.request('/config', 'GET')).toBeDefined();
  });

  it('validates, saves, enables and clears Whole Foods settings', async () => {
    let saved = wholeFoodsCredentials;
    const update = vi.fn<Handler>((body) => {
      const changes = body as { whole_foods_store_id?: string; whole_foods_enabled?: boolean };
      saved = { ...saved, whole_foods_store_id: changes.whole_foods_store_id ?? saved.whole_foods_store_id,
        toggles: { ...saved.toggles, whole_foods: changes.whole_foods_enabled ?? saved.toggles.whole_foods } };
      return [200, saved];
    });
    const { panel } = await openWholeFoods({ 'PUT /setup/credentials': update });
    const storeId = await panel.findByLabelText('Whole Foods Store ID', { exact: true });
    const save = panel.getByRole('button', { name: 'Save ID — Whole Foods' });
    const clear = panel.getByRole('button', { name: 'Clear ID — Whole Foods' });
    expect(clear).toHaveAttribute('aria-disabled', 'true');
    for (const value of ['000', '1234abc', '12345678901']) {
      fireEvent.change(storeId, { target: { value } });
      fireEvent.click(save);
      expect(panel.getByRole('alert')).toHaveTextContent('1–10 digits and at least one nonzero digit');
      expect(storeId).toHaveAttribute('aria-invalid', 'true');
    }
    expect(update).not.toHaveBeenCalled();
    fireEvent.change(storeId, { target: { value: '0000001234' } });
    fireEvent.click(save);
    await waitFor(() => expect(save).toHaveAttribute('aria-disabled', 'false'));
    expect(await panel.findByText('Settings saved.')).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(1, { whole_foods_store_id: '0000001234' });
    const enabled = panel.getByRole('switch', { name: 'Whole Foods enabled' });
    fireEvent.click(enabled);
    await waitFor(() => expect(enabled).toHaveAttribute('aria-disabled', 'false'));
    expect(enabled).toBeChecked();
    expect(update).toHaveBeenNthCalledWith(2, { whole_foods_enabled: true });
    fireEvent.click(clear);
    await waitFor(() => expect(storeId).toHaveValue(''));
    expect(update).toHaveBeenNthCalledWith(3, { whole_foods_store_id: '' });
    expect(clear).toHaveAttribute('aria-disabled', 'true');
  });

  it('keeps Test Connection focusable during the probe and shows its result', async () => {
    const probe = deferredReply();
    const { api, panel } = await openWholeFoods({ 'POST /setup/test/whole_foods': probe.handler });
    const test = panel.getByRole('button', { name: 'Test Connection — Whole Foods' });
    test.focus();
    fireEvent.click(test);
    expect(test).toHaveFocus();
    expect(test).toBeEnabled();
    expect(test).toHaveAttribute('aria-disabled', 'true');
    fireEvent.click(test);
    expect(probe.handler).toHaveBeenCalledTimes(1);
    probe.respond([200, { ...integrationCheck('whole_foods', 'ok', 27), message: 'Provider check succeeded.' }]);
    expect(await panel.findByText('Connected')).toBeInTheDocument();
    expect(panel.getByText('27 ms')).toBeInTheDocument();
    expect(api.request('/setup/test/whole_foods', 'POST')).toEqual({ body: undefined });
    expect(test).toHaveAttribute('aria-disabled', 'false');
  });

  it('displays a failed Whole Foods probe returned with HTTP 200', async () => {
    const { panel } = await openWholeFoods({ 'POST /setup/test/whole_foods': success({
      ...integrationCheck('whole_foods', 'error', 20), message: 'Whole Foods returned no products. Check the store ID.',
    }) });
    fireEvent.click(panel.getByRole('button', { name: 'Test Connection — Whole Foods' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('Whole Foods returned no products. Check the store ID.');
    expect(panel.getByText('Needs attention')).toBeInTheDocument();
  });

  it.each([
    [401, 'Sign in to change the store.', 'Sign in to change the store.'],
    [403, 'Only an installation administrator can change this.', 'Only an installation administrator can change this.'],
    [409, 'Store settings changed elsewhere.', 'Store settings changed elsewhere.'],
    [422, [{ loc: ['body', 'whole_foods_store_id'], msg: 'Use a valid store.' }], 'whole_foods_store_id: Use a valid store.'],
    [502, 'The catalog gateway failed.', 'The catalog gateway failed.'],
    [503, 'The catalog is temporarily unavailable.', 'The catalog is temporarily unavailable.'],
  ] as const)('surfaces the backend detail on a Whole Foods settings HTTP %s', async (status, detail, message) => {
    const fail: Handler = () => [status, { detail }];
    const { panel, providers } = await openWholeFoods({
      'PUT /setup/credentials': fail, 'POST /setup/test/whole_foods': fail, 'PUT /settings/grocery-provider': fail,
    });
    fireEvent.change(await panel.findByLabelText('Whole Foods Store ID', { exact: true }), { target: { value: '123' } });
    fireEvent.click(panel.getByRole('button', { name: 'Save ID — Whole Foods' }));
    expect(await panel.findByRole('alert')).toHaveTextContent(message);
    const test = panel.getByRole('button', { name: 'Test Connection — Whole Foods' });
    fireEvent.click(test);
    await waitFor(() => expect(panel.getAllByRole('alert')).toHaveLength(2));
    expect(panel.getAllByRole('alert')[1]).toHaveTextContent(message);
    fireEvent.change(await providers.findByLabelText('Default store'), { target: { value: 'whole_foods' } });
    fireEvent.click(providers.getByRole('button', { name: 'Save store' }));
    await waitFor(() => expect(providers.getAllByRole('alert')).toHaveLength(3));
    expect(providers.getAllByRole('alert')[0]).toHaveTextContent(message);
  });

  it('changes the provider, configures Keep lists, and shows the sync result', async () => {
    const keep = { ...keepConfig, configured: true };
    const api = fakeApi({ routes: {
      'GET /setup/status': success({ ...setupStatus, providers: { ...setupStatus.providers, keep: integrationCheck('keep', 'ok', 17) } }),
      'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
      'PUT /settings/grocery-provider': (body) => [200, body],
      'GET /sync/keep/config': success(keep),
      'PUT /sync/keep/config': (lists) => [200, { ...keep, lists }],
      'POST /sync/keep/run': success({ status: 'not_configured', message: 'Keep is not configured.' }),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Settings');
    await screen.findByLabelText('Default store');
    field('Default store', 'kroger');
    click('Save store');
    expect(await screen.findByText('Default store set to Kroger.')).toBeInTheDocument();
    field('Pantry list title', 'My Pantry');
    click('Save list titles');
    expect(await screen.findByText('Google Keep list titles saved.')).toBeInTheDocument();
    expect(api.request('/sync/keep/config', 'PUT')?.body).toEqual({ pantry: 'My Pantry', grocery: 'Grocery List', mains: 'MealPlannerMains' });
    click('Sync now — Google Keep');
    expect(await screen.findByText('No lists were synced. Keep sync is not enabled on the server for this account.')).toBeInTheDocument();
    expect(api.request('/sync/keep/run', 'POST')).toEqual({ body: undefined });
    expect(row('Google Keep').getByText('Connected')).toBeInTheDocument();
    expect(row('Google Keep').getByRole('button', { name: 'Sync now — Google Keep' })).toBeDisabled();
  });

  async function openChecklist(routes: Record<string, Handler>) {
    const api = fakeApi({ routes: {
      'GET /setup/status': success(setupStatus),
      'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
      'GET /sync/keep/config': success(keepConfig),
      ...routes,
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Cart Decisions' });
    selectPage('Settings');
    return { api, checklist: within(screen.getByRole('region', { name: 'Setup Checklist' })) };
  }

  describe('Azure Standard order sync', () => {
    const panel = () => within(screen.getByRole('region', { name: 'Azure Standard' }));
    const loginName = 'Sign in to Azure Standard';
    const syncName = 'Sync Orders Now — Azure Standard';
    const disconnectName = 'Disconnect Azure Standard';
    const statusRoute = 'GET ' + azureStatusPath;
    const loginRoute = 'POST ' + azureBase + '/login';
    const syncRoute = 'POST ' + azureBase + '/orders/sync';

    async function fillLogin() {
      const button = await panel().findByRole('button', { name: loginName });
      field('Username', ' buyer@example.com ', panel());
      field('Password', ' test-password ', panel());
      return button;
    }

    function expectLoading(button: HTMLElement) {
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).toBeEnabled();
      expect(button).toHaveFocus();
    }

    it('shows checked catalog reachability separately from the signed-in account', async () => {
      const { api } = await openChecklist({
        [statusRoute]: success({ ...azureDisconnected, catalog_status: 'reachable', account_status: 'not_signed_in' }),
      });
      expect(await panel().findByText('Public catalog: Reachable')).toBeVisible();
      expect(panel().getByText('Azure Standard account: Not signed in (catalog only)')).toBeVisible();
      expect(api.request(azureStatusPath, 'GET')).toBeDefined();
    });

    it('distinguishes a reachable catalog from an expired account after the checklist test', async () => {
      const accountMessage = 'Your Azure Standard session expired. Sign in again in Settings → Azure Standard.';
      const status = vi.fn<Handler>()
        .mockReturnValueOnce([200, { ...azureConnected, catalog_status: 'reachable', account_status: 'signed_in' }])
        .mockReturnValue([200, { ...azureDisconnected, catalog_status: 'reachable', account_status: 'session_expired', session_expired: true }]);
      const { api, checklist } = await openChecklist({
        [statusRoute]: status,
        'POST /setup/test/azure_standard': success({
          ...integrationCheck('azure_standard', 'ok', 30), message: 'Azure Standard public catalog responded.',
          account_status: 'session_expired', account_message: accountMessage,
        }),
      });
      expect(await panel().findByText('Azure Standard account: Signed in')).toBeVisible();
      const azure = within(await checklist.findByRole('article', { name: 'Azure Standard' }));
      fireEvent.click(azure.getByRole('button', { name: 'Test connection' }));
      expect(await azure.findByText('Catalog reachable')).toBeVisible();
      expect(azure.getByText('Azure Standard account (last live check): Session expired')).toBeVisible();
      expect(azure.getByText(accountMessage)).toBeVisible();
      expect(await panel().findByRole('button', { name: loginName })).toBeVisible();
      expect(panel().getByText('Azure Standard account: Session expired')).toBeVisible();
      expect(api.request('/setup/test/azure_standard', 'POST')).toBeDefined();
    });

    it.each(['login', 'disconnect'])('ignores a status GET started before Azure Standard %s', async (action) => {
      const stale = deferredReply();
      const initial = action === 'login' ? azureDisconnected : azureConnected;
      const intended = action === 'login' ? azureConnected : azureDisconnected;
      const status = vi.fn<Handler>().mockImplementationOnce(success(initial))
        .mockImplementationOnce(stale.handler).mockImplementation(success(intended));
      const { checklist } = await openChecklist({
        [statusRoute]: status,
        [loginRoute]: success(azureConnected),
        ['DELETE ' + azureBase + '/connection']: () => [204],
        'POST /setup/test/azure_standard': success(integrationCheck('azure_standard', 'ok', 30)),
      });
      const button = action === 'login' ? await fillLogin() : await panel().findByRole('button', { name: disconnectName });
      const azure = within(await checklist.findByRole('article', { name: 'Azure Standard' }));
      fireEvent.click(azure.getByRole('button', { name: 'Test connection' }));
      await waitFor(() => expect(stale.handler).toHaveBeenCalledTimes(1));
      fireEvent.click(button);
      const expectedButton = action === 'login' ? syncName : loginName;
      expect(await panel().findByRole('button', { name: expectedButton })).toBeVisible();

      await act(async () => stale.respond([200, initial]));
      expect(panel().getByRole('button', { name: expectedButton })).toBeVisible();
      expect(panel().getByText('Azure Standard account: ' + (action === 'login' ? 'Signed in' : 'Not signed in'))).toBeVisible();
    });

    it('keeps the checklist account current after signing in and disconnecting', async () => {
      const stale = deferredReply();
      const priorMessage = 'No account was signed in during the probe.';
      const catalog = integrationCheck('azure_standard', 'ok', 30);
      const signedOutCheck = { ...catalog, account_status: 'not_signed_in', account_message: priorMessage };
      const probe = vi.fn<Handler>().mockImplementationOnce(success(signedOutCheck))
        .mockImplementationOnce(stale.handler).mockImplementation(success({
          ...catalog, account_status: 'signed_in', account_message: 'Account verified.',
        }));
      let serverStatus: typeof azureDisconnected | typeof azureConnected = azureDisconnected;
      const { checklist } = await openChecklist({
        [statusRoute]: () => [200, serverStatus],
        [loginRoute]: () => {
          serverStatus = azureConnected;
          return [200, serverStatus];
        },
        ['DELETE ' + azureBase + '/connection']: () => {
          serverStatus = azureDisconnected;
          return [204];
        },
        'POST /setup/test/azure_standard': probe,
      });
      const signIn = await fillLogin();
      const azure = within(await checklist.findByRole('article', { name: 'Azure Standard' }));
      const testConnection = azure.getByRole('button', { name: 'Test connection' });
      fireEvent.click(testConnection);
      expect(await azure.findByText(priorMessage)).toBeVisible();
      await waitFor(() => expect(testConnection).toBeEnabled());
      fireEvent.click(testConnection);
      expect(stale.handler).toHaveBeenCalledTimes(1);
      fireEvent.click(signIn);
      expect(await azure.findByText('Azure Standard account: Signed in')).toBeVisible();
      expect(azure.queryByText(priorMessage)).not.toBeInTheDocument();
      await act(async () => stale.respond([200, signedOutCheck]));
      expect(azure.getByText('Azure Standard account: Signed in')).toBeVisible();
      expect(azure.queryByText(priorMessage)).not.toBeInTheDocument();

      await waitFor(() => expect(testConnection).toBeEnabled());
      fireEvent.click(testConnection);
      expect(await azure.findByText('Azure Standard account (last live check): Signed in')).toBeVisible();
      fireEvent.click(panel().getByRole('button', { name: disconnectName }));
      expect(await azure.findByText('Azure Standard account: Not signed in')).toBeVisible();
      expect(azure.queryByText('Account verified.')).not.toBeInTheDocument();
      expect(azure.getByText('Catalog reachable')).toBeVisible();
    });

    it('starts disconnected and clears the password immediately on submit, then renders the returned connection', async () => {
      const login = deferredReply();
      const { api } = await openChecklist({ [loginRoute]: login.handler });
      const button = await fillLogin();
      const password = panel().getByLabelText('Password');
      expect(panel().getByText('Azure Standard is not connected.')).toBeInTheDocument();
      expect(password).toHaveAccessibleDescription(/only used to establish a session and is never stored/);
      button.focus();
      fireEvent.click(button);
      expect(password).toHaveValue('');
      expectLoading(button);
      fireEvent.submit(button.closest('form')!);
      expect(login.handler).toHaveBeenCalledTimes(1);
      expect(api.request(azureBase + '/login', 'POST')?.body).toEqual({
        username: 'buyer@example.com', password: ' test-password ',
      });
      login.respond([200, azureConnected]);
      expect(await panel().findByText(/Account: ••••.com/)).toBeInTheDocument();
      expect(panel().getByText(/Last synced:/).querySelector('time')).toHaveAttribute('datetime', azureSyncedAt);
      expect(panel().getByText('Imported orders: 2 · Imported items: 4')).toBeInTheDocument();
      expect(panel().queryByLabelText('Password')).not.toBeInTheDocument();
      expect(panel().getByRole('button', { name: syncName })).toHaveFocus();
    });

    it('shows the sign-in form and expired-session banner when status reports expiry', async () => {
      await openChecklist({ [statusRoute]: success({ ...azureConnected, connected: false, session_expired: true }) });
      expect(await panel().findByText(/Session expired. Sign in again/)).toBeInTheDocument();
      expect(panel().getByLabelText('Password')).toHaveValue('');
      expect(panel().getByRole('button', { name: loginName })).toBeInTheDocument();
      expect(panel().queryByRole('button', { name: syncName })).not.toBeInTheDocument();
    });

    it('reports sync results and refreshes the counts and pantry', async () => {
      let synced = false;
      const sync = deferredReply();
      const { api } = await openChecklist({
        [statusRoute]: () => [200, synced ? azureConnected : { ...azureDisconnected, connected: true }],
        [syncRoute]: sync.handler,
        'GET /pantry': () => [200, synced ? [item(24, 'From Azure Standard')] : []],
      });
      const button = await panel().findByRole('button', { name: syncName });
      expect(panel().getByText('Last synced: Not yet synced')).toBeInTheDocument();
      button.focus();
      fireEvent.click(button);
      expectLoading(button);
      fireEvent.click(button);
      fireEvent.click(panel().getByRole('button', { name: disconnectName }));
      expect(sync.handler).toHaveBeenCalledTimes(1);
      expect(api.request(azureBase + '/connection', 'DELETE')).toBeUndefined();
      synced = true;
      sync.respond([200, azureSyncResult]);
      const result = await panel().findByText(azureSyncResult.message, { exact: false });
      expect(result).toHaveTextContent('Pantry items created: 3 · Pantry items updated: 1');
      expect(await panel().findByText('Imported orders: 2 · Imported items: 4')).toBeInTheDocument();
      await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'));
      expect(button).toHaveFocus();
      selectPage('Pantry');
      expect(await screen.findByRole('article', { name: 'From Azure Standard' })).toBeInTheDocument();
    });

    it('refreshes the pantry when an Azure Standard import finishes after leaving Settings', async () => {
      const sync = deferredReply();
      const status = vi.fn(success(azureConnected));
      let imported = false;
      await openChecklist({
        [statusRoute]: status,
        [syncRoute]: sync.handler,
        'GET /pantry': () => [200, imported ? [item(24, 'Imported after leaving Settings')] : []],
      });
      fireEvent.click(await panel().findByRole('button', { name: syncName }));
      expect(sync.handler).toHaveBeenCalledTimes(1);
      selectPage('Pantry');
      expect(screen.queryByRole('region', { name: 'Azure Standard' })).not.toBeInTheDocument();
      expect(screen.queryByRole('article', { name: 'Imported after leaving Settings' })).not.toBeInTheDocument();

      imported = true;
      sync.respond([200, azureSyncResult]);
      expect(await screen.findByRole('article', { name: 'Imported after leaving Settings' })).toBeVisible();
      expect(status).toHaveBeenCalledTimes(1);
    });

    it('reports a successful sync with no new items', async () => {
      const message = 'Checked 2 Azure Standard orders; no new items to import.';
      await openChecklist({
        [statusRoute]: success(azureConnected),
        [syncRoute]: success({ ...azureSyncResult, message, items_imported: 0, pantry_items_created: 0, pantry_items_updated: 0 }),
      });
      fireEvent.click(await panel().findByRole('button', { name: syncName }));
      expect(await panel().findByText(message, { exact: false }))
        .toHaveTextContent('Pantry items created: 0 · Pantry items updated: 0');
    });

    it.each([
      ['expired', 'Your Azure Standard session expired. Sign in again in Settings.', { ...azureDisconnected, session_expired: true }],
      ['disconnected', 'Connect Azure Standard in Settings before syncing orders.', azureDisconnected],
      ['concurrent', 'An Azure Standard order sync is already running. Try again shortly.', azureConnected],
    ])('rechecks status after a %s sync conflict without signing out of PantryDB', async (kind, detail, status) => {
      const check = vi.fn().mockReturnValueOnce([200, azureConnected]).mockReturnValueOnce([200, status]);
      const { api } = await openChecklist({ [statusRoute]: check, [syncRoute]: () => [409, { detail }] });
      const button = await panel().findByRole('button', { name: syncName });
      button.focus();
      fireEvent.click(button);
      expect(await panel().findByRole('alert')).toHaveTextContent(detail);
      await waitFor(() => expect(check).toHaveBeenCalledTimes(2));
      if (kind === 'concurrent') {
        await waitFor(() => expect(button).toHaveAttribute('aria-disabled', 'false'));
        expect(button).toHaveFocus();
        expect(panel().queryByRole('button', { name: loginName })).not.toBeInTheDocument();
      } else {
        expect(await panel().findByRole('button', { name: loginName })).toBeInTheDocument();
        expect(panel().getByLabelText('Username')).toHaveFocus();
        expect(panel().queryByRole('button', { name: syncName })).not.toBeInTheDocument();
      }
      if (kind === 'expired') expect(panel().getByText(/Session expired. Sign in again/)).toBeInTheDocument();
      else expect(panel().queryByText(/Session expired. Sign in again/)).not.toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Sign out' })).toBeInTheDocument();
      expect(api.request('/auth/logout', 'POST')).toBeUndefined();
    });

    it('disconnects on 204 and reloads status', async () => {
      const disconnect = deferredReply();
      const check = vi.fn()
        .mockReturnValueOnce([200, azureConnected])
        .mockReturnValueOnce([200, { ...azureDisconnected, imported_orders_count: 2, imported_lines_count: 4 }]);
      await openChecklist({ [statusRoute]: check, ['DELETE ' + azureBase + '/connection']: disconnect.handler });
      const button = await panel().findByRole('button', { name: disconnectName });
      button.focus();
      fireEvent.click(button);
      expectLoading(button);
      fireEvent.click(button);
      expect(disconnect.handler).toHaveBeenCalledTimes(1);
      disconnect.respond([204]);
      expect(await panel().findByText('Azure Standard disconnected.')).toBeInTheDocument();
      expect(panel().getByRole('button', { name: loginName })).toBeInTheDocument();
      expect(panel().getByLabelText('Username')).toHaveFocus();
      expect(check).toHaveBeenCalledTimes(2);
    });

    it.each([
      [400, 'Azure Standard rejected those credentials.', 'Azure Standard rejected those credentials.'],
      [422, [{ loc: ['body', 'username'], msg: 'String should have at least 1 character', type: 'string_too_short' }],
        'username: String should have at least 1 character'],
      [502, 'Could not reach Azure Standard to sign in. Try again later.', 'Could not reach Azure Standard to sign in. Try again later.'],
    ])('shows the login detail for HTTP %s and leaves the password empty', async (status, detail, message) => {
      await openChecklist({ [loginRoute]: () => [Number(status), { detail }] });
      const button = await fillLogin();
      fireEvent.click(button);
      expect(await panel().findByRole('alert')).toHaveTextContent(String(message));
      expect(panel().getByLabelText('Password')).toHaveValue('');
      expect(button).toHaveAttribute('aria-disabled', 'false');
    });

    it('shows a sync upstream error without disconnecting', async () => {
      const detail = 'Could not load Azure Standard order history. Try again later.';
      await openChecklist({ [statusRoute]: success(azureConnected), [syncRoute]: () => [502, { detail }] });
      const button = await panel().findByRole('button', { name: syncName });
      fireEvent.click(button);
      expect(await panel().findByRole('alert')).toHaveTextContent(detail);
      expect(button).toHaveAttribute('aria-disabled', 'false');
      expect(panel().queryByRole('button', { name: loginName })).not.toBeInTheDocument();
    });

    it('can retry loading status after an error', async () => {
      const check = vi.fn()
        .mockReturnValueOnce([502, { detail: 'Could not load Azure Standard status.' }])
        .mockReturnValueOnce([200, azureDisconnected]);
      await openChecklist({ [statusRoute]: check });
      expect(await panel().findByRole('alert')).toHaveTextContent('Could not load Azure Standard status.');
      const button = panel().getByRole('button', { name: 'Retry Azure Standard status' });
      button.focus();
      fireEvent.click(button);
      expect(await panel().findByRole('button', { name: loginName })).toBeInTheDocument();
      expect(panel().getByLabelText('Username')).toHaveFocus();
      expect(panel().queryByRole('alert')).not.toBeInTheDocument();
    });

    it('does not steal focus on initial load or when the user moves away during an action', async () => {
      const status = deferredReply();
      const login = deferredReply();
      await openChecklist({ [statusRoute]: status.handler, [loginRoute]: login.handler });
      const signOut = screen.getByRole('button', { name: 'Sign out' });
      signOut.focus();
      status.respond([200, azureDisconnected]);
      const button = await fillLogin();
      expect(signOut).toHaveFocus();
      button.focus();
      fireEvent.click(button);
      signOut.focus();
      login.respond([200, azureConnected]);
      await panel().findByRole('button', { name: syncName });
      expect(signOut).toHaveFocus();
    });
  });

  const connectedTasks = { ...tasksConfig, configured: true, connected: true };
  const tasksList = { id: 'household-list', title: 'Household groceries' };
  const tasksPanel = () => within(screen.getByRole('region', { name: 'Google Tasks' }));

  describe('Google Keep to Google Tasks transfer', () => {
    const path = '/sync/tasks/import-keep';
    const buttonName = 'Transfer Keep list to Tasks';
    const regionName = 'Transfer from Google Keep';
    const titleLabel = 'Keep checklist title (optional)';
    const removeLabel = 'Remove transferred items from Google Keep';
    const notFound = 'Google Keep checklist not found.';
    const reviewChecklist = 'Review the checklist in Google Keep before retrying the transfer to the same Google Tasks list.';
    const selectedTasks = { ...connectedTasks, tasklist_id: tasksList.id, tasklist_title: tasksList.title };
    const configuredKeep = { ...keepConfig, configured: true, lists: { ...keepConfig.lists, grocery: 'Weekly list' } };
    const result: GoogleTasksImportKeepResult = {
      status: 'transferred', message: 'Google Keep import completed.', keep_list_title: 'Weekly list',
      tasklist_id: tasksList.id, tasklist_title: tasksList.title, transferred: ['Oats', 'Apples'],
      skipped: ['Milk'], removed_from_keep: true,
    };

    async function openTransfer(handler: Handler, routes: Record<string, Handler> = {}) {
      const { api } = await openChecklist({
        'GET /sync/tasks/config': success(selectedTasks),
        'GET /sync/keep/config': success(configuredKeep),
        ['POST ' + path]: handler,
        ...routes,
      });
      const transfer = within(await tasksPanel().findByRole('region', { name: regionName }));
      const button = transfer.getByRole('button', { name: buttonName });
      return { api, transfer, button };
    }

    it('requires a selected Tasks list and gives a setup hint when Keep is not configured', async () => {
      await openChecklist({
        'GET /sync/tasks/config': success(connectedTasks),
        'GET /sync/keep/config': success(configuredKeep),
      });
      await tasksPanel().findByText('Google Tasks is connected.');
      expect(tasksPanel().queryByRole('region', { name: regionName })).not.toBeInTheDocument();
      cleanup();

      await openChecklist({ 'GET /sync/tasks/config': success(selectedTasks) });
      const transfer = within(await tasksPanel().findByRole('region', { name: regionName }));
      expect(transfer.getByText('Configure Google Keep in the Setup Checklist below before transferring.')).toBeInTheDocument();
      expect(transfer.queryByRole('button', { name: buttonName })).not.toBeInTheDocument();
    });

    it('uses the configured Keep list by default, reports new and existing tasks, and prevents repeat submissions', async () => {
      const pending = deferredReply();
      const { api, transfer, button } = await openTransfer(pending.handler);
      expect(transfer.getByRole('textbox', { name: titleLabel })).toHaveAttribute('placeholder', 'Weekly list');
      expect(transfer.getByRole('checkbox', { name: removeLabel })).toBeChecked();
      button.focus();
      fireEvent.click(button);
      expect(button).toHaveFocus();
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).not.toBeDisabled();
      expect(button).toHaveAccessibleName('Transferring from Keep…');
      expect(transfer.getByRole('status')).toHaveTextContent('Transferring items from Google Keep to Google Tasks…');
      fireEvent.click(button);
      expect(pending.handler).toHaveBeenCalledTimes(1);
      expect(api.request(path, 'POST')?.body).toEqual({ remove_from_keep: true });
      pending.respond([200, result]);
      expect(await transfer.findByText(result.message)).toHaveAttribute('role', 'status');
      expect(transfer.getByText('Transferred (2): Oats, Apples')).toBeInTheDocument();
      expect(transfer.getByText('Already in Tasks (1): Milk')).toBeInTheDocument();
      expect(transfer.queryByText(/remain in Google Keep/)).not.toBeInTheDocument();
    });

    it('trims a custom Keep title, supports copying only, and clears feedback on a new transfer', async () => {
      const next = deferredReply();
      const handler = vi.fn<Handler>()
        .mockReturnValueOnce([200, { ...result, removed_from_keep: false }])
        .mockImplementationOnce(next.handler);
      const { api, transfer, button } = await openTransfer(handler);
      field(titleLabel, '  Weekend groceries  ', transfer);
      fireEvent.click(transfer.getByRole('checkbox', { name: removeLabel }));
      fireEvent.click(button);
      expect(api.request(path, 'POST')?.body).toEqual({ keep_list_title: 'Weekend groceries', remove_from_keep: false });
      expect(await transfer.findByText(/remain in Google Keep/)).toBeInTheDocument();
      expect(transfer.queryByText(reviewChecklist, { exact: false })).not.toBeInTheDocument();
      fireEvent.click(button);
      expect(transfer.queryByText(result.message)).not.toBeInTheDocument();
      expect(transfer.getByRole('status')).toHaveTextContent('Transferring items from Google Keep to Google Tasks…');
      const emptyMessage = 'No unchecked items to import from Google Keep.';
      next.respond([200, { ...result, message: emptyMessage, transferred: [], skipped: [], removed_from_keep: false }]);
      expect(await transfer.findByText(emptyMessage)).toHaveAttribute('role', 'status');
      expect(transfer.queryByText(/Transferred \(|Already in Tasks \(|remain in Google Keep/)).not.toBeInTheDocument();
    });

    it('surfaces the backend retry message when Keep removal is incomplete', async () => {
      const message = 'Items are in Google Tasks. Retry the import to remove them from Google Keep.';
      const { transfer, button } = await openTransfer(success({ ...result, message, removed_from_keep: false }));
      fireEvent.click(button);
      expect(await transfer.findByText(message)).toHaveAttribute('role', 'status');
      expect(transfer.getByText(/remain in Google Keep/)).toBeInTheDocument();
      expect(transfer.getByText(reviewChecklist, { exact: false })).toBeInTheDocument();
    });

    it('shows not configured as an alert', async () => {
      const message = 'Google Keep is not configured for this account.';
      const { transfer, button } = await openTransfer(success({
        ...result, status: 'not_configured', message, transferred: [], skipped: [], removed_from_keep: false,
      }));
      fireEvent.click(button);
      expect(await transfer.findByRole('alert')).toHaveTextContent(message);
      expect(transfer.queryByText(/remain in Google Keep/)).not.toBeInTheDocument();
    });

    it.each([
      [401, 'PantryDB sign-in required.'],
      [403, 'Access denied.'],
      [404, 'Google Keep checklist not found.'],
      [409, 'A sync is already running.'],
      [422, [{ loc: ['body', 'keep_list_title'], msg: 'Title must not be blank' }], 'keep_list_title: Title must not be blank'],
      [502, 'Could not load Google Keep checklist items.'],
      [503, 'Google Tasks is temporarily unavailable.'],
    ])('surfaces HTTP %i details in a transfer alert', async (status, detail, message?: string) => {
      const { transfer, button } = await openTransfer(() => [status, { detail }]);
      fireEvent.click(button);
      expect(await transfer.findByRole('alert')).toHaveTextContent(message ?? String(detail));
    });

    function editTransferInput(name: 'checklist title' | 'removal option', transfer: ReturnType<typeof within>) {
      if (name === 'checklist title') field(titleLabel, 'Weekend groceries', transfer);
      else fireEvent.click(transfer.getByRole('checkbox', { name: removeLabel }));
    }

    it.each(['checklist title', 'removal option'] as const)('clears the previous 404 after editing the %s', async (name) => {
      const { transfer, button } = await openTransfer(() => [404, { detail: notFound }]);
      fireEvent.click(button);
      expect(await transfer.findByRole('alert')).toHaveTextContent(notFound);
      editTransferInput(name, transfer);
      expect(transfer.queryByRole('alert')).not.toBeInTheDocument();
    });

    it.each<{ name: Parameters<typeof editTransferInput>[0]; reply: Reply }>([
      { name: 'checklist title', reply: [200, result] },
      { name: 'removal option', reply: [404, { detail: notFound }] },
    ])('ignores a stale response after editing the $name during a transfer', async ({ name, reply }) => {
      const pending = deferredReply();
      const { transfer, button } = await openTransfer(pending.handler);
      fireEvent.click(button);
      editTransferInput(name, transfer);
      expect(button).toHaveAttribute('aria-disabled', 'true');
      await act(async () => { pending.respond(reply); });
      expect(button).toHaveAttribute('aria-disabled', 'false');
      expect(transfer.queryByRole('status')).not.toBeInTheDocument();
      expect(transfer.queryByRole('alert')).not.toBeInTheDocument();
    });

    it('clears prior transfer feedback after saving a new Tasks destination', async () => {
      const newList = { id: 'weekend', title: 'Weekend groceries' };
      const { transfer, button } = await openTransfer(success(result), {
        'GET /sync/tasks/lists': success({ lists: [tasksList, newList] }),
        'PUT /sync/tasks/config': (saved) => [200, { ...selectedTasks, ...(saved as Partial<GoogleTasksConfig>) }],
      });
      fireEvent.click(button);
      await transfer.findByText(result.message);
      const tasks = tasksPanel();
      fireEvent.click(tasks.getByRole('button', { name: 'Load Tasks lists' }));
      await tasks.findByRole('combobox', { name: 'Google Tasks grocery list' });
      field('Google Tasks grocery list', newList.id, tasks);
      fireEvent.click(tasks.getByRole('button', { name: 'Save grocery list' }));
      expect(await tasks.findByText('Grocery list: Weekend groceries')).toBeInTheDocument();
      expect(transfer.queryByText(result.message)).not.toBeInTheDocument();
    });

    it('clears prior transfer feedback after saving a new Keep grocery list title', async () => {
      const { transfer, button } = await openTransfer(success(result), {
        'PUT /sync/keep/config': (lists) => [200, { ...configuredKeep, lists }],
      });
      fireEvent.click(button);
      await transfer.findByText(result.message);
      const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
      field('Grocery list title', 'Weekend Keep checklist', keep);
      fireEvent.click(keep.getByRole('button', { name: 'Save list titles' }));
      expect(await transfer.findByPlaceholderText('Weekend Keep checklist')).toBeInTheDocument();
      expect(transfer.queryByText(result.message)).not.toBeInTheDocument();
    });

    it('clears transfer feedback on disconnect even if disconnect fails', async () => {
      const { transfer, button } = await openTransfer(success(result), {
        'DELETE /sync/tasks/connection': () => [502, { detail: 'Could not disconnect.' }],
      });
      fireEvent.click(button);
      await transfer.findByText(result.message);
      fireEvent.click(tasksPanel().getByRole('button', { name: 'Disconnect' }));
      expect(await tasksPanel().findByRole('alert')).toHaveTextContent('Could not disconnect.');
      expect(transfer.queryByText(result.message)).not.toBeInTheDocument();
    });

    it.each<Reply>([[200, result], [502, { detail: 'Could not complete the transfer.' }]])(
      'ignores a late HTTP %i response after Settings unmounts', async (status, data) => {
        const pending = deferredReply();
        const { button } = await openTransfer(pending.handler);
        fireEvent.click(button);
        expect(pending.handler).toHaveBeenCalledTimes(1);
        selectPage('Pantry');
        expect(screen.queryByRole('region', { name: regionName })).not.toBeInTheDocument();
        selectPage('Settings');
        const transfer = within(await tasksPanel().findByRole('region', { name: regionName }));
        await act(async () => { pending.respond([status, data]); });
        expect(transfer.queryByRole('status')).not.toBeInTheDocument();
        expect(transfer.queryByRole('alert')).not.toBeInTheDocument();
        expect(transfer.getByRole('button', { name: buttonName })).toHaveAttribute('aria-disabled', 'false');
      },
    );
  });

  it.each([
    ['connected', 'status', 'Google Tasks connected. Load your lists to choose a grocery list.'],
    ['denied', 'alert', 'Google Tasks wasn’t connected. Try connecting again when you’re ready.'],
  ])('lands in Settings and clears the Google Tasks OAuth result %s', async (result, role, message) => {
    window.history.replaceState({ preserved: true }, '', '/?tasks=' + result + '&source=phone#workspace');
    fakeApi({ routes: {
      'GET /settings/grocery-provider': success({ provider: 'azure_standard' }),
      'GET /setup/status': success(setupStatus),
      'GET /setup/credentials': success(credentialStatus),
      'GET /sync/keep/config': success(keepConfig),
      'GET /sync/tasks/config': success(result === 'connected' ? connectedTasks : tasksConfig),
    } });
    render(<App />);
    await screen.findByRole('heading', { name: 'Settings & Sync' });
    expect(await tasksPanel().findByText(message)).toHaveAttribute('role', role);
    expect(window.location.search + window.location.hash).toBe('?source=phone#workspace');
    expect(window.history.state).toEqual({ preserved: true });
    selectPage('Grocery');
    selectPage('Settings');
    expect(tasksPanel().queryByText(message)).not.toBeInTheDocument();
  });

  it('copies the exact Tasks callback URI and refreshes config after saving the secret and enabling the provider', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    const withSecret = { ...credentialStatus, google_client_secret: { configured: true, hint: '••••1234' } };
    const update = vi.fn<Handler>()
      .mockReturnValueOnce([200, withSecret])
      .mockReturnValueOnce([200, { ...withSecret, toggles: { ...withSecret.toggles, google_tasks: true } }]);
    const config = vi.fn<Handler>()
      .mockImplementationOnce(success(tasksConfig))
      .mockImplementationOnce(success(tasksConfig))
      .mockImplementationOnce(success({ ...tasksConfig, configured: true }));
    await openChecklist({
      'GET /setup/credentials': success(credentialStatus), 'PUT /setup/credentials': update,
      'GET /sync/tasks/config': config,
    });
    const entry = within(await screen.findByRole('article', { name: 'Google Tasks' }));
    expect(await tasksPanel().findByRole('button', { name: 'Connect Google Tasks' })).toBeDisabled();
    const steps = entry.getByText('Setup guide');
    fireEvent.click(steps);
    expect(within(steps.closest('details')!).getAllByRole('listitem')).toHaveLength(3);
    expect(entry.getByRole('link', { name: 'Google Tasks API' })).toHaveAttribute('href', 'https://console.cloud.google.com/apis/library/tasks.googleapis.com');
    expect(entry.getByRole('link', { name: 'Google Cloud Credentials' })).toHaveAttribute('href', 'https://console.cloud.google.com/apis/credentials');
    expect(entry.getByText('Google Auth Platform → Data Access')).toBeInTheDocument();
    expect(entry.getByText('https://www.googleapis.com/auth/tasks')).toBeInTheDocument();
    expect(entry.getByText(/Google only shows the full value when it’s created/)).toBeInTheDocument();
    expect(entry.getByText(/For External apps in Testing mode, Google Tasks refresh tokens expire after 7 days/))
      .toHaveTextContent('Reconnect Google Tasks');
    const signInGuide = row('Google Sign-In').getByText('Setup guide');
    fireEvent.click(signInGuide);
    expect(signInGuide.closest('details')).toHaveTextContent('Google Sign-In alone does not need a redirect URI or client secret. Set them up if you also use Google Tasks sync or Gmail Receipt Sync.');
    fireEvent.click(entry.getByRole('button', { name: 'Copy redirect URI' }));
    expect(await entry.findByText('Redirect URI copied.')).toBeInTheDocument();
    expect(writeText).toHaveBeenCalledWith(tasksConfig.redirect_uri);
    const secret = await entry.findByLabelText('Google client secret');
    expect(secret).toHaveAttribute('type', 'password');
    field('Google client secret', 'example-secret-1234', entry);
    fireEvent.click(entry.getByRole('button', { name: 'Save credentials' }));
    await entry.findByText('••••1234');
    const toggle = entry.getByRole('switch', { name: 'Google Tasks enabled' });
    await waitFor(() => expect(toggle).toBeEnabled());
    expect(secret).toHaveValue('');
    fireEvent.click(toggle);
    await waitFor(() => expect(tasksPanel().getByRole('button', { name: 'Connect Google Tasks' })).toBeEnabled());
    expect(update).toHaveBeenNthCalledWith(1, { google_client_secret: 'example-secret-1234' });
    expect(update).toHaveBeenNthCalledWith(2, { google_tasks_enabled: true });
    expect(config).toHaveBeenCalledTimes(3);
  });

  it('starts OAuth for a connected Tasks account without disconnecting or clearing its saved list', async () => {
    const { api } = await openChecklist({
      'GET /sync/tasks/config': success({ ...connectedTasks, tasklist_id: tasksList.id, tasklist_title: tasksList.title }),
      'GET /sync/tasks/oauth/start': unavailable,
    });
    const panel = tasksPanel();
    fireEvent.click(await panel.findByRole('button', { name: 'Reconnect Google Tasks' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('Not configured');
    expect(api.request('/sync/tasks/oauth/start', 'GET')).toBeDefined();
    expect(api.request('/sync/tasks/connection', 'DELETE')).toBeUndefined();
    expect(panel.getByText('Grocery list: Household groceries')).toBeInTheDocument();
  });

  it('loads lists, saves the chosen ID and title, syncs from the checklist, and disconnects', async () => {
    let config = connectedTasks;
    const startConfig = vi.fn<Handler>(() => [200, config]);
    const getSetup = vi.fn(success(setupStatus));
    const load = vi.fn(success({ lists: [tasksList, { id: 'weekend', title: tasksList.title }] }));
    const savedAt = '2026-01-01T12:30:00Z';
    const message = 'Synced 3 grocery items from Google Tasks.';
    const { api } = await openChecklist({
      'GET /setup/status': getSetup,
      'GET /sync/tasks/config': startConfig,
      'GET /sync/tasks/lists': load,
      'PUT /sync/tasks/config': (selection) => [200, config = { ...config, ...(selection as Partial<GoogleTasksConfig>) }],
      'POST /sync/tasks/run': () => {
        config = { ...config, last_synced_at: savedAt };
        return [200, { status: 'synced', last_synced_at: savedAt, message }];
      },
      'DELETE /sync/tasks/connection': () => {
        config = { ...tasksConfig, configured: true };
        return [204];
      },
    });
    const panel = tasksPanel();
    expect(panel.queryByRole('button', { name: 'Sync now — Google Tasks' })).not.toBeInTheDocument();
    fireEvent.click(await panel.findByRole('button', { name: 'Load Tasks lists' }));
    const picker = await panel.findByRole('combobox', { name: 'Google Tasks grocery list' });
    expect(panel.getByRole('button', { name: 'Save grocery list' })).toBeDisabled();
    field('Google Tasks grocery list', 'weekend', panel);
    fireEvent.click(panel.getByRole('button', { name: 'Refresh Tasks lists' }));
    await waitFor(() => expect(picker).toBeEnabled());
    expect(load).toHaveBeenCalledTimes(2);
    expect(picker).toHaveValue('weekend');
    fireEvent.click(panel.getByRole('button', { name: 'Save grocery list' }));
    expect(await panel.findByText('Google Tasks grocery list saved.')).toBeInTheDocument();
    expect(api.request('/sync/tasks/config', 'PUT')?.body).toEqual({ tasklist_id: 'weekend', tasklist_title: tasksList.title });
    expect(panel.getByText('Grocery list: Household groceries')).toBeInTheDocument();
    const panelSync = screen.getByRole('button', { name: 'Sync now — Google Tasks' });
    expect(panelSync).toBeEnabled();
    expect(panelSync).toHaveTextContent('Sync now');
    expect(screen.getByRole('button', { name: 'Sync now — Google Keep' })).toHaveTextContent('Sync now');
    const checklistSync = screen.getByRole('button', { name: 'Sync now — Google Tasks (Setup Checklist)' });
    expect(checklistSync).toHaveTextContent('Sync now');
    expect(row('Google Tasks').getByRole('button', { name: 'Sync now — Google Tasks (Setup Checklist)' })).toBe(checklistSync);
    fireEvent.click(checklistSync);
    expect(await panel.findByText(message)).toBeInTheDocument();
    expect(api.request('/sync/tasks/run', 'POST')).toBeDefined();
    expect(await panel.findByText(/^Last synced:/)).toBeInTheDocument();
    const disconnect = panel.getByRole('button', { name: 'Disconnect' });
    await waitFor(() => expect(disconnect).toHaveAttribute('aria-disabled', 'false'));
    fireEvent.click(disconnect);
    expect(await panel.findByText('Google Tasks disconnected.')).toBeInTheDocument();
    expect(api.request('/sync/tasks/connection', 'DELETE')).toBeDefined();
    await waitFor(() => expect(panel.getByRole('button', { name: 'Connect Google Tasks' })).toHaveAttribute('aria-disabled', 'false'));
    expect(panel.queryByRole('combobox')).not.toBeInTheDocument();
    expect(panel.queryByText(/^Last synced:/)).not.toBeInTheDocument();
    expect(getSetup).toHaveBeenCalledTimes(2);
    expect(startConfig).toHaveBeenCalledTimes(3);
  });

  it('distinguishes duplicate Tasks titles, untitled lists, and matching ID suffixes', async () => {
    await openChecklist({
      'GET /sync/tasks/config': success(connectedTasks),
      'GET /sync/tasks/lists': success({ lists: [
        { id: 'content-abc123', title: 'Groceries' }, { id: 'x12', title: 'Groceries' },
        { id: 'untitled-abc123', title: '' }, { id: 'other-abc123', title: 'Untitled list' },
        { id: 'weekend', title: 'Weekend' },
      ] }),
    });
    const panel = tasksPanel();
    fireEvent.click(await panel.findByRole('button', { name: 'Load Tasks lists' }));
    const picker = within(await panel.findByRole('combobox', { name: 'Google Tasks grocery list' }));
    expect(picker.getByRole('option', { name: 'Groceries (abc123)' })).toHaveValue('content-abc123');
    expect(picker.getByRole('option', { name: 'Groceries (x12)' })).toHaveValue('x12');
    expect(picker.getByRole('option', { name: 'Untitled list (untitled-abc123)' })).toHaveValue('untitled-abc123');
    expect(picker.getByRole('option', { name: 'Untitled list (other-abc123)' })).toHaveValue('other-abc123');
    expect(picker.getByRole('option', { name: 'Weekend' })).toHaveValue('weekend');
  });

  it('explains when a connected account has no lists and allows refreshing', async () => {
    await openChecklist({
      'GET /sync/tasks/config': success(connectedTasks), 'GET /sync/tasks/lists': success({ lists: [] }),
    });
    const panel = tasksPanel();
    fireEvent.click(await panel.findByRole('button', { name: 'Load Tasks lists' }));
    expect(await panel.findByText(/No lists found in Google Tasks/)).toBeInTheDocument();
    expect(panel.queryByRole('combobox')).not.toBeInTheDocument();
    expect(panel.getByRole('button', { name: 'Refresh Tasks lists' })).toBeEnabled();
  });

  it('keeps the focused Tasks action reachable while busy and moves focus when Disconnect is removed', async () => {
    const load = deferredReply();
    const save = deferredReply();
    const sync = deferredReply();
    const disconnect = deferredReply();
    const selected = { ...connectedTasks, tasklist_id: tasksList.id, tasklist_title: tasksList.title };
    const getConfig = vi.fn<Handler>()
      .mockImplementationOnce(success(connectedTasks))
      .mockImplementationOnce(success(selected))
      .mockImplementationOnce(success({ ...tasksConfig, configured: true }));
    await openChecklist({
      'GET /sync/tasks/config': getConfig,
      'GET /sync/tasks/lists': load.handler,
      'PUT /sync/tasks/config': save.handler,
      'POST /sync/tasks/run': sync.handler,
      'DELETE /sync/tasks/connection': disconnect.handler,
    });
    const panel = tasksPanel();
    function startAction(button: HTMLElement, handler: ReturnType<typeof deferredReply>['handler']) {
      button.focus();
      fireEvent.click(button);
      expect(button).toHaveAttribute('aria-disabled', 'true');
      expect(button).toHaveFocus();
      fireEvent.click(button);
      expect(handler).toHaveBeenCalledTimes(1);
    }
    const loadButton = await panel.findByRole('button', { name: 'Load Tasks lists' });
    startAction(loadButton, load.handler);
    load.respond([200, { lists: [tasksList] }]);
    await panel.findByRole('button', { name: 'Refresh Tasks lists' });
    expect(loadButton).toHaveFocus();

    field('Google Tasks grocery list', tasksList.id, panel);
    const saveButton = panel.getByRole('button', { name: 'Save grocery list' });
    startAction(saveButton, save.handler);
    save.respond([200, selected]);
    const syncButton = await panel.findByRole('button', { name: 'Sync now — Google Tasks' });
    expect(saveButton).toHaveFocus();

    startAction(syncButton, sync.handler);
    expect(syncButton).toHaveTextContent('Sync now');
    expect(panel.getByRole('status')).toHaveTextContent('Syncing Google Tasks…');
    sync.respond([200, { status: 'synced', last_synced_at: null, message: 'Google Tasks sync completed.' }]);
    await waitFor(() => expect(syncButton).toHaveAttribute('aria-disabled', 'false'));
    expect(syncButton).toHaveFocus();

    const disconnectButton = panel.getByRole('button', { name: 'Disconnect' });
    startAction(disconnectButton, disconnect.handler);
    disconnect.respond([204]);
    await panel.findByRole('button', { name: 'Connect Google Tasks' });
    expect(disconnectButton).not.toBeInTheDocument();
    expect(panel.getByRole('heading', { name: 'Google Tasks' })).toHaveFocus();
  });

  it('keeps retry focused until Tasks settings load, then focuses the heading', async () => {
    const pending = deferredReply();
    const getConfig = vi.fn<Handler>().mockImplementationOnce(unavailable).mockImplementation(pending.handler);
    await openChecklist({ 'GET /sync/tasks/config': getConfig });
    const panel = tasksPanel();
    const retry = await panel.findByRole('button', { name: 'Retry Google Tasks settings' });
    retry.focus();
    fireEvent.click(retry);
    expect(retry).toHaveAttribute('aria-disabled', 'true');
    expect(retry).toHaveFocus();
    fireEvent.click(retry);
    expect(pending.handler).toHaveBeenCalledTimes(1);
    pending.respond([200, tasksConfig]);
    await panel.findByRole('button', { name: 'Connect Google Tasks' });
    expect(panel.getByRole('heading', { name: 'Google Tasks' })).toHaveFocus();
  });

  it.each([
    '#untrusted-redirect',
    'http://accounts.google.com/o/oauth2/v2/auth',
    'https://accounts.google.com.example.com/o/oauth2/v2/auth',
    'https://accounts.google.com@example.com/o/oauth2/v2/auth',
  ])('rejects an invalid Google OAuth destination: %s', async (auth_url) => {
    const oauth = deferredReply();
    await openChecklist({
      'GET /sync/tasks/config': success({ ...tasksConfig, configured: true }),
      'GET /sync/tasks/oauth/start': oauth.handler,
    });
    const panel = tasksPanel();
    const button = await panel.findByRole('button', { name: 'Connect Google Tasks' });
    const initialLocation = window.location.href;
    button.focus();
    fireEvent.click(button);
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveFocus();
    fireEvent.click(button);
    expect(oauth.handler).toHaveBeenCalledTimes(1);
    oauth.respond([200, { auth_url, redirect_uri: tasksConfig.redirect_uri }]);
    expect(await panel.findByRole('alert')).toHaveTextContent('Could not open Google authorization.');
    expect(window.location.href).toBe(initialLocation);
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute('aria-disabled', 'false');
  });

  it.each([
    [401, 'Sign in first.', 'Your PantryDB session expired. Sign in again and retry.'],
    [403, 'This account is not allowed to connect.', 'This account is not allowed to connect.'],
    [503, 'Google Tasks is not configured.', 'Google Tasks is not configured.'],
  ])('explains OAuth start HTTP %i and allows retrying', async (status, detail, message) => {
    const { api } = await openChecklist({
      'GET /sync/tasks/config': success({ ...tasksConfig, configured: true }),
      'GET /sync/tasks/oauth/start': () => [status, { detail }],
    });
    const panel = tasksPanel();
    const button = await panel.findByRole('button', { name: 'Connect Google Tasks' });
    fireEvent.click(button);
    expect(await panel.findByRole('alert')).toHaveTextContent(message);
    expect(api.request('/sync/tasks/oauth/start', 'GET')).toBeDefined();
    expect(button).toBeEnabled();
  });

  it('surfaces list-load, list-validation and sync conflicts without losing the saved grocery list or draft', async () => {
    const load = vi.fn<Handler>()
      .mockReturnValueOnce([502, { detail: 'Could not load Google Tasks lists.' }])
      .mockReturnValueOnce([200, { lists: [tasksList, { id: 'old', title: 'Saved list' }] }]);
    await openChecklist({
      'GET /sync/tasks/config': success({ ...connectedTasks, tasklist_id: 'old', tasklist_title: 'Saved list' }),
      'GET /sync/tasks/lists': load,
      'PUT /sync/tasks/config': () => [422, { detail: [{ loc: ['body', 'tasklist_id'], msg: 'Invalid list ID.' }] }],
      'POST /sync/tasks/run': () => [409, { detail: 'Local lists changed during Google Tasks sync. Try syncing again.' }],
    });
    const panel = tasksPanel();
    fireEvent.click(await panel.findByRole('button', { name: 'Load Tasks lists' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('Could not load Google Tasks lists.');
    fireEvent.click(panel.getByRole('button', { name: 'Load Tasks lists' }));
    const list = await panel.findByRole('combobox');
    expect(list).toHaveValue('old');
    field('Google Tasks grocery list', tasksList.id, panel);
    fireEvent.click(panel.getByRole('button', { name: 'Save grocery list' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('tasklist_id: Invalid list ID.');
    expect(list).toHaveValue(tasksList.id);
    fireEvent.click(panel.getByRole('button', { name: 'Sync now — Google Tasks' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('Local lists changed during Google Tasks sync. Try syncing again.');
    expect(panel.getByText('Grocery list: Saved list')).toBeInTheDocument();
  });

  it('shows the sync message as an error if the account is no longer configured', async () => {
    const saved = { ...connectedTasks, tasklist_id: tasksList.id, tasklist_title: tasksList.title };
    const config = vi.fn<Handler>().mockImplementationOnce(success(saved)).mockImplementationOnce(success(tasksConfig));
    await openChecklist({
      'GET /sync/tasks/config': config,
      'POST /sync/tasks/run': success({
        status: 'not_configured', message: 'Google Tasks is not connected for this account.', last_synced_at: null,
      }),
    });
    const panel = tasksPanel();
    fireEvent.click(await panel.findByRole('button', { name: 'Sync now — Google Tasks' }));
    expect(await panel.findByRole('alert')).toHaveTextContent('Google Tasks is not connected for this account.');
    expect(await panel.findByRole('button', { name: 'Connect Google Tasks' })).toBeDisabled();
  });

  it('loads and refreshes Keep titles, selects all three mappings, and saves their titles rather than IDs', async () => {
    const configured = { ...keepConfig, configured: true };
    const firstLoad = deferredReply();
    const lists = [
      { id: 'note-1', title: 'Grocery List' }, { id: 'note-2', title: 'Household groceries' },
      { id: 'note-3', title: 'Kitchen pantry' }, { id: 'note-4', title: 'Weeknight mains' },
    ];
    const load = vi.fn<Handler>()
      .mockImplementationOnce(firstLoad.handler)
      .mockReturnValue([200, { lists: [...lists, { id: 'note-5', title: 'Weekend shop' }] }]);
    const { api } = await openChecklist({
      'GET /sync/keep/config': success(configured),
      'GET /sync/keep/lists': load,
      'PUT /sync/keep/config': (saved) => [200, { ...configured, lists: saved }],
    });
    const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
    expect(await keep.findByRole('textbox', { name: 'Grocery list title' })).toHaveValue('Grocery List');
    expect(load).not.toHaveBeenCalled();
    const loadButton = keep.getByRole('button', { name: 'Load Keep lists' });
    loadButton.focus();
    click('Load Keep lists');
    expect(keep.getByRole('button', { name: 'Loading Keep lists…' })).toHaveAttribute('aria-disabled', 'true');
    expect(loadButton).toHaveFocus();
    fireEvent.click(loadButton);
    expect(load).toHaveBeenCalledTimes(1);
    expect(keep.getByRole('status')).toHaveTextContent('Loading checklist titles from Google Keep');
    firstLoad.respond([200, { lists }]);

    expect(await keep.findByRole('combobox', { name: 'Grocery list title' })).toHaveValue('Grocery List');
    expect(keep.getByRole('button', { name: 'Refresh Keep lists' })).toHaveFocus();
    expect(loadButton).toHaveAttribute('aria-disabled', 'false');
    expect(keep.getByRole('combobox', { name: 'Pantry list title' })).toHaveDisplayValue('Custom list name…');
    expect(keep.getByRole('textbox', { name: 'Custom pantry list title' })).toHaveValue('Pantry List');
    field('Grocery list title', 'Household groceries', keep);
    field('Pantry list title', 'Kitchen pantry', keep);
    field('Meal mains list title', 'Weeknight mains', keep);
    click('Save list titles');
    expect(await screen.findByText('Google Keep list titles saved.')).toBeInTheDocument();
    expect(api.request('/sync/keep/config', 'PUT')?.body).toEqual({
      grocery: 'Household groceries', pantry: 'Kitchen pantry', mains: 'Weeknight mains',
    });

    click('Refresh Keep lists');
    const grocery = within(keep.getByRole('combobox', { name: 'Grocery list title' }));
    expect(await grocery.findByRole('option', { name: 'Weekend shop' })).toBeInTheDocument();
    expect(keep.getByRole('combobox', { name: 'Grocery list title' })).toHaveValue('Household groceries');
    expect(load).toHaveBeenCalledTimes(2);
  });

  it('lets a user replace a picked Keep title with a trimmed custom name', async () => {
    const { api } = await openChecklist({
      'GET /sync/keep/lists': success({ lists: [{ id: 'note-1', title: 'Grocery List' }] }),
      'PUT /sync/keep/config': (lists) => [200, { ...keepConfig, lists }],
    });
    const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
    await keep.findByRole('button', { name: 'Load Keep lists' });
    click('Load Keep lists');
    await keep.findByRole('combobox', { name: 'Grocery list title' });
    field('Grocery list title', '', keep);
    expect(keep.getByRole('textbox', { name: 'Custom grocery list title' })).toHaveValue('Grocery List');
    field('Custom grocery list title', '  Future grocery list  ', keep);
    click('Save list titles');
    expect(await screen.findByText('Google Keep list titles saved.')).toBeInTheDocument();
    expect(api.request('/sync/keep/config', 'PUT')?.body).toEqual({ ...keepConfig.lists, grocery: 'Future grocery list' });
    expect(keep.getByRole('textbox', { name: 'Custom grocery list title' })).toHaveValue('Future grocery list');
  });

  it.each([
    { status: 422, detail: [{ loc: ['body'], msg: 'Value error, Use a different title for each Google Keep list.' }],
      message: 'Use a different title for each Google Keep list.' },
    { status: 401, detail: 'Not authenticated', message: 'Your PantryDB session expired. Sign in again and retry.' },
    { status: 403, detail: 'This account cannot change Keep list settings.', message: 'This account cannot change Keep list settings.' },
  ])('explains a rejected Keep title save ($status) and retains the draft', async ({ status, detail, message }) => {
    const { api } = await openChecklist({ 'PUT /sync/keep/config': () => [status, { detail }] });
    const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
    const grocery = await keep.findByRole('textbox', { name: 'Grocery list title' });
    const draft = status === 422 ? '  pantry list  ' : 'My grocery list';
    field('Grocery list title', draft, keep);
    click('Save list titles');
    expect(await screen.findByRole('alert')).toHaveTextContent(message);
    expect(api.request('/sync/keep/config', 'PUT')?.body).toEqual({ ...keepConfig.lists, grocery: draft.trim() });
    expect(grocery).toHaveValue(draft);
    expect(screen.queryByText('Google Keep list titles saved.')).not.toBeInTheDocument();
  });

  it.each([
    { failure: 'unconfigured Keep', handler: () => [502, { detail: 'Google Keep is not configured for this account.' }],
      message: 'Google Keep is not configured for this account.' },
    { failure: 'an upstream error', handler: () => [502, { detail: 'Could not load Google Keep lists.' }],
      message: 'Could not load Google Keep lists.' },
    { failure: 'an expired session', handler: () => [401], message: 'Your PantryDB session expired. Sign in again and retry.' },
    { failure: 'a network error', handler: () => Promise.reject(new TypeError('Failed to fetch')),
      message: 'Could not complete the request. Check that the PantryDB server is running and try again.' },
  ] satisfies { failure: string; handler: Handler; message: string }[])('keeps manual titles usable after $failure', async ({ handler, message }) => {
    const { api } = await openChecklist({
      'GET /sync/keep/lists': handler,
      'PUT /sync/keep/config': (lists) => [200, { ...keepConfig, lists }],
    });
    const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
    await keep.findByRole('textbox', { name: 'Grocery list title' });
    field('Grocery list title', 'My grocery list', keep);
    click('Load Keep lists');
    expect(await keep.findByRole('alert')).toHaveTextContent(message);
    expect(keep.queryByRole('combobox')).not.toBeInTheDocument();
    expect(keep.getByRole('textbox', { name: 'Grocery list title' })).toHaveValue('My grocery list');
    click('Save list titles');
    expect(await screen.findByText('Google Keep list titles saved.')).toBeInTheDocument();
    expect(api.request('/sync/keep/config', 'PUT')?.body).toEqual({ ...keepConfig.lists, grocery: 'My grocery list' });
  });

  it('explains an empty Keep result and leaves the direct title fields available', async () => {
    await openChecklist({ 'GET /sync/keep/lists': success({ lists: [] }) });
    const keep = within(screen.getByRole('region', { name: 'Google Keep' }));
    await keep.findByRole('button', { name: 'Load Keep lists' });
    click('Load Keep lists');
    expect(await keep.findByText(/No checklists found in Google Keep/)).toBeInTheDocument();
    expect(keep.getByRole('button', { name: 'Refresh Keep lists' })).toBeEnabled();
    expect(keep.getByRole('textbox', { name: 'Meal mains list title' })).toBeEnabled();
    expect(keep.queryByRole('combobox')).not.toBeInTheDocument();
  });

  it('documents the Keep token helper, and copies its exact commands', async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    vi.stubGlobal('navigator', { clipboard: { writeText } });
    await openChecklist({});
    const entry = within(await screen.findByRole('article', { name: 'Google Keep' }));
    const summary = entry.getByText('Setup guide');
    fireEvent.click(summary);
    expect(summary.closest('details')).toHaveTextContent(/no official personal API.*Keep master token via gkeepapi.*Gmail password is never stored/);
    expect(summary.closest('details')).toHaveTextContent(/Google Keep email:.*Google OAuth token:.*master_token/);
    expect(summary.closest('details')).toHaveTextContent(/Save credentials.*Test connection.*Load Keep lists.*MealPlannerMains.*Save list titles/);
    expect(entry.getByRole('link', { name: /Alternative Flow/ })).toHaveAttribute('href', 'https://github.com/simon-weber/gpsoauth#alternative-flow');
    const commands = ['python -m pip install gpsoauth', 'python scripts/keep_token_helper.py'];
    const buttons = ['Copy install command', 'Copy helper command'].map((name) => entry.getByRole('button', { name }));
    for (const [index, command] of commands.entries()) {
      expect(entry.getByText(command)).toBeInTheDocument();
      fireEvent.click(buttons[index]);
      await waitFor(() => expect(writeText).toHaveBeenNthCalledWith(index + 1, command));
    }
    expect(await entry.findAllByText('Command copied.')).toHaveLength(2);
  });

  it('updates Google Sign-In and clears the allowlist without exposing the saved addresses', async () => {
    const newId = 'new-client.apps.googleusercontent.com';
    const update = vi.fn<Handler>().mockReturnValueOnce([200, {
      ...credentialStatus, google_client_id: newId, allowed_emails_count: 1,
    }]).mockReturnValue([200, {
      ...credentialStatus, google_client_id: newId, allowed_emails_configured: false, allowed_emails_count: 0,
    }]);
    const status = vi.fn(success(setupStatus));
    await openChecklist({ 'GET /setup/credentials': success(credentialStatus), 'PUT /setup/credentials': update, 'GET /setup/status': status });
    const google = within(await screen.findByRole('article', { name: 'Google Sign-In' }));
    await google.findByText(googleClientId);
    expect(google.getByText('2 allowed emails')).toBeInTheDocument();
    expect(google.getByLabelText('Allowed emails (comma-separated)')).toHaveValue('');
    field('Google OAuth client ID', newId, google);
    field('Allowed emails (comma-separated)', 'family@example.com', google);
    fireEvent.click(google.getByRole('button', { name: 'Save credentials' }));
    expect(await google.findByText(newId)).toBeInTheDocument();
    expect(google.getByLabelText('Allowed emails (comma-separated)')).toHaveValue('');
    expect(google.getByText('1 allowed email')).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(1, { google_client_id: newId, allowed_emails: 'family@example.com' });
    fireEvent.click(google.getByRole('button', { name: 'Clear Allowed emails (comma-separated)' }));
    await waitFor(() => expect(google.queryByRole('button', { name: 'Clear Allowed emails (comma-separated)' })).not.toBeInTheDocument());
    expect(update).toHaveBeenNthCalledWith(2, { allowed_emails: '' });
    expect(status).toHaveBeenCalledTimes(3);
    fireEvent.click(google.getByRole('button', { name: 'Test connection' }));
    await waitFor(() => expect(status).toHaveBeenCalledTimes(4));
  });

  it('shows only masked provider credentials, saves only changed fields, and sends an explicit clear', async () => {
    const changedSecret = 'new-secret-9876';
    const update = vi.fn<Handler>().mockReturnValueOnce([200, {
      ...credentialStatus, kroger_client_secret: { configured: true, hint: '••••9876' },
    }]).mockReturnValue([200, { ...credentialStatus, kroger_client_secret: notSaved }]);
    const { api } = await openChecklist({
      'GET /setup/credentials': success(credentialStatus), 'PUT /setup/credentials': update,
      'POST /setup/test/kroger': success(integrationCheck('kroger', 'ok', 27)),
    });
    const kroger = within(await screen.findByRole('article', { name: 'Kroger' }));
    expect(await kroger.findByText('••••abcd')).toBeInTheDocument();
    expect(kroger.getByText('••••1234')).toBeInTheDocument();
    expect(kroger.getByText('01234567')).toBeInTheDocument();
    const secret = kroger.getByLabelText('Kroger client secret');
    expect(secret).toHaveAttribute('type', 'password');
    expect(secret).toHaveValue('');
    expect(kroger.getByLabelText('Kroger client ID')).toHaveValue('');
    fireEvent.click(kroger.getByRole('button', { name: 'Save credentials' }));
    expect(kroger.getByText('Enter a new value before saving.')).toBeInTheDocument();
    expect(update).not.toHaveBeenCalled();

    field('Kroger client secret', changedSecret, kroger);
    fireEvent.click(kroger.getByRole('button', { name: 'Save credentials' }));
    expect(await kroger.findByText('••••9876')).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(1, { kroger_client_secret: changedSecret });
    expect(kroger.queryByText(changedSecret)).not.toBeInTheDocument();
    expect(secret).toHaveValue('');
    fireEvent.click(kroger.getByRole('button', { name: 'Test connection' }));
    expect(await kroger.findByText('Connected')).toBeInTheDocument();
    expect(api.request('/setup/test/kroger', 'POST')).toBeDefined();

    fireEvent.click(kroger.getByRole('button', { name: 'Clear Kroger client secret' }));
    expect(await kroger.findByText('No value saved')).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(2, { kroger_client_secret: '' });
    expect(kroger.queryByText('Connected')).not.toBeInTheDocument();
  });

  it.each([
    ['Google Keep', 'keep'], ['Azure Standard', 'azure_standard'], ['Kroger', 'kroger'], ['TheMealDB', 'themealdb'], ['Ollama', 'ollama'],
  ] as const)('toggles %s and refreshes the checklist', async (title, provider) => {
    const enabled = !credentialStatus.toggles[provider];
    const status = vi.fn(success(setupStatus));
    const keep = vi.fn(success(keepConfig));
    const { api } = await openChecklist({
      'GET /setup/credentials': success(credentialStatus),
      'PUT /setup/credentials': success({ ...credentialStatus, toggles: { ...credentialStatus.toggles, [provider]: enabled } }),
      'GET /setup/status': status, 'GET /sync/keep/config': keep,
    });
    const entry = within(await screen.findByRole('article', { name: title }));
    const toggle = await entry.findByRole('switch', { name: title + ' enabled' });
    expect(toggle).toHaveAttribute('aria-checked', String(!enabled));
    fireEvent.click(toggle);
    await waitFor(() => expect(toggle).toHaveAttribute('aria-checked', String(enabled)));
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual({ [provider + '_enabled']: enabled });
    expect(status).toHaveBeenCalledTimes(2);
    expect(keep).toHaveBeenCalledTimes(provider === 'keep' ? 2 : 1);
    expect(entry.getByRole('button', { name: 'Test connection' })).toBeEnabled();
  });

  it('shows permission guidance without changing saved credentials when a Local Demo account is denied', async () => {
    const attemptedId = 'another-client.apps.googleusercontent.com';
    const status = vi.fn(success(setupStatus));
    const { api } = await openChecklist({
      'GET /setup/status': status,
      'GET /setup/credentials': success(credentialStatus),
      'PUT /setup/credentials': () => [403, { detail: 'Local Demo users cannot edit Google Sign-In settings.' }],
    });
    const google = within(await screen.findByRole('article', { name: 'Google Sign-In' }));
    await google.findByText(googleClientId);
    field('Google OAuth client ID', attemptedId, google);
    fireEvent.click(google.getByRole('button', { name: 'Save credentials' }));

    const alert = await google.findByRole('alert');
    expect(alert).toHaveTextContent('You do not have permission to change these settings.');
    expect(alert).toHaveTextContent('Sign in with an authorized Google account');
    expect(api.request('/setup/credentials', 'PUT')?.body).toEqual({ google_client_id: attemptedId });
    expect(google.getByText(googleClientId)).toBeInTheDocument();
    expect(google.getByLabelText('Google OAuth client ID')).toHaveValue(attemptedId);
    expect(status).toHaveBeenCalledTimes(1);
  });

  it('keeps credential error responses private, retries the form, and refreshes Keep sync', async () => {
    const keep = vi.fn<Handler>().mockReturnValueOnce([200, keepConfig])
      .mockReturnValue([200, { ...keepConfig, configured: true }]);
    const update = vi.fn<Handler>()
      .mockReturnValueOnce([422, { detail: 'sensitive backend diagnostic' }])
      .mockReturnValue([200, { ...credentialStatus, keep_master_token: { configured: true, hint: '••••1234' } }]);
    await openChecklist({ 'GET /setup/credentials': success(credentialStatus), 'PUT /setup/credentials': update, 'GET /sync/keep/config': keep });
    const entry = within(await screen.findByRole('article', { name: 'Google Keep' }));
    expect(await entry.findByText('••••.com')).toBeInTheDocument();
    expect(entry.getByRole('button', { name: 'Sync now — Google Keep' })).toBeDisabled();
    field('Keep master token', 'example-master-token-1234', entry);
    fireEvent.click(entry.getByRole('button', { name: 'Save credentials' }));
    expect(await entry.findByRole('alert')).toHaveTextContent('The server rejected these credential values.');
    expect(entry.queryByText('sensitive backend diagnostic')).not.toBeInTheDocument();

    fireEvent.click(entry.getByRole('button', { name: 'Save credentials' }));
    expect(await entry.findByText('••••1234')).toBeInTheDocument();
    expect(update).toHaveBeenNthCalledWith(2, { keep_master_token: 'example-master-token-1234' });
    expect(entry.getByLabelText('Keep master token')).toHaveValue('');
    expect(entry.getByRole('button', { name: 'Sync now — Google Keep' })).toBeEnabled();
    expect(keep).toHaveBeenCalledTimes(2);
  });

  it('leaves guides and test actions available when the credential endpoint is unavailable', async () => {
    const { checklist } = await openChecklist({ 'GET /setup/credentials': unavailable });
    expect(await checklist.findByText(/Live credential editing is unavailable/)).toBeInTheDocument();
    expect(checklist.queryByRole('switch')).not.toBeInTheDocument();
    expect(row('Kroger').getByText('Setup guide')).toBeInTheDocument();
    expect(row('Kroger').getByRole('button', { name: 'Test connection' })).toBeEnabled();
  });

  it('provides a collapsible setup guide alongside Test connection for each provider', async () => {
    const { checklist } = await openChecklist({});
    await checklist.findByText('Local demo only');
    const providers = [
      ['Google Sign-In', 'GOOGLE_CLIENT_ID'],
      ['Google Tasks', 'Authorized redirect URIs'],
      ['Google Keep', 'KEEP_MASTER_TOKEN'],
      ['Azure Standard', 'AZURE_STANDARD_ENABLED=true'],
      ['Kroger', 'KROGER_LOCATION_ID'],
      ['TheMealDB', 'THEMEALDB_API_KEY'],
      ['Ollama', 'LLM_PROVIDER=ollama'],
    ];
    expect(checklist.getAllByText('Setup guide')).toHaveLength(providers.length);
    for (const [provider, setting] of providers) {
      const entry = row(provider);
      const summary = entry.getByText('Setup guide');
      const details = summary.closest('details');
      expect(entry.getByRole('button', { name: 'Test connection' })).toBeEnabled();
      expect(details).not.toHaveAttribute('open');
      fireEvent.click(summary);
      expect(details).toHaveAttribute('open');
      expect(within(details!).getByRole('list', { hidden: true })).toHaveTextContent(setting);
      if (provider === 'Google Keep') {
        expect(details).toHaveTextContent(/verify Keep authentication only.*matching the configured Keep email to use Sync now/);
        expect(entry.getByRole('button', { name: 'Sync now — Google Keep' })).toBeDisabled();
      }
      fireEvent.click(summary);
      expect(details).not.toHaveAttribute('open');
    }
  });

  it('shows all six integration statuses and refreshes the Google Sign-In configuration', async () => {
    const status = vi.fn<Handler>().mockReturnValueOnce([200, setupStatus]).mockReturnValue([200, {
      ...setupStatus, auth: {
        google_configured: true, dev_auth_enabled: false, secure_cookies: true, allowed_emails_configured: true,
      },
      providers: { ...setupStatus.providers, keep: integrationCheck('keep', 'error') },
    }]);
    const { checklist } = await openChecklist({
      'GET /setup/status': status,
      'POST /setup/test/keep': success(integrationCheck('keep', 'ok', 30)),
    });
    await checklist.findByText('Local demo only');
    expect(row('Google Keep').getByText('Not configured')).toBeInTheDocument();
    expect(row('Azure Standard').getByText('Configured')).toBeInTheDocument();
    expect(row('Kroger').getByText('Not configured')).toBeInTheDocument();
    expect(row('TheMealDB').getByText('Configured')).toBeInTheDocument();
    expect(row('Ollama').getByText('Needs attention')).toBeInTheDocument();
    expect(row('Ollama').getByText(/--profile llm/)).toBeInTheDocument();
    expect(checklist.queryByText(/private diagnostic/)).not.toBeInTheDocument();
    const keep = row('Google Keep');
    fireEvent.click(keep.getByRole('button', { name: 'Test connection' }));
    expect(await keep.findByText('Connected')).toBeInTheDocument();
    const google = row('Google Sign-In');
    fireEvent.click(google.getByRole('button', { name: 'Test connection' }));
    expect(await google.findByText('Configured')).toBeInTheDocument();
    expect(google.getByText(/Sign-in is limited to allowed emails.*Secure session cookies are enabled/)).toBeInTheDocument();
    expect(keep.getByText('Needs attention')).toBeInTheDocument();
    expect(checklist.getByRole('alert')).toHaveTextContent('Reconnect Google Keep');
    expect(status).toHaveBeenCalledTimes(2);
  });

  it('retries setup status if the initial request fails', async () => {
    const status = vi.fn<Handler>().mockReturnValueOnce([500, { detail: 'database driver error' }]).mockReturnValue([200, setupStatus]);
    const { checklist } = await openChecklist({ 'GET /setup/status': status });
    expect(await checklist.findByRole('alert')).toHaveTextContent('Could not load setup status');
    expect(checklist.queryByText(/database driver error/)).not.toBeInTheDocument();
    fireEvent.click(checklist.getByRole('button', { name: 'Retry setup status' }));
    expect(await checklist.findByText('Local demo only')).toBeInTheDocument();
  });

  it('posts a bodyless provider test and updates that row with its result and timing', async () => {
    const { api } = await openChecklist({
      'POST /setup/test/ollama': success(integrationCheck('ollama', 'ok', 0)),
      'POST /setup/test/themealdb': () => [502, { detail: 'adapter timed out' }],
    });
    const ollama = within(await screen.findByRole('article', { name: 'Ollama' }));
    fireEvent.click(ollama.getByRole('button', { name: 'Test connection' }));
    expect(await ollama.findByText('Connected')).toBeInTheDocument();
    expect(ollama.getByText('0 ms')).toBeInTheDocument();
    expect(api.request('/setup/test/ollama', 'POST')).toEqual({ body: undefined });
    const themealdb = row('TheMealDB');
    fireEvent.click(themealdb.getByRole('button', { name: 'Test connection' }));
    expect(await themealdb.findByText('Needs attention')).toBeInTheDocument();
    expect(themealdb.getByText(/Check that THEMEALDB_ENABLED/)).toBeInTheDocument();
    expect(themealdb.queryByText('adapter timed out')).not.toBeInTheDocument();
  });

  it('shows a Reconnect banner for Keep errors until a successful connection test', async () => {
    const test = vi.fn<Handler>()
      .mockReturnValueOnce([200, integrationCheck('keep', 'ok')])
      .mockReturnValueOnce([200, integrationCheck('keep', 'error', 18)])
      .mockReturnValue([200, integrationCheck('keep', 'ok', 15)]);
    const { api, checklist } = await openChecklist({
      'GET /setup/status': success({ ...setupStatus, providers: { ...setupStatus.providers, keep: integrationCheck('keep', 'error') } }),
      'POST /setup/test/keep': test,
    });
    expect(await checklist.findByRole('alert')).toHaveTextContent('Reconnect Google Keep');
    expect(checklist.getByRole('alert')).toHaveTextContent('./setup.sh');
    fireEvent.click(checklist.getByRole('button', { name: 'Re-test connection' }));
    expect(await row('Google Keep').findByText('Configured')).toBeInTheDocument();
    expect(checklist.getByRole('alert')).toHaveTextContent('Reconnect Google Keep');
    fireEvent.click(checklist.getByRole('button', { name: 'Re-test connection' }));
    expect(await row('Google Keep').findByText('18 ms')).toBeInTheDocument();
    expect(checklist.getByRole('alert')).toHaveTextContent('Reconnect Google Keep');
    expect(checklist.queryByText(/private diagnostic/)).not.toBeInTheDocument();
    fireEvent.click(checklist.getByRole('button', { name: 'Re-test connection' }));
    expect(await row('Google Keep').findByText('Connected')).toBeInTheDocument();
    expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
    expect(api.request('/setup/test/keep', 'POST')).toEqual({ body: undefined });
  });

  it('keeps sync disabled when the adapter is unavailable despite a configured Keep check', async () => {
    const { api } = await openChecklist({
      'GET /setup/status': success({ ...setupStatus, providers: { ...setupStatus.providers, keep: integrationCheck('keep', 'ok') } }),
    });
    const keep = within(await screen.findByRole('article', { name: 'Google Keep' }));
    expect(await keep.findByText('Keep sync is not enabled on the server for this account.')).toBeInTheDocument();
    expect(keep.getByText('Configured')).toBeInTheDocument();
    const sync = keep.getByRole('button', { name: 'Sync now — Google Keep' });
    expect(sync).toBeDisabled();
    fireEvent.click(sync);
    expect(api.request('/sync/keep/run', 'POST')).toBeUndefined();
  });

  const keepFailures: { failure: string; handler: Handler; message: string }[] = [
    {
      failure: 'an expired session',
      handler: () => [401, { detail: 'raw session failure' }],
      message: 'Your PantryDB session expired. Sign in again and retry.',
    },
    {
      failure: 'a network error',
      handler: () => { throw new TypeError('raw network failure'); },
      message: 'Could not complete the request. Check that the PantryDB server is running and try again.',
    },
    {
      failure: 'a server error',
      handler: () => [500, { detail: 'raw server failure' }],
      message: 'Could not complete the request. Check that the PantryDB server is running and try again.',
    },
  ];
  describe.each([
    { action: 'Test connection', path: '/setup/test/keep' },
    { action: 'Sync now — Google Keep', path: '/sync/keep/run' },
  ])('Google Keep $action', ({ action, path }) => {
    it.each(keepFailures)('handles $failure without telling the user to reconnect Keep', async ({ handler, message }) => {
      const { api, checklist } = await openChecklist({
        'GET /setup/status': success({ ...setupStatus, providers: { ...setupStatus.providers, keep: integrationCheck('keep', 'ok', 17) } }),
        'GET /sync/keep/config': success({ ...keepConfig, configured: true }),
        ['POST ' + path]: handler,
      });
      await screen.findByLabelText('Pantry list title');
      const keep = within(await screen.findByRole('article', { name: 'Google Keep' }));
      fireEvent.click(keep.getByRole('button', { name: action }));
      expect(await screen.findByRole('alert')).toHaveTextContent(message);
      expect(api.request(path, 'POST')).toBeDefined();
      expect(keep.getByText('Connected')).toBeInTheDocument();
      expect(keep.getByText('17 ms')).toBeInTheDocument();
      expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
      expect(screen.queryByText(/raw .* failure/)).not.toBeInTheDocument();
    });
  });

  it.each([
    [403, 'This account cannot sync Google Keep.'],
    [409, 'Set distinct Google Keep list titles in Settings before syncing.'],
    [502, 'Google Keep sync failed. Try again or check the adapter configuration.'],
  ])('shows the backend detail when Keep sync fails with %i', async (status, detail) => {
    const { api, checklist } = await openChecklist({
      'GET /sync/keep/config': success({ ...keepConfig, configured: true }),
      'POST /sync/keep/run': () => [status, { detail }],
    });
    await screen.findByLabelText('Pantry list title');
    const keep = row('Google Keep');
    fireEvent.click(keep.getByRole('button', { name: 'Sync now — Google Keep' }));
    expect(await screen.findByRole('alert')).toHaveTextContent(detail);
    expect(api.request('/sync/keep/run', 'POST')).toBeDefined();
    expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
    expect(keep.getByRole('button', { name: 'Sync now — Google Keep' })).toBeEnabled();
  });

  it('shows Reconnect when the backend returns a Keep connection error', async () => {
    const { checklist } = await openChecklist({ 'POST /setup/test/keep': success(integrationCheck('keep', 'error')) });
    const keep = within(await screen.findByRole('article', { name: 'Google Keep' }));
    expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
    fireEvent.click(keep.getByRole('button', { name: 'Test connection' }));
    expect(await checklist.findByRole('alert')).toHaveTextContent('Reconnect Google Keep');
    expect(keep.getByText('Needs attention')).toBeInTheDocument();
  });

  it('reports a failed sync without showing Reconnect and refreshes lists and Keep config after a successful sync', async () => {
    let synced = false;
    const { checklist } = await openChecklist({
      'GET /sync/keep/config': () => [200, { ...keepConfig, configured: true, last_synced_at: synced ? '2026-01-01T12:00:00Z' : null }],
      'GET /pantry': () => [200, synced ? [item(23, 'From Google Keep')] : []],
      'POST /sync/keep/run': () => {
        if (synced) return [200, { status: 'synced' }];
        synced = true;
        return [502, { detail: 'Google Keep sync failed. Try again or check the adapter configuration.' }];
      },
    });
    const keep = within(await screen.findByRole('article', { name: 'Google Keep' }));
    fireEvent.click(keep.getByRole('button', { name: 'Sync now — Google Keep' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Google Keep sync failed. Try again or check the adapter configuration.');
    expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
    fireEvent.click(keep.getByRole('button', { name: 'Sync now — Google Keep' }));
    expect(await screen.findByText('Google Keep sync completed.')).toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(await screen.findByText(/Last synced:/)).toBeInTheDocument();
    expect(checklist.queryByRole('alert')).not.toBeInTheDocument();
    selectPage('Pantry');
    expect(await screen.findByRole('article', { name: 'From Google Keep' })).toBeInTheDocument();
  });
});
