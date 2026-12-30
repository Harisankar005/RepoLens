import { useCallback, useEffect, useId, useState } from "react";
import {
  AlertTriangle,
  Code2,
  Cpu,
  ExternalLink,
  FileCode2,
  GitFork,
  Layers,
  Loader2,
  MessageSquareText,
  Search,
} from "lucide-react";

import {
  getRepositoryDetail,
  getRepositoryFiles,
  getRepositorySymbols,
  type IndexedFileItem,
  type RepositoryDetailResponse,
  type SymbolItem,
} from "../api/repositories";
import {
  cancelEmbeddingJob,
  type EmbeddingStatusResponse,
  getEmbeddingStatus,
  triggerRepositoryEmbedding,
} from "../api/retrieval";
import { AskCodebasePanel } from "./AskCodebasePanel";
import { CodeSearchPanel } from "./CodeSearchPanel";
import { DependencyGraphPanel } from "./DependencyGraphPanel";
import { StatusBadge } from "./StatusBadge";

interface RepositoryDetailPanelProps {
  repoId: string;
  refreshToken: number;
}

const PAGE_SIZE = 25;

function formatBytes(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KiB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MiB`;
}

export function RepositoryDetailPanel({ repoId, refreshToken }: RepositoryDetailPanelProps) {
  const headingId = useId();
  const filesTabId = useId();
  const symbolsTabId = useId();
  const graphTabId = useId();
  const searchTabId = useId();
  const askTabId = useId();

  const [detail, setDetail] = useState<RepositoryDetailResponse | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<"files" | "symbols" | "graph" | "search" | "ask">(
    "files",
  );

  // Embedding status state
  const [embeddingStatus, setEmbeddingStatus] = useState<EmbeddingStatusResponse | null>(null);
  const [embeddingActionPending, setEmbeddingActionPending] = useState(false);
  const [embeddingActionError, setEmbeddingActionError] = useState<string | null>(null);

  // Files state
  const [files, setFiles] = useState<IndexedFileItem[]>([]);
  const [filesTotal, setFilesTotal] = useState(0);
  const [filesOffset, setFilesOffset] = useState(0);
  const [fileLangFilter, setFileLangFilter] = useState("");
  const [filePrefixFilter, setFilePrefixFilter] = useState("");

  // Symbols state
  const [symbols, setSymbols] = useState<SymbolItem[]>([]);
  const [symbolsTotal, setSymbolsTotal] = useState(0);
  const [symbolsOffset, setSymbolsOffset] = useState(0);
  const [symbolTypeFilter, setSymbolTypeFilter] = useState("");
  const [symbolQuery, setSymbolQuery] = useState("");

  useEffect(() => {
    setFilesOffset(0);
    setSymbolsOffset(0);
  }, [repoId]);

  const loadDetail = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const res = await getRepositoryDetail(repoId, signal);
        setDetail(res);
        setDetailError(null);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setDetailError(err instanceof Error ? err.message : "Failed to load repository details.");
      }
    },
    [repoId],
  );

  const loadEmbeddingStatus = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const res = await getEmbeddingStatus(repoId, undefined, signal);
        setEmbeddingStatus(res);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    },
    [repoId],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadDetail(controller.signal);
    void loadEmbeddingStatus(controller.signal);
    return () => controller.abort();
  }, [loadDetail, loadEmbeddingStatus, refreshToken]);

  const embeddingJobActive =
    embeddingStatus?.latest_job?.status === "queued" ||
    embeddingStatus?.latest_job?.status === "running";

  useEffect(() => {
    if (!embeddingJobActive) return;
    const controller = new AbortController();
    const timer = window.setInterval(() => {
      void loadEmbeddingStatus(controller.signal);
    }, 1500);
    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [embeddingJobActive, loadEmbeddingStatus]);

  async function handleStartEmbedding() {
    setEmbeddingActionPending(true);
    setEmbeddingActionError(null);
    try {
      await triggerRepositoryEmbedding(repoId);
      await loadEmbeddingStatus();
    } catch (err) {
      setEmbeddingActionError(
        err instanceof Error ? err.message : "Failed to start embedding job.",
      );
    } finally {
      setEmbeddingActionPending(false);
    }
  }

  async function handleCancelEmbedding(jobId: string) {
    setEmbeddingActionPending(true);
    setEmbeddingActionError(null);
    try {
      await cancelEmbeddingJob(jobId);
      await loadEmbeddingStatus();
    } catch (err) {
      setEmbeddingActionError(
        err instanceof Error ? err.message : "Failed to cancel embedding job.",
      );
    } finally {
      setEmbeddingActionPending(false);
    }
  }

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const res = await getRepositoryFiles(
          repoId,
          {
            limit: PAGE_SIZE,
            offset: filesOffset,
            language: fileLangFilter || undefined,
            pathPrefix: filePrefixFilter || undefined,
          },
          controller.signal,
        );
        setFiles(res.items);
        setFilesTotal(res.total);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    })();
    return () => controller.abort();
  }, [repoId, filesOffset, fileLangFilter, filePrefixFilter, refreshToken]);

  useEffect(() => {
    const controller = new AbortController();
    void (async () => {
      try {
        const res = await getRepositorySymbols(
          repoId,
          {
            limit: PAGE_SIZE,
            offset: symbolsOffset,
            symbolType: symbolTypeFilter || undefined,
            q: symbolQuery || undefined,
          },
          controller.signal,
        );
        setSymbols(res.items);
        setSymbolsTotal(res.total);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    })();
    return () => controller.abort();
  }, [repoId, symbolsOffset, symbolTypeFilter, symbolQuery, refreshToken]);

  if (detailError) {
    return (
      <section aria-labelledby={headingId} className="surface-card rounded-xl p-6">
        <h2 id={headingId} className="text-lg font-semibold">
          Repository Details
        </h2>
        <div role="alert" className="mt-4 flex items-center gap-2 text-sm text-rose-700 dark:text-rose-400">
          <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{detailError}</span>
        </div>
      </section>
    );
  }

  if (!detail) {
    return (
      <section aria-labelledby={headingId} className="surface-card rounded-xl p-6">
        <h2 id={headingId} className="text-lg font-semibold">
          Loading Repository Details…
        </h2>
      </section>
    );
  }

  const { repository, language_distribution: languages } = detail;
  const snap = repository.latest_snapshot;
  const job = repository.latest_job;
  const totalLangFiles = languages.reduce((acc, item) => acc + item.file_count, 0);

  const indexingDurationSec =
    snap && snap.completed_at
      ? ((new Date(snap.completed_at).getTime() - new Date(snap.started_at).getTime()) / 1000).toFixed(2)
      : null;

  return (
    <section
      id="repository-detail"
      aria-labelledby={headingId}
      className="surface-card rounded-xl p-6"
    >
      <div className="flex flex-wrap items-start justify-between gap-4 border-b border-current/10 pb-4">
        <div>
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 id={headingId} className="font-mono text-lg font-semibold">
              {repository.owner}/{repository.name}
            </h2>
            {job && <StatusBadge status={job.status} />}
          </div>
          <a
            href={repository.canonical_url}
            target="_blank"
            rel="noreferrer"
            className="text-secondary mt-1 inline-flex items-center gap-1 font-mono text-xs hover:underline"
          >
            <span>{repository.canonical_url}</span>
            <ExternalLink className="h-3 w-3" aria-hidden="true" />
          </a>
        </div>

        {snap && (
          <div className="text-secondary space-y-1 text-right font-mono text-xs">
            <p>
              Commit: <strong className="text-inherit">{snap.commit_sha}</strong>
            </p>
            <p>
              Ref: {snap.branch_or_ref} · Config: {snap.parser_config_version}
            </p>
          </div>
        )}
      </div>

      {job && (job.status === "queued" || job.status === "running") && (
        <div className="surface-muted mt-4 rounded-lg p-4">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs font-semibold">
            <span>
              Pipeline Stage: <code className="font-mono">{job.current_stage}</code>
            </span>
            <span className="font-mono">
              {job.processed_files}/{job.discovered_files} files · {job.produced_chunks} chunks ·{" "}
              {job.extracted_symbols} symbols · {job.elapsed_seconds.toFixed(1)}s
            </span>
          </div>
          <progress
            className="mt-2 h-2 w-full"
            max={Math.max(1, job.discovered_files)}
            value={job.processed_files}
            aria-label="Indexing file progress"
          />
        </div>
      )}

      {job && job.status === "failed" && job.error_message && (
        <div
          role="alert"
          className="mt-4 flex items-start gap-2.5 rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-sm"
        >
          <AlertTriangle
            className="mt-0.5 h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400"
            aria-hidden="true"
          />
          <div>
            <p className="font-semibold">Latest Indexing Attempt Failed ({job.error_code ?? "error"})</p>
            <p className="text-secondary mt-0.5 text-xs">{job.error_message}</p>
          </div>
        </div>
      )}

      {snap ? (
        <>
          <div className="mt-5 grid gap-3 sm:grid-cols-2 lg:grid-cols-5">
            <div className="surface-muted rounded-lg p-3.5">
              <p className="text-secondary text-xs uppercase tracking-wider">Indexed Files</p>
              <p className="mt-1 font-mono text-xl font-bold">{snap.file_count}</p>
              <p className="text-secondary text-xs">
                {snap.skipped_file_count} skipped · {snap.failed_file_count} failed
              </p>
            </div>
            <div className="surface-muted rounded-lg p-3.5">
              <p className="text-secondary text-xs uppercase tracking-wider">AST Chunks</p>
              <p className="mt-1 font-mono text-xl font-bold">{snap.chunk_count}</p>
              <p className="text-secondary text-xs">{formatBytes(snap.total_source_bytes)} source</p>
            </div>
            <div className="surface-muted rounded-lg p-3.5">
              <p className="text-secondary text-xs uppercase tracking-wider">Symbols</p>
              <p className="mt-1 font-mono text-xl font-bold">{snap.symbol_count}</p>
              <p className="text-secondary text-xs">Functions, classes &amp; types</p>
            </div>
            <div className="surface-muted rounded-lg p-3.5">
              <p className="text-secondary text-xs uppercase tracking-wider">Snapshot Duration</p>
              <p className="mt-1 font-mono text-xl font-bold">
                {indexingDurationSec ? `${indexingDurationSec}s` : "—"}
              </p>
              <p className="text-secondary text-xs">
                Parse {snap.parse_duration_ms ? `${(snap.parse_duration_ms / 1000).toFixed(2)}s` : "—"}
              </p>
            </div>
            <div className="surface-muted rounded-lg p-3.5">
              <p className="text-secondary text-xs uppercase tracking-wider">Languages</p>
              <p className="mt-1 font-mono text-xl font-bold">{languages.length}</p>
              <p className="text-secondary text-xs">
                {languages[0] ? `Primary: ${languages[0].language}` : "None"}
              </p>
            </div>
          </div>

          {languages.length > 0 && (
            <div className="mt-5">
              <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                <Layers className="h-4 w-4" aria-hidden="true" />
                <span>Language Distribution</span>
              </h3>
              <ul className="mt-2.5 grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
                {languages.map((lang) => {
                  const pct = totalLangFiles > 0 ? Math.round((lang.file_count / totalLangFiles) * 100) : 0;
                  return (
                    <li key={lang.language} className="surface-muted rounded-lg p-3 text-xs">
                      <div className="flex items-center justify-between font-semibold">
                        <span className="font-mono">{lang.language}</span>
                        <span>
                          {lang.file_count} files ({pct}%)
                        </span>
                      </div>
                      <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-current/15">
                        <div
                          className="h-full bg-sky-600 dark:bg-sky-400"
                          style={{ width: `${Math.max(3, pct)}%` }}
                        />
                      </div>
                      <p className="text-secondary mt-1 font-mono">
                        {lang.line_count} lines · {formatBytes(lang.total_bytes)}
                      </p>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          {embeddingStatus && (
            <div className="surface-muted mt-5 rounded-lg p-4">
              <div className="flex flex-wrap items-center justify-between gap-3">
                <div>
                  <div className="flex flex-wrap items-center gap-2">
                    <Cpu className="h-4 w-4 text-sky-600 dark:text-sky-400" aria-hidden="true" />
                    <h3 className="text-sm font-semibold">Embedding Readiness</h3>
                    <StatusBadge status={embeddingStatus.embedding_status} />
                  </div>
                  <p className="text-secondary mt-1 font-mono text-xs">
                    Model: {embeddingStatus.model_name} ({embeddingStatus.dimensions}d ·{" "}
                    {embeddingStatus.config_version}) · {embeddingStatus.embedded_chunks}/
                    {embeddingStatus.total_chunks} chunks embedded
                  </p>
                  {embeddingStatus.latest_job && (
                    <p className="text-secondary mt-0.5 font-mono text-xs">
                      Unique inputs: {embeddingStatus.latest_job.unique_inputs} · Cache hits:{" "}
                      {embeddingStatus.latest_job.cache_hits} · Requests:{" "}
                      {embeddingStatus.latest_job.provider_requests} · Tokens:{" "}
                      {embeddingStatus.latest_job.total_tokens}
                    </p>
                  )}
                </div>

                <div className="flex items-center gap-2">
                  {embeddingJobActive && embeddingStatus.latest_job ? (
                    <button
                      type="button"
                      disabled={embeddingActionPending}
                      onClick={() => void handleCancelEmbedding(embeddingStatus.latest_job!.id)}
                      className="surface-card inline-flex min-h-10 items-center gap-1.5 rounded-md border border-rose-500/40 px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-500/10 disabled:opacity-50 dark:text-rose-400"
                    >
                      <span>Cancel Embedding</span>
                    </button>
                  ) : (
                    <button
                      type="button"
                      disabled={
                        embeddingActionPending ||
                        !embeddingStatus.indexing_ready ||
                        embeddingStatus.embedding_ready
                      }
                      onClick={() => void handleStartEmbedding()}
                      className="inline-flex min-h-10 items-center gap-1.5 rounded-md bg-sky-700 px-3.5 py-1.5 text-xs font-semibold text-white hover:bg-sky-800 disabled:opacity-50 dark:bg-sky-500 dark:text-slate-950 dark:hover:bg-sky-400"
                    >
                      {embeddingActionPending && (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                      )}
                      <span>
                        {embeddingStatus.embedding_ready
                          ? "Embeddings Up to Date"
                          : embeddingStatus.embedding_status === "partial" ||
                              embeddingStatus.embedding_status === "failed"
                            ? "Resume Embeddings"
                            : "Generate Embeddings"}
                      </span>
                    </button>
                  )}
                </div>
              </div>

              {embeddingJobActive && embeddingStatus.total_chunks > 0 && (
                <progress
                  className="mt-3 h-2 w-full"
                  max={Math.max(1, embeddingStatus.total_chunks)}
                  value={embeddingStatus.embedded_chunks}
                  aria-label="Embedding generation progress"
                />
              )}

              {(embeddingActionError || embeddingStatus.last_error_message) && (
                <div
                  role="alert"
                  className="mt-2.5 flex items-start gap-2 text-xs text-rose-700 dark:text-rose-400"
                >
                  <AlertTriangle className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                  <span>{embeddingActionError ?? embeddingStatus.last_error_message}</span>
                </div>
              )}
            </div>
          )}

          {/* Accessible Tabs for Files, Symbols, Code Search & Ask Codebase */}
          <div className="mt-6">
            <div
              role="tablist"
              aria-label="Snapshot explorers and RAG tools"
              className="flex gap-1 overflow-x-auto border-b border-current/15"
            >
              <button
                type="button"
                id={filesTabId}
                role="tab"
                aria-selected={activeTab === "files"}
                onClick={() => setActiveTab("files")}
                onKeyDown={(e) => {
                  if (e.key === "ArrowRight") setActiveTab("symbols");
                  if (e.key === "ArrowLeft") setActiveTab("ask");
                }}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <FileCode2 className="h-4 w-4" aria-hidden="true" />
                <span>Files ({filesTotal})</span>
              </button>
              <button
                type="button"
                id={symbolsTabId}
                role="tab"
                aria-selected={activeTab === "symbols"}
                onClick={() => setActiveTab("symbols")}
                onKeyDown={(e) => {
                  if (e.key === "ArrowLeft") setActiveTab("files");
                  if (e.key === "ArrowRight") setActiveTab("graph");
                }}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <Code2 className="h-4 w-4" aria-hidden="true" />
                <span>Symbols ({symbolsTotal})</span>
              </button>
              <button
                type="button"
                id={graphTabId}
                role="tab"
                aria-selected={activeTab === "graph"}
                onClick={() => setActiveTab("graph")}
                onKeyDown={(e) => {
                  if (e.key === "ArrowLeft") setActiveTab("symbols");
                  if (e.key === "ArrowRight") setActiveTab("search");
                }}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <GitFork className="h-4 w-4" aria-hidden="true" />
                <span>Dependency Graph</span>
              </button>
              <button
                type="button"
                id={searchTabId}
                role="tab"
                aria-selected={activeTab === "search"}
                onClick={() => setActiveTab("search")}
                onKeyDown={(e) => {
                  if (e.key === "ArrowLeft") setActiveTab("graph");
                  if (e.key === "ArrowRight") setActiveTab("ask");
                }}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <Search className="h-4 w-4" aria-hidden="true" />
                <span>Code Search</span>
              </button>
              <button
                type="button"
                id={askTabId}
                role="tab"
                aria-selected={activeTab === "ask"}
                onClick={() => setActiveTab("ask")}
                onKeyDown={(e) => {
                  if (e.key === "ArrowLeft") setActiveTab("search");
                  if (e.key === "ArrowRight") setActiveTab("files");
                }}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <MessageSquareText className="h-4 w-4" aria-hidden="true" />
                <span>Ask Codebase</span>
              </button>
            </div>

            {/* Files Explorer Tab Panel */}
            <div role="tabpanel" aria-labelledby={filesTabId} hidden={activeTab !== "files"}>
              <div className="pt-4">
                <div role="search">
                  <div className="mb-3 flex flex-wrap gap-3">
                    <div className="flex flex-col gap-1">
                      <label htmlFor="file-prefix-filter" className="text-xs font-medium">
                        Filter by Path Prefix
                      </label>
                      <input
                        id="file-prefix-filter"
                        type="search"
                        value={filePrefixFilter}
                        onChange={(e) => {
                          setFilePrefixFilter(e.target.value);
                          setFilesOffset(0);
                        }}
                        placeholder="e.g. src/"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        className="surface-muted min-h-10 rounded-md px-3 py-1.5 text-xs"
                      />
                    </div>
                    <div className="flex flex-col gap-1">
                      <label htmlFor="file-lang-filter" className="text-xs font-medium">
                        Language
                      </label>
                      <select
                        id="file-lang-filter"
                        value={fileLangFilter}
                        onChange={(e) => {
                          setFileLangFilter(e.target.value);
                          setFilesOffset(0);
                        }}
                        className="surface-muted min-h-10 rounded-md px-3 py-1.5 text-xs"
                      >
                        <option value="">All languages</option>
                        {languages.map((lang) => (
                          <option key={lang.language} value={lang.language}>
                            {lang.language} ({lang.file_count})
                          </option>
                        ))}
                      </select>
                    </div>
                  </div>
                </div>

                <div
                  tabIndex={0}
                  role="region"
                  aria-label="Indexed files table"
                  className="table-wrapper"
                >
                  <table className="data-table">
                    <caption className="visually-hidden">
                      Indexed source files in the latest snapshot
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Path</th>
                        <th scope="col">Language</th>
                        <th scope="col">Lines</th>
                        <th scope="col">Size</th>
                        <th scope="col">Parse Status</th>
                        <th scope="col">SHA-256</th>
                      </tr>
                    </thead>
                    <tbody>
                      {files.map((f) => (
                        <tr key={f.id}>
                          <td data-label="Path" className="font-mono text-xs font-medium">
                            {f.path}
                          </td>
                          <td data-label="Language" className="font-mono text-xs">
                            {f.language}
                          </td>
                          <td data-label="Lines" className="font-mono text-xs">
                            {f.line_count}
                          </td>
                          <td data-label="Size" className="font-mono text-xs">
                            {formatBytes(f.size_bytes)}
                          </td>
                          <td data-label="Parse Status">
                            <StatusBadge status={f.parse_status} />
                          </td>
                          <td data-label="SHA-256" className="text-secondary font-mono text-xs">
                            {f.content_sha256.slice(0, 12)}
                          </td>
                        </tr>
                      ))}
                      {files.length === 0 && (
                        <tr>
                          <td colSpan={6} className="text-secondary py-6 text-center text-xs">
                            No files match the current filter.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>

                {filesTotal > PAGE_SIZE && (
                  <div className="mt-3 flex items-center justify-between text-xs">
                    <span className="text-secondary">
                      Showing {filesOffset + 1}–{Math.min(filesOffset + PAGE_SIZE, filesTotal)} of{" "}
                      {filesTotal}
                    </span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        disabled={filesOffset === 0}
                        onClick={() => setFilesOffset((o) => Math.max(0, o - PAGE_SIZE))}
                        className="surface-muted min-h-9 rounded px-3 py-1 font-semibold disabled:opacity-50"
                      >
                        Previous
                      </button>
                      <button
                        type="button"
                        disabled={filesOffset + PAGE_SIZE >= filesTotal}
                        onClick={() => setFilesOffset((o) => o + PAGE_SIZE)}
                        className="surface-muted min-h-9 rounded px-3 py-1 font-semibold disabled:opacity-50"
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>

            {/* Symbols Explorer Tab Panel */}
            <div role="tabpanel" aria-labelledby={symbolsTabId} hidden={activeTab !== "symbols"}>
              <div className="pt-4">
                <div role="search">
                  <div className="mb-3 flex flex-wrap gap-3">
                    <div className="flex flex-col gap-1">
                      <label htmlFor="symbol-search-input" className="text-xs font-medium">
                        Search Symbols or Paths
                      </label>
                      <input
                        id="symbol-search-input"
                        type="search"
                        value={symbolQuery}
                        onChange={(e) => {
                          setSymbolQuery(e.target.value);
                          setSymbolsOffset(0);
                        }}
                        placeholder="e.g. handleRequest"
                        autoCorrect="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        className="surface-muted min-h-10 rounded-md px-3 py-1.5 text-xs"
                      />
                    </div>
                    <div className="flex flex-col gap-1">
                      <label htmlFor="symbol-type-filter" className="text-xs font-medium">
                        Symbol Kind
                      </label>
                      <select
                        id="symbol-type-filter"
                        value={symbolTypeFilter}
                        onChange={(e) => {
                          setSymbolTypeFilter(e.target.value);
                          setSymbolsOffset(0);
                        }}
                        className="surface-muted min-h-10 rounded-md px-3 py-1.5 text-xs"
                      >
                        <option value="">All kinds</option>
                        <option value="function">function</option>
                        <option value="async_function">async_function</option>
                        <option value="class">class</option>
                        <option value="method">method</option>
                        <option value="async_method">async_method</option>
                        <option value="interface">interface</option>
                        <option value="struct">struct</option>
                        <option value="type_alias">type_alias</option>
                      </select>
                    </div>
                  </div>
                </div>

                <div
                  tabIndex={0}
                  role="region"
                  aria-label="Extracted symbols table"
                  className="table-wrapper"
                >
                  <table className="data-table">
                    <caption className="visually-hidden">
                      AST-extracted symbols in the latest snapshot
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Qualified Name</th>
                        <th scope="col">Kind</th>
                        <th scope="col">File</th>
                        <th scope="col">Lines</th>
                        <th scope="col">Signature</th>
                      </tr>
                    </thead>
                    <tbody>
                      {symbols.map((sym) => (
                        <tr key={sym.id}>
                          <td data-label="Qualified Name" className="font-mono text-xs font-semibold">
                            {sym.qualified_name}
                          </td>
                          <td data-label="Kind" className="font-mono text-xs">
                            {sym.symbol_type}
                          </td>
                          <td data-label="File" className="font-mono text-xs">
                            {sym.file_path}
                          </td>
                          <td data-label="Lines" className="font-mono text-xs">
                            L{sym.start_line}–L{sym.end_line}
                          </td>
                          <td data-label="Signature" className="text-secondary max-w-xs truncate font-mono text-xs">
                            {sym.signature ?? "—"}
                          </td>
                        </tr>
                      ))}
                      {symbols.length === 0 && (
                        <tr>
                          <td colSpan={5} className="text-secondary py-6 text-center text-xs">
                            No symbols match the current filter.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>

                {symbolsTotal > PAGE_SIZE && (
                  <div className="mt-3 flex items-center justify-between text-xs">
                    <span className="text-secondary">
                      Showing {symbolsOffset + 1}–
                      {Math.min(symbolsOffset + PAGE_SIZE, symbolsTotal)} of {symbolsTotal}
                    </span>
                    <div className="flex gap-2">
                      <button
                        type="button"
                        disabled={symbolsOffset === 0}
                        onClick={() => setSymbolsOffset((o) => Math.max(0, o - PAGE_SIZE))}
                        className="surface-muted min-h-9 rounded px-3 py-1 font-semibold disabled:opacity-50"
                      >
                        Previous
                      </button>
                      <button
                        type="button"
                        disabled={symbolsOffset + PAGE_SIZE >= symbolsTotal}
                        onClick={() => setSymbolsOffset((o) => o + PAGE_SIZE)}
                        className="surface-muted min-h-9 rounded px-3 py-1 font-semibold disabled:opacity-50"
                      >
                        Next
                      </button>
                    </div>
                  </div>
                )}
              </div>
            </div>

            {/* Dependency Graph Explorer Tab Panel */}
            <div role="tabpanel" aria-labelledby={graphTabId} hidden={activeTab !== "graph"}>
              {activeTab === "graph" && (
                <DependencyGraphPanel
                  repoId={repoId}
                  snapshotId={snap.id}
                  languages={languages}
                  refreshToken={refreshToken}
                />
              )}
            </div>

            {/* Code Search Tab Panel */}
            <div role="tabpanel" aria-labelledby={searchTabId} hidden={activeTab !== "search"}>
              <CodeSearchPanel
                repoId={repoId}
                languages={languages}
                embeddingStatus={embeddingStatus}
              />
            </div>

            {/* Ask Codebase RAG Tab Panel */}
            <div role="tabpanel" aria-labelledby={askTabId} hidden={activeTab !== "ask"}>
              <AskCodebasePanel
                repoId={repoId}
                repoOwner={repository.owner}
                repoName={repository.name}
                languages={languages}
                files={files}
                symbols={symbols}
                embeddingStatus={embeddingStatus}
              />
            </div>
          </div>
        </>
      ) : (
        <p className="text-secondary mt-4 text-sm">
          Snapshot data will appear once the indexing job completes cleanly.
        </p>
      )}
    </section>
  );
}
