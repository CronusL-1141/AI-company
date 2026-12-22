import { useQuery, useQueryClient } from '@tanstack/react-query';
import { ApiHttpError, apiFetch, apiFetchFile } from './client';
import { overviewQueries, readOnOpen, seriesQueries } from './usageSeries';
import type { APIListResponse, APIResponse } from '@/types';

export interface UsageImportProject {
  id: string;
  name: string;
  project_id: string | null;
  scope_id: string;
}

export interface UsageImportItem {
  computer_id: string;
  name: string;
  requests: number;
  first_bucket: string | null;
  last_bucket: string | null;
  exported_at: string;
  imported_at: string;
  complete: boolean;
  projects: UsageImportProject[];
}

export interface UsageImportResult {
  computer_id: string;
  name: string;
  added_requests: number;
  existing_requests: number;
}

interface UsageImportChange {
  name?: string;
  projects?: Record<string, string | null>;
}

const IMPORTS = '/api/usage/imports';
const importsQuery = { queryKey: ['usage', 'imports'] };

export async function listUsageImports(signal?: AbortSignal) {
  const computers: UsageImportItem[] = [];
  for (;;) {
    const page = await apiFetch<APIListResponse<UsageImportItem>>(
      `${IMPORTS}?offset=${computers.length}`, { signal },
    );
    computers.push(...page.data);
    if (computers.length >= page.total || page.data.length === 0) return computers;
  }
}

export function useUsageImports(enabled = true) {
  return useQuery({
    ...importsQuery,
    ...readOnOpen,
    enabled,
    retry: (count, error) => count < 1 && !(error instanceof ApiHttpError && error.status === 404),
    queryFn: ({ signal }) => listUsageImports(signal),
  });
}

/** Brings everything the usage page shows up to date: the numbers, and the computers they came from; `throwOnError` makes a failed read reject. */
export function useRefreshUsage() {
  const client = useQueryClient();
  return (options?: { throwOnError?: boolean }) => {
    // A range the page showed before is no longer up to date: it is read when somebody goes back to it.
    client.removeQueries({ ...overviewQueries, type: 'inactive' });
    return Promise.all([importsQuery, seriesQueries, overviewQueries].map((queries) => client.invalidateQueries(queries, options)));
  };
}

export async function uploadUsage(file: Blob, signal?: AbortSignal) {
  const { data } = await apiFetch<APIResponse<UsageImportResult>>(IMPORTS, {
    method: 'POST',
    body: file,
    headers: { 'Content-Type': 'application/octet-stream' },
    signal,
  });
  return data;
}

export async function changeUsageImport(id: string, change: UsageImportChange) {
  const { data } = await apiFetch<APIResponse<UsageImportItem>>(
    `${IMPORTS}/${encodeURIComponent(id)}`, { method: 'PATCH', body: JSON.stringify(change) },
  );
  return data;
}

export async function removeUsageImport(id: string) {
  const { data } = await apiFetch<APIResponse<UsageImportItem>>(
    `${IMPORTS}/${encodeURIComponent(id)}`, { method: 'DELETE' },
  );
  return data;
}

export async function downloadUsage() {
  const { blob, headers } = await apiFetchFile('/api/usage/export');
  const disposition = headers.get('Content-Disposition');
  const encoded = disposition?.match(/filename\*=utf-8''([^;]+)/i)?.[1];
  const plain = disposition?.match(/filename="([^"]+)"/i)?.[1];
  const omittedHeader = headers.get('X-Aiteam-Omitted-Requests');
  const omittedRequests = omittedHeader && /^\d+$/.test(omittedHeader) ? BigInt(omittedHeader) : 0n;
  return {
    blob,
    filename: (encoded ? decodeURIComponent(encoded) : plain) ?? 'aiteam-usage.jsonl.gz',
    omittedRequests,
  };
}
