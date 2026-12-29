export type Decimal = string | number;
export type ListName = 'grocery' | 'pantry';
export type Provider = 'azure_standard' | 'kroger' | 'whole_foods';
export const storeNames: Record<Provider, string> = { azure_standard: 'Azure Standard', kroger: 'Kroger', whole_foods: 'Whole Foods' };
export type StoreName = Provider | 'walmart';
export const allStoreNames: Record<StoreName, string> = { ...storeNames, walmart: 'Walmart' };

export type User = { id: number; name: string; email: string };
export type SetupProvider = Provider | 'themealdb' | 'ollama' | 'keep' | 'google_tasks' | 'ai_vision';
type OptionalSetupProvider = 'whole_foods' | 'ai_vision';
type ProviderFields<T> = Record<Exclude<SetupProvider, OptionalSetupProvider>, T> & Partial<Record<OptionalSetupProvider, T>>;
export type LlmProvider = '' | 'gemini' | 'groq' | 'openrouter' | 'openai_compatible' | 'ollama';
export type AiPreset = {
  id: string;
  label: string;
  base_url: string;
  default_model: string;
  requires_api_key: boolean;
  docs_url: string;
};
export type RuntimeConfig = {
  google_client_id: string;
  bootstrap_available?: boolean;
  dev_auth_enabled: boolean;
  secure_cookies: boolean;
  allowed_emails_configured: boolean;
  default_grocery_provider: Provider;
  features: ProviderFields<boolean>;
};
export type BootstrapResponse = Pick<RuntimeConfig, 'google_client_id' | 'allowed_emails_configured'> & {
  bootstrap_available: true;
};
export type BootstrapRequest = { google_client_id: string; allowed_emails?: string };
export type SecretFieldState = { configured: boolean; hint: string | null };
export type SetupCredentials = Pick<RuntimeConfig, 'google_client_id' | 'allowed_emails_configured'> & {
  allowed_emails_count: number;
  google_client_secret: SecretFieldState;
  kroger_location_id: string;
  whole_foods_store_id?: string;
  kroger_client_id: SecretFieldState;
  kroger_client_secret: SecretFieldState;
  keep_email: SecretFieldState;
  keep_master_token: SecretFieldState;
  llm_provider?: LlmProvider;
  llm_base_url?: string;
  llm_model?: string;
  llm_api_key?: SecretFieldState;
  ai_presets?: AiPreset[];
  toggles: ProviderFields<boolean>;
};
export type SetupCredentialsUpdate = Partial<{
  google_client_id: string;
  google_client_secret: string;
  allowed_emails: string;
  kroger_client_id: string;
  kroger_client_secret: string;
  kroger_location_id: string;
  whole_foods_store_id: string;
  keep_email: string;
  keep_master_token: string;
  llm_provider: LlmProvider;
  llm_base_url: string;
  llm_model: string;
  llm_api_key: string;
} & Record<`${Exclude<SetupProvider, 'ai_vision'>}_enabled`, boolean>>;
export type ProviderCheck = {
  provider: SetupProvider;
  configured: boolean;
  status: 'ok' | 'not_configured' | 'error';
  message: string;
  latency_ms: number | null;
  account_status?: AzureAccountStatus;
  account_message?: string | null;
};
type AzureAccountStatus = 'signed_in' | 'session_expired' | 'not_signed_in' | 'unverified';
export type AzureStatus = {
  connected: boolean;
  session_expired: boolean;
  account_hint: string | null;
  last_synced_at: string | null;
  imported_orders_count: number;
  imported_lines_count: number;
  catalog_status?: 'reachable' | 'unreachable' | 'disabled';
  account_status?: Exclude<AzureAccountStatus, 'unverified'>;
};
export type AzureCartPushItem = {
  item_id: number;
  name: string | null;
  status: 'pushed' | 'updated' | 'skipped';
  reason: string | null;
  message: string | null;
  sku: string | null;
  cart_quantity: number | null;
  previous_quantity: number | null;
  product_url: string | null;
};
export type AzureCartPushResult = {
  order_id: string | null;
  order_created: boolean;
  cart_url: string;
  pushed: number;
  updated: number;
  skipped: number;
  message: string;
  items: AzureCartPushItem[];
};
export type SetupStatus = {
  ready: boolean;
  database: 'ok' | 'error';
  auth: {
    google_configured: boolean;
    dev_auth_enabled: boolean;
    allowed_emails_configured: boolean;
    secure_cookies: boolean;
  };
  providers: ProviderFields<ProviderCheck>;
};
export type ItemInput = {
  name: string; category: string; quantity: Decimal; price: Decimal | null;
  size: string | null; unit_price: Decimal | null;
};
export type Item = ItemInput & { id: number; simple_id: string; product_id: number | null; product_url?: string | null };
export type PhotoScanMode = 'pantry' | 'receipt';
export type ScannedItem = { name: string; quantity: Decimal; unit: string | null; category: string };
export type PhotoScanResponse = { items: ScannedItem[] };
export type BulkPantryItemInput = { name: string; quantity?: Decimal; unit?: string | null; category?: string };
export type GrocerySummary = {
  estimated_total: Decimal; categories: Record<string, Decimal>; unpriced_items: number;
};
export type Product = {
  product_id: number; provider: Provider; provider_product_id: string; description: string; category: string;
  price: Decimal | null; size: string | null; size_unit: string | null;
  unit_price: Decimal | null; stock_status: string;
  brand?: string | null; regular_price?: Decimal | null;
  sale_price?: Decimal | null; sale_quantity?: number | null;
  prime_price?: Decimal | null; prime_quantity?: number | null;
  product_url?: string | null;
};
export type Recommendation = { item: string; source: string | null; reason: string };
export type MealSuggestion = { name: string; ingredients: string[]; reason: string | null };
type RecipeDetails = { servings: string | null; instructions: string[] | null };
export type RecipePreview = RecipeDetails & {
  name: string; source: string; url: string | null; ingredients: { original: string; name: string }[];
};
export type RecipeInput = Partial<RecipeDetails> & { name: string; source?: string; url?: string | null; ingredients: string[] };
export type Recipe = Required<RecipeInput> & {
  id: number | null; score: number; found_ingredients: string[]; missing_ingredients: string[];
};
export type RecipeMissingToCartRequest = {
  selected_ingredients: string[]; add_to_grocery_list: boolean; sync_google_tasks: boolean; stores: StoreName[];
};
export type RecipeStoreItem = {
  ingredient: string; matched: boolean; product_id: number | null; provider_product_id: string | null;
  description: string | null; price: Decimal | null; size: string | null; unit_price: Decimal | null;
  stock_status: string | null; item_url: string;
};
export type RecipeMissingToCartResult = {
  recipe_id: number | null; recipe_name: string | null;
  found_ingredients: string[]; missing_ingredients: string[]; selected_ingredients: string[];
  added_to_grocery: string[]; already_in_grocery: string[];
  google_tasks_sync: { status: 'synced' | 'not_configured' | 'skipped' | 'failed'; message: string | null };
  stores: Array<{
    store: StoreName; display_name: string; catalog_available: boolean;
    action_type: 'cart_deep_link' | 'item_links'; cart_url: string; warning: string | null; items: RecipeStoreItem[];
  }>;
};
export type MealPlan = { id: number; scheduled_date: string; recipe: Recipe };
export type KeepLists = { pantry: string; grocery: string; mains: string };
export type KeepConfig = { configured: boolean; lists: KeepLists; mains: string[]; last_synced_at: string | null };
export type KeepRemoteList = { id: string; title: string };
export type KeepRemoteListsResponse = { lists: KeepRemoteList[] };
export type GoogleTasksConfig = {
  configured: boolean;
  connected: boolean;
  tasklist_id: string | null;
  tasklist_title: string | null;
  last_synced_at: string | null;
  redirect_uri: string;
};
export type GoogleTasksOAuthStart = { auth_url: string; redirect_uri: string };
export type GoogleTasksRemoteList = { id: string; title: string };
export type GoogleTasksRemoteListsResponse = { lists: GoogleTasksRemoteList[] };
export type GoogleTasksSyncResult = { status: 'synced' | 'not_configured'; message: string; last_synced_at: string | null };
export type GoogleTasksImportKeepInput = { keep_list_title?: string | null; remove_from_keep?: boolean };
export type GoogleTasksImportKeepResult = {
  status: 'transferred' | 'not_configured';
  message: string;
  keep_list_title: string;
  tasklist_id: string | null;
  tasklist_title: string | null;
  transferred: string[];
  skipped: string[];
  removed_from_keep: boolean;
};

