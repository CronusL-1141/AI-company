import { ApiConnectionError, ApiHttpError } from '@/api/client';
import type { SessionLaunch } from '@/api/sessionLaunch';
import type { Translations } from '@/i18n';

type LaunchText = Translations['sessionLaunch'];

export function launchReason(t: LaunchText, reason: string, fallback = reason): string {
  const reasons: Record<string, string> = t.reasons;
  return Object.hasOwn(reasons, reason) ? reasons[reason] : fallback;
}

export function launchError(t: LaunchText, error: Error): string {
  if (error instanceof ApiConnectionError) return t.connectionLost;
  if (error instanceof ApiHttpError && error.detail && typeof error.detail === 'object' &&
      'reason' in error.detail && typeof error.detail.reason === 'string') {
    return launchReason(t, error.detail.reason, error.message);
  }
  return error.message;
}

export function launchSource(t: LaunchText, launch: SessionLaunch): string {
  const label = t.sources[launch.source];
  return launch.source_name ? `${launch.source_name} (${label})` : label;
}
