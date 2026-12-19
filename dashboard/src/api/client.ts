/** Where the pages send their requests: the service that served them, unless the build names another. */
export const API_BASE = import.meta.env.VITE_API_URL || '';

export class ApiConnectionError extends Error {
  constructor() {
    super('OS API connection unavailable');
    this.name = 'ApiConnectionError';
  }
}

/** Preserve structured conflicts so task forms keep user input on a refused write. */
export class ApiHttpError extends Error {
  status: number;
  detail: unknown;

  constructor(status: number, detail: unknown) {
    super(typeof detail === 'string' ? detail :
      detail && typeof detail === 'object' && 'message' in detail ? String(detail.message) : 'API request failed');
    this.name = 'ApiHttpError';
    this.status = status;
    this.detail = detail;
  }
}

/** Where a refused write was refused: the API's safety block, when it sent one. */
export interface RefusalSafety {
  category?: string;
  pattern?: string;
  field?: string;
}

/**
 * A 2xx answer whose body says `success: false`: the API refused the write
 * without an HTTP error (the memo-style refusal, e.g. long text carrying an
 * invisible character). Nothing was stored, so callers must not treat it as done.
 */
export class ApiRefusedError extends Error {
  safety?: RefusalSafety;

  constructor(message: string, safety?: RefusalSafety) {
    super(message);
    this.name = 'ApiRefusedError';
    this.safety = safety;
  }
}

function refusal(body: Record<string, unknown>): ApiRefusedError {
  const safety = body.safety && typeof body.safety === 'object' ? (body.safety as RefusalSafety) : undefined;
  const data = body.data && typeof body.data === 'object' ? (body.data as Record<string, unknown>) : undefined;
  const reason = [body.error, body.detail, body.reason, data?.error]
    .find((value): value is string => typeof value === 'string' && value.length > 0);
  let message = reason ?? 'API request refused';
  // The finding already names the character; add it only when the text does not.
  if (safety?.pattern && !message.includes(safety.pattern)) message = `${message} (${safety.pattern})`;
  return new ApiRefusedError(message, safety);
}

export const WS_URL = import.meta.env.VITE_WS_URL || `ws://${window.location.host}/ws/events`;

// Project scope state — backs the ecosystem 项目筛选 (EcosystemProjectFilter via ProjectContext).
// The selected X-Project-Id is attached ONLY to /api/ecosystem requests (see apiFetch gate below),
// so the backend scopes ecosystem data WITHOUT scoping other endpoints (teams/tasks/reports/...).
// NOTE: this is NOT a global app switcher. The only UI that sets it is the ecosystem filter;
// do not surface a project switcher in global chrome (Header/Sidebar). See EcosystemProjectFilter.tsx.
let currentProjectPath: string | null = null;
let currentProjectId: string | null = null;

export function setCurrentProjectPath(path: string | null) {
  currentProjectPath = path;
}

export function setCurrentProjectId(id: string | null) {
  currentProjectId = id;
}

export function getCurrentProjectPath(): string | null {
  return currentProjectPath;
}

export function getCurrentProjectId(): string | null {
  return currentProjectId;
}

async function fetchResponse(path: string, options?: RequestInit): Promise<Response> {
  const projectHeaders: Record<string, string> = {};
  // Project scope is an ECOSYSTEM-ONLY filter — attach X-Project-Id/Dir ONLY to /api/ecosystem
  // requests. Attaching them globally (the original behavior) leaked the selected/persisted project
  // into every endpoint: e.g. /api/teams got scoped, so ProjectDetailPage's client-side
  // `project_id === projectId` filter matched nothing and ALL teams "disappeared". A stale pin in
  // localStorage was also unreachable once the switcher left the global Header — hence this hard gate.
  // (HTTP headers must be ISO-8859-1; CJK paths would crash fetch, so X-Project-Dir is ASCII-gated.)
  if (path.startsWith('/api/ecosystem')) {
    if (currentProjectPath && [...currentProjectPath].every((ch) => ch.charCodeAt(0) < 128)) {
      projectHeaders['X-Project-Dir'] = currentProjectPath;
    }
    if (currentProjectId) projectHeaders['X-Project-Id'] = currentProjectId;
  }

  const res = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...projectHeaders, ...options?.headers },
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: res.statusText }));
    throw new ApiHttpError(res.status, error.detail ?? error.error ?? 'API request failed');
  }
  return res;
}

export async function apiFetch<T>(path: string, options?: RequestInit): Promise<T> {
  try {
    const res = await fetchResponse(path, options);
    // The connection can also close after headers arrive, while reading JSON.
    const body = await res.json();
    if (body && typeof body === 'object' && !Array.isArray(body) && body.success === false) {
      throw refusal(body);
    }
    return body;
  } catch (error) {
    if (error instanceof TypeError) throw new ApiConnectionError();
    throw error;
  }
}

/** Download a file through the same API base and HTTP error handling as JSON requests. */
export async function apiFetchFile(path: string, options?: RequestInit) {
  try {
    const res = await fetchResponse(path, options);
    return { blob: await res.blob(), headers: res.headers };
  } catch (error) {
    if (error instanceof TypeError) throw new ApiConnectionError();
    throw error;
  }
}
