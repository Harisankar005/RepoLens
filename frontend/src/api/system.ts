export interface LivenessResponse {
  status: "ok";
  service: string;
  version: string;
  phase: string;
  timestamp: string;
}

export interface DependencyCheckResult {
  name: string;
  status: "ok" | "error";
  latency_ms: number;
  detail: string | null;
  metadata: Record<string, unknown>;
}

export interface ReadinessResponse {
  status: "ready" | "not_ready";
  service: string;
  version: string;
  timestamp: string;
  checks: Record<string, DependencyCheckResult>;
}

export interface PhaseCapability {
  id: string;
  name: string;
  target_phase: string;
  status: "implemented" | "planned";
  summary: string;
}

export interface SchemaDiagnostics {
  alembic_revision: string | null;
  expected_revision: string;
  migrated: boolean;
}

export interface WorkerDiagnosticItem {
  worker_id: string;
  active_jobs: number;
  concurrency: number;
  updated_at: string;
}

export interface WorkerDiagnostics {
  active_workers: number;
  total_concurrency: number;
  workers: WorkerDiagnosticItem[];
}

export interface SystemInfoResponse {
  service: string;
  version: string;
  phase: string;
  environment: string;
  targets: Record<string, string>;
  integrations: Record<string, boolean>;
  capabilities: PhaseCapability[];
  schema_info?: SchemaDiagnostics;
  worker_info?: WorkerDiagnostics;
}

export interface SystemSnapshot {
  apiBaseUrl: string;
  liveness: LivenessResponse | null;
  readiness: ReadinessResponse | null;
  readinessHttpStatus: number | null;
  systemInfo: SystemInfoResponse | null;
  error: string | null;
}

const DEFAULT_API_BASE_URL = "http://localhost:8000";

export function getApiBaseUrl(): string {
  const configured = import.meta.env.VITE_API_BASE_URL;
  return (configured && configured.trim()) || DEFAULT_API_BASE_URL;
}

export async function fetchSystemSnapshot(signal?: AbortSignal): Promise<SystemSnapshot> {
  const apiBaseUrl = getApiBaseUrl().replace(/\/+$/, "");

  try {
    const [healthRes, readyRes, infoRes] = await Promise.all([
      fetch(`${apiBaseUrl}/health`, { signal }),
      fetch(`${apiBaseUrl}/ready`, { signal }),
      fetch(`${apiBaseUrl}/api/v1/system/info`, { signal }),
    ]);

    const liveness = healthRes.ok ? ((await healthRes.json()) as LivenessResponse) : null;
    const readiness =
      readyRes.ok || readyRes.status === 503
        ? ((await readyRes.json()) as ReadinessResponse)
        : null;
    const systemInfo = infoRes.ok ? ((await infoRes.json()) as SystemInfoResponse) : null;

    return {
      apiBaseUrl,
      liveness,
      readiness,
      readinessHttpStatus: readyRes.status,
      systemInfo,
      error: !healthRes.ok ? `Health probe returned HTTP ${healthRes.status}` : null,
    };
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    const message =
      err instanceof Error ? err.message : "Unable to reach the RepoLens API backend.";
    return {
      apiBaseUrl,
      liveness: null,
      readiness: null,
      readinessHttpStatus: null,
      systemInfo: null,
      error: message,
    };
  }
}
