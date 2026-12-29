import { ApiError } from './api';

export function suggestionUnavailableMessage(failure: unknown, fallback: string) {
  if (!(failure instanceof ApiError) || failure.status !== 503) return null;
  const detail = failure.message.trim();
  const message = detail && detail !== 'Request failed (503).' ? detail
    : 'AI suggestions are unavailable. Configure a provider in Settings → AI / Vision Provider.';
  return `${message} You can still ${fallback}.`;
}
