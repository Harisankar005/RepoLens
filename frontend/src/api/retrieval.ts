import { ApiRequestError } from "./repositories";
import { getApiBaseUrl } from "./system";

export type RetrievalMode = "hybrid" | "dense" | "lexical";
export type VectorSearchMode = "hnsw" | "exact";
export type EmbeddingReadinessStatus =
  | "not_started"
  | "in_progress"
  | "ready"
  | "partial"
  | "failed";

export interface EmbeddingJobSummary {
  id: string;
  repository_id: string;
  snapshot_id: string;
  model_name: string;
  dimensions: number;
  config_version: string;
  status: string;
  current_stage: string;
  attempt_count: number;
  max_attempts: number;
  cancel_requested: boolean;
  total_chunks: number;
  eligible_chunks: number;
  embedded_chunks: number;
  unique_inputs: number;
  cache_hits: number;
  provider_requests: number;
  total_tokens: number;
  estimated_cost_usd: number;
  elapsed_seconds: number;
  error_code: string | null;
  error_message: string | null;
  retryable: boolean;
  worker_id: string | null;
  started_at: string | null;
  completed_at: string | null;
  created_at: string;
  updated_at: string;
}

export interface EmbeddingJobSubmissionResponse {
  repository_id: string;
  snapshot_id: string;
  job: EmbeddingJobSummary;
  queue_dispatched: boolean;
}

export interface EmbeddingStatusResponse {
  repository_id: string;
  indexing_ready: boolean;
  latest_snapshot_id: string | null;
  snapshot_id: string | null;
  commit_sha: string | null;
  embedding_ready: boolean;
  embedding_status: EmbeddingReadinessStatus;
  provider_name: string;
  model_name: string;
  dimensions: number;
  config_version: string;
  total_chunks: number;
  embedded_chunks: number;
  last_error_code: string | null;
  last_error_message: string | null;
  ready_at: string | null;
  latest_job: EmbeddingJobSummary | null;
}

export interface SearchResultItem {
  chunk_id: string;
  snapshot_id: string;
  file_id: string;
  file_path: string;
  language: string;
  chunk_type: string;
  qualified_name: string | null;
  start_line: number;
  end_line: number;
  source_text: string;
  char_count: number;
  dense_rank: number | null;
  dense_score: number | null;
  lexical_rank: number | null;
  lexical_score: number | null;
  lexical_ts_score: number | null;
  lexical_trgm_score: number | null;
  lexical_exact_match: boolean;
  rrf_score: number | null;
  fused_rank: number | null;
  retrieval_sources: string[];
  github_url: string;
}

export interface SearchResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  mode: RetrievalMode;
  vector_search_mode: VectorSearchMode;
  rrf_k: number;
  model_name: string | null;
  dimensions: number | null;
  config_version: string | null;
  query_embedding_ms: number;
  dense_db_ms: number;
  lexical_db_ms: number;
  fusion_ms: number;
  total_ms: number;
  dense_candidate_count: number;
  lexical_candidate_count: number;
  hnsw_fallback_used: boolean;
  items: SearchResultItem[];
}

export interface CitationItem {
  evidence_id: string;
  chunk_id: string;
  snapshot_id: string;
  repository_id: string;
  commit_sha: string;
  file_path: string;
  language: string;
  qualified_name: string | null;
  start_line: number;
  end_line: number;
  source_excerpt: string;
  github_url: string;
}

export interface GenerationUsageItem {
  input_tokens: number;
  output_tokens: number;
  total_tokens: number;
  reported_by_provider: boolean;
}

export interface AskResponse {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  question: string;
  answer: string;
  insufficient_evidence: boolean;
  grounding_status: "verified" | "repaired_verified" | "insufficient_evidence";
  repair_applied: boolean;
  citations: CitationItem[];
  retrieved_chunks: SearchResultItem[];
  model_name: string;
  usage: GenerationUsageItem;
  retrieval_ms: number;
  generation_ms: number;
  total_ms: number;
}

export interface ChunkDetailResponse {
  chunk_id: string;
  snapshot_id: string;
  repository_id: string;
  commit_sha: string;
  file_id: string;
  file_path: string;
  language: string;
  chunk_type: string;
  qualified_name: string | null;
  start_line: number;
  end_line: number;
  source_text: string;
  context_before: string | null;
  context_after: string | null;
  context_start_line: number;
  context_end_line: number;
  context_before_end_line?: number | null;
  context_after_start_line?: number | null;
  github_url: string;
}

export interface StreamRetrievalPayload {
  repository_id: string;
  snapshot_id: string;
  commit_sha: string;
  mode: RetrievalMode;
  retrieval_ms: number;
  chunks: Array<{
    evidence_id: string | null;
    chunk_id: string;
    file_path: string;
    language: string;
    chunk_type: string;
    qualified_name: string | null;
    start_line: number;
    end_line: number;
    dense_rank: number | null;
    dense_score: number | null;
    lexical_rank: number | null;
    lexical_score: number | null;
    rrf_score: number | null;
    fused_rank: number | null;
    retrieval_sources: string[];
    github_url: string | null;
  }>;
}

export interface StreamCitationsPayload {
  citations: CitationItem[];
  insufficient_evidence: boolean;
  grounding_status: "verified" | "repaired_verified" | "insufficient_evidence";
  repair_applied: boolean;
}

export interface StreamDonePayload {
  answer: string;
  insufficient_evidence: boolean;
  grounding_status: "verified" | "repaired_verified" | "insufficient_evidence";
  repair_applied: boolean;
  model_name: string;
  usage: GenerationUsageItem;
  latency_ms: {
    retrieval_ms: number;
    generation_ms: number;
    total_ms: number;
  };
}

