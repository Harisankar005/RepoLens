import { getApiBaseUrl } from "./system";

export interface DiffSummary {
  base_commit_sha?: string;
  target_commit_sha?: string;
  added_files?: number;
  modified_files?: number;
  deleted_files?: number;
  renamed_files?: number;
  unchanged_files?: number;
  reparsed_files?: number;
  reused_files?: number;
  reused_chunks?: number;
  recomputed_chunks?: number;
  added_paths?: string[];
  modified_paths?: string[];
  deleted_paths?: string[];
  renamed_paths?: string[];
}

export interface SnapshotSummary {
  id: string;
  repository_id: string;
  parent_snapshot_id?: string | null;
  commit_sha: string;
  branch_or_ref: string;
  status: string;
  indexing_mode?: "full" | "incremental" | "no_change" | string;
  fallback_reason?: string | null;
  diff_summary_json?: DiffSummary;
  parser_config_version: string;
  chunk_config: Record<string, unknown>;
  file_count: number;
  skipped_file_count: number;
  failed_file_count: number;
  chunk_count: number;
  symbol_count: number;
  graph_node_count?: number;
  graph_edge_count?: number;
  total_source_bytes: number;
  clone_duration_ms: number | null;
  parse_duration_ms: number | null;
  graph_recompute_duration_ms?: number | null;
  persist_duration_ms: number | null;
  retention_protected?: boolean;
  started_at: string;
  completed_at: string | null;
  created_at: string;
}

export interface JobSummary {
  id: string;
  repository_id: string;
  snapshot_id: string | null;
  base_snapshot_id?: string | null;
  requested_ref: string | null;
  resolved_commit_sha: string | null;
  base_commit_sha?: string | null;
  target_commit_sha?: string | null;
  indexing_mode?: "auto" | "full" | "incremental" | "no_change" | string;
  trigger_source?: "manual" | "webhook" | "scheduled" | string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled" | string;
  current_stage: string;
  attempt_count: number;
  max_attempts: number;
  cancel_requested: boolean;
  discovered_files: number;
  processed_files: number;
  produced_chunks: number;
  extracted_symbols: number;
  reused_files?: number;
  reparsed_files?: number;
  reused_chunks?: number;
  recomputed_chunks?: number;
  reused_embeddings?: number;
  fallback_reason?: string | null;
  coalesced_count?: number;
  elapsed_seconds: number;
  error_code: string | null;
  error_message: string | null;
  retryable: boolean;
  worker_id: string | null;
  heartbeat_at: string | null;
  next_retry_at: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface RepositorySummary {
  id: string;
  canonical_url: string;
  owner: string;
  name: string;
  default_branch: string | null;
  latest_snapshot_id: string | null;
  latest_snapshot: SnapshotSummary | null;
  latest_job: JobSummary | null;
  created_at: string;
  updated_at: string;
}

export interface LanguageStat {
  language: string;
  file_count: number;
  line_count: number;
  total_bytes: number;
}

export interface RepositorySubmissionResponse {
  repository: RepositorySummary;
  job: JobSummary;
  queue_dispatched: boolean;
}

export interface RepositoryDetailResponse {
  repository: RepositorySummary;
  language_distribution: LanguageStat[];
}

export interface PaginatedRepositoriesResponse {
  items: RepositorySummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface IndexedFileItem {
  id: string;
  snapshot_id: string;
  path: string;
  language: string;
  size_bytes: number;
  content_sha256: string;
  line_count: number;
  parse_status: string;
  parse_error: string | null;
  created_at: string;
}

export interface PaginatedFilesResponse {
  snapshot_id: string | null;
  items: IndexedFileItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface SymbolItem {
  id: string;
  snapshot_id: string;
  file_id: string;
  file_path: string;
  language: string;
  name: string;
  qualified_name: string;
  symbol_type: string;
  scope: string | null;
  signature: string | null;
  docstring: string | null;
  start_line: number;
  end_line: number;
  start_byte: number;
  end_byte: number;
  metadata: Record<string, unknown>;
  created_at: string;
}

export interface PaginatedSymbolsResponse {
  snapshot_id: string | null;
  items: SymbolItem[];
  total: number;
  limit: number;
  offset: number;
}

export interface PaginatedSnapshotsResponse {
  repository_id: string;
  latest_snapshot_id: string | null;
  items: SnapshotSummary[];
  total: number;
  limit: number;
  offset: number;
}

export interface SnapshotCleanupResponse {
  repository_id: string;
  deleted_snapshot_ids: string[];
  preserved_snapshot_ids: string[];
  deleted_count: number;
  preserved_count: number;
}

export interface WebhookDeliveryItem {
  id: string;
  delivery_id: string;
  event_type: string;
  repository_id: string | null;
  repository_full_name: string;
  branch_ref: string | null;
  before_sha: string | null;
  after_sha: string | null;
  commit_timestamp: string | null;
  signature_verified: boolean;
  status: string;
  status_reason: string | null;
  indexing_job_id: string | null;
  payload_json: Record<string, unknown>;
  received_at: string;
  processed_at: string | null;
}

export interface PaginatedWebhookDeliveriesResponse {
  repository_id: string;
  items: WebhookDeliveryItem[];
  total: number;
  limit: number;
  offset: number;
}

export class ApiRequestError extends Error {
  readonly status: number;
  readonly code: string;
  readonly details?: Record<string, unknown>;