export type GmailReceiptStatus = {
  configured: boolean;
  connected: boolean;
  scope_granted: boolean;
  last_synced_at: string | null;
  redirect_uri: string;
};
export type GmailOAuthStart = { auth_url: string; redirect_uri: string };
export type GmailReceiptSyncInput = { max_messages?: number; lookback_days?: number };
export type GmailReceiptSyncResult = {
  status: 'ok' | 'not_configured';
  scanned_messages: number;
  imported_receipts: number;
  skipped_receipts: number;
  items_added: number;
  items_updated: number;
  walmart_item_ids_captured: number;
  last_synced_at: string | null;
  message: string | null;
};

export type WalmartCartSkipReason = 'no_walmart_item_id' | 'invalid_quantity' | 'cart_limit';
type WalmartGroceryItem = { grocery_item_id: number; name: string };
export type WalmartGroceryCartResult = {
  cart_url: string | null;
  included_items: (WalmartGroceryItem & { us_item_id: string; quantity: number })[];
  skipped_items: (WalmartGroceryItem & { reason: WalmartCartSkipReason })[];
};

export class ApiError extends Error {
  constructor(readonly status: number, message: string, readonly code?: string) {
    super(message);
  }
}

export async function api<T>(path: string, method = 'GET', body?: unknown): Promise<T> {
  const response = await fetch('/api' + path, {
    method,
    credentials: 'include',
    ...(body instanceof FormData ? { body }
      : body === undefined ? {} : { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => null);
    const detail: unknown = error?.detail;
    if (detail && typeof detail === 'object' && 'message' in detail) {
      const code = 'code' in detail && typeof detail.code === 'string' ? detail.code : undefined;
      throw new ApiError(response.status, String(detail.message), code);
    }
    const message = typeof detail === 'string' ? detail
      : Array.isArray(detail) ? detail.map(({ loc, msg }) => [loc?.at(-1), msg].filter(Boolean).join(': ')).join('; ')
        : `Request failed (${response.status}).`;
    throw new ApiError(response.status, message);
  }
  return response.status === 204 ? undefined as T : response.json();
}

export function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : 'Something went wrong. Please try again.';
}

export function safeHttpsUrl(url?: string | null): string | null {
  if (!url) return null;
  try {
    const parsed = new URL(url);
    return parsed.protocol === 'https:' ? parsed.href : null;
  } catch {
    return null;
  }
}

export function safeAzureUrl(url?: string | null): string | null {
  const safeUrl = safeHttpsUrl(url);
  if (!safeUrl) return null;
  const { hostname } = new URL(safeUrl);
  return hostname === 'azurestandard.com' || hostname === 'www.azurestandard.com' ? safeUrl : null;
}

const currency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD' });
const unitCurrency = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 });
export const money = (value: Decimal) => currency.format(Number(value));
export const unitMoney = (value: Decimal) => unitCurrency.format(Number(value));