export interface StreamAskHandlers {
  onRetrieval?: (payload: StreamRetrievalPayload) => void;
  onDelta?: (deltaText: string) => void;
  onCitations?: (payload: StreamCitationsPayload) => void;
  onDone?: (payload: StreamDonePayload) => void;
  onError?: (payload: { code: string; message: string }) => void;
}

function baseUrl(): string {
  return getApiBaseUrl().replace(/\/+$/, "");
}

async function parseResponse<T>(res: Response): Promise<T> {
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
    // Non-JSON error body fallback.
  }
  throw new ApiRequestError(message, res.status, code, details);
}

export async function triggerRepositoryEmbedding(
  repoId: string,
  snapshotId?: string,
  signal?: AbortSignal,
): Promise<EmbeddingJobSubmissionResponse> {
  const res = await fetch(`${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/embed`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(snapshotId ? { snapshot_id: snapshotId } : {}),
    signal,
  });
  return parseResponse<EmbeddingJobSubmissionResponse>(res);
}

export async function getEmbeddingStatus(
  repoId: string,
  snapshotId?: string,
  signal?: AbortSignal,
): Promise<EmbeddingStatusResponse> {
  const qs = snapshotId ? `?snapshot_id=${encodeURIComponent(snapshotId)}` : "";
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/embedding-status${qs}`,
    { signal },
  );
  return parseResponse<EmbeddingStatusResponse>(res);
}

export async function cancelEmbeddingJob(
  jobId: string,
  signal?: AbortSignal,
): Promise<EmbeddingJobSummary> {
  const res = await fetch(
    `${baseUrl()}/api/v1/embedding-jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: "POST", signal },
  );
  return parseResponse<EmbeddingJobSummary>(res);
}

export async function searchRepository(
  repoId: string,
  params: {
    query: string;
    mode: RetrievalMode;
    top_k?: number;
    vector_search_mode?: VectorSearchMode;
    language?: string;
    path_prefix?: string;
    symbol_type?: string;
    snapshot_id?: string;
  },
  signal?: AbortSignal,
): Promise<SearchResponse> {
  const res = await fetch(`${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/search`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      query: params.query.trim(),
      mode: params.mode,
      top_k: params.top_k ?? 10,
      vector_search_mode: params.vector_search_mode ?? "hnsw",
      language: params.language || null,
      path_prefix: params.path_prefix?.trim() || null,
      symbol_type: params.symbol_type || null,
      snapshot_id: params.snapshot_id || null,
    }),
    signal,
  });
  return parseResponse<SearchResponse>(res);
}

export async function getChunkDetail(
  repoId: string,
  chunkId: string,
  signal?: AbortSignal,
): Promise<ChunkDetailResponse> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/chunks/${encodeURIComponent(chunkId)}`,
    { signal },
  );
  return parseResponse<ChunkDetailResponse>(res);
}

export async function streamAskRepository(
  repoId: string,
  params: {
    question: string;
    mode: RetrievalMode;
    top_k?: number;
    language?: string;
    path_prefix?: string;
    snapshot_id?: string;
  },
  handlers: StreamAskHandlers,
  signal?: AbortSignal,
): Promise<void> {
  const res = await fetch(
    `${baseUrl()}/api/v1/repositories/${encodeURIComponent(repoId)}/ask/stream`,
    {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Accept: "text/event-stream",
      },
      body: JSON.stringify({
        question: params.question.trim(),
        mode: params.mode,
        top_k: params.top_k ?? 8,
        language: params.language || null,
        path_prefix: params.path_prefix?.trim() || null,
        snapshot_id: params.snapshot_id || null,
      }),
      signal,
    },
  );

  if (!res.ok) {
    await parseResponse<never>(res);
  }
  if (!res.body) {
    throw new ApiRequestError("Streaming response body was unavailable.", 502, "stream_missing");
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let terminal = false;

  const processFrame = (frame: string) => {
    if (terminal) return;
    const lines = frame.split(/\r?\n/);
    let eventName = "message";
    const dataParts: string[] = [];
    for (const line of lines) {
      if (line.startsWith("event:")) {
        eventName = line.slice(6).trim();
      } else if (line.startsWith("data:")) {
        dataParts.push(line.slice(5).trimStart());
      }
    }
    if (dataParts.length === 0) return;
    const parsed = JSON.parse(dataParts.join("\n")) as Record<string, unknown>;
    if (eventName === "retrieval") {
      handlers.onRetrieval?.(parsed as unknown as StreamRetrievalPayload);
    } else if (eventName === "delta") {
      handlers.onDelta?.(String(parsed.text ?? ""));
    } else if (eventName === "citations") {
      handlers.onCitations?.(parsed as unknown as StreamCitationsPayload);
    } else if (eventName === "done") {
      terminal = true;
      handlers.onDone?.(parsed as unknown as StreamDonePayload);
    } else if (eventName === "error") {
      terminal = true;
      handlers.onError?.({
        code: String(parsed.code ?? "stream_error"),
        message: String(parsed.message ?? "Streaming failed."),
      });
    }
  };

  try {
    while (!terminal) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      let separator = /\r?\n\r?\n/.exec(buffer);
      while (separator && !terminal) {
        const rawFrame = buffer.slice(0, separator.index);
        buffer = buffer.slice(separator.index + separator[0].length);
        if (rawFrame.trim()) processFrame(rawFrame);
        separator = /\r?\n\r?\n/.exec(buffer);
      }
    }
    if (!terminal) {
      throw new ApiRequestError("Answer stream ended before completion.", 502, "stream_incomplete");
    }
  } finally {
    await reader.cancel().catch(() => undefined);
    reader.releaseLock();
  }
}