  constructor(
    message: string,
    status: number,
    code = "request_failed",
    details?: Record<string, unknown>,
  ) {
    super(message);
    this.name = "ApiRequestError";
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

function baseUrl(): string {
  return getApiBaseUrl().replace(/\/+$/, "");
}

async function parseJsonOrThrow<T>(res: Response): Promise<T> {
  if (res.ok) {
    return (await res.json()) as T;
  }
  let message = `Request failed with HTTP ${res.status}`;
  let code = "http_error";
  let details: Record<string, unknown> | undefined;
  try {
    const body = (await res.json()) as {
      error?: { code?: string; message?: string; details?: Record<string, unknown> };
      detail?: string;
    };
    if (body.error?.message) {
      message = body.error.message;
      code = body.error.code ?? code;
      details = body.error.details;
    } else if (typeof body.detail === "string") {
      message = body.detail;
    }
  } catch {
    // Fallback to HTTP status message when error body is not JSON.
  }
  throw new ApiRequestError(message, res.status, code, details);
}

export async function submitRepository(
  url: string,
  branchOrRef?: string,
  signal?: AbortSignal,
): Promise<RepositorySubmissionResponse> {
  const res = await fetch(`${baseUrl()}/api/v1/repositories`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      url: url.trim(),
      branch_or_ref: branchOrRef?.trim() ? branchOrRef.trim() : null,
    }),
    signal,
  });
  return parseJsonOrThrow<RepositorySubmissionResponse>(res);
}

export async function listRepositories(
  params: { limit?: number; offset?: number; search?: string } = {},
  signal?: AbortSignal,
): Promise<PaginatedRepositoriesResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.search?.trim()) query.set("search", params.search.trim());
  const qs = query.toString();
  const res = await fetch(`${baseUrl()}/api/v1/repositories${qs ? `?${qs}` : ""}`, { signal });
  return parseJsonOrThrow<PaginatedRepositoriesResponse>(res);
}

export async function getRepositoryDetail(
  repoId: string,
  signal?: AbortSignal,
  snapshotId?: string,
): Promise<RepositoryDetailResponse> {
  const query = snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : "";
  const res = await fetch(`${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}${query}`, {
    signal,
  });
  return parseJsonOrThrow<RepositoryDetailResponse>(res);
}

export async function getRepositoryFiles(
  repoId: string,
  params: {
    limit?: number;
    offset?: number;
    language?: string;
    parseStatus?: string;
    pathPrefix?: string;
    snapshotId?: string;
  } = {},
  signal?: AbortSignal,
): Promise<PaginatedFilesResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.language) query.set("language", params.language);
  if (params.parseStatus) query.set("parse_status", params.parseStatus);
  if (params.pathPrefix?.trim()) query.set("path_prefix", params.pathPrefix.trim());
  if (params.snapshotId) query.set("snapshot_id", params.snapshotId);
  const qs = query.toString();
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/files${qs ? `?${qs}` : ""}`,
    { signal },
  );
  return parseJsonOrThrow<PaginatedFilesResponse>(res);
}

export async function getRepositorySymbols(
  repoId: string,
  params: {
    limit?: number;
    offset?: number;
    symbolType?: string;
    language?: string;
    q?: string;
    snapshotId?: string;
  } = {},
  signal?: AbortSignal,
): Promise<PaginatedSymbolsResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  if (params.symbolType) query.set("symbol_type", params.symbolType);
  if (params.language) query.set("language", params.language);
  if (params.q?.trim()) query.set("q", params.q.trim());
  if (params.snapshotId) query.set("snapshot_id", params.snapshotId);
  const qs = query.toString();
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/symbols${qs ? `?${qs}` : ""}`,
    { signal },
  );
  return parseJsonOrThrow<PaginatedSymbolsResponse>(res);
}

export async function reindexRepository(
  repoId: string,
  branchOrRef?: string,
  mode: "auto" | "full" = "auto",
  signal?: AbortSignal,
): Promise<RepositorySubmissionResponse> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/reindex`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        branch_or_ref: branchOrRef?.trim() ? branchOrRef.trim() : null,
        mode,
      }),
      signal,
    },
  );
  return parseJsonOrThrow<RepositorySubmissionResponse>(res);
}

export async function listRepositorySnapshots(
  repoId: string,
  params: { limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<PaginatedSnapshotsResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const qs = query.toString();
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/snapshots${qs ? `?${qs}` : ""}`,
    { signal },
  );
  return parseJsonOrThrow<PaginatedSnapshotsResponse>(res);
}

export async function protectRepositorySnapshot(
  repoId: string,
  snapshotId: string,
  protectedFlag: boolean,
): Promise<SnapshotSummary> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/snapshots/${encodeURIComponent(snapshotId)}/protect`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ protected: protectedFlag }),
    },
  );
  return parseJsonOrThrow<SnapshotSummary>(res);
}

export async function deleteRepositorySnapshot(
  repoId: string,
  snapshotId: string,
): Promise<void> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/snapshots/${encodeURIComponent(snapshotId)}`,
    { method: "DELETE" },
  );
  if (!res.ok) {
    await parseJsonOrThrow<never>(res);
  }
}

export async function cleanupRepositorySnapshots(
  repoId: string,
  params: { retention_count?: number; max_age_days?: number } = {},
): Promise<SnapshotCleanupResponse> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/snapshots/cleanup`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(params),
    },
  );
  return parseJsonOrThrow<SnapshotCleanupResponse>(res);
}

export async function listRepositoryWebhooks(
  repoId: string,
  params: { limit?: number; offset?: number } = {},
  signal?: AbortSignal,
): Promise<PaginatedWebhookDeliveriesResponse> {
  const query = new URLSearchParams();
  if (params.limit !== undefined) query.set("limit", String(params.limit));
  if (params.offset !== undefined) query.set("offset", String(params.offset));
  const qs = query.toString();
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/webhooks${qs ? `?${qs}` : ""}`,
    { signal },
  );
  return parseJsonOrThrow<PaginatedWebhookDeliveriesResponse>(res);
}

export async function getIndexingJob(jobId: string, signal?: AbortSignal): Promise<JobSummary> {
  const res = await fetch(`${baseUrl()}/api/v1/jobs/${encodeURIComponent(jobId)}`, { signal });
  return parseJsonOrThrow<JobSummary>(res);
}

export async function cancelIndexingJob(
  jobId: string,
  signal?: AbortSignal,
): Promise<JobSummary> {
  const res = await fetch(`${baseUrl()}/api/v1/jobs/${encodeURIComponent(jobId)}/cancel`, {
    method: "POST",
    signal,
  });
  return parseJsonOrThrow<JobSummary>(res);
}
