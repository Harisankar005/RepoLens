import { useCallback, useEffect, useId, useState } from "react";
import {
  AlertTriangle,
  Code2,
  Cpu,
  ExternalLink,
  FileCode2,
  GitCommitHorizontal,
  GitFork,
  History,
  Layers,
  Loader2,
  MessageSquareText,
  Pin,
  Search,
  Trash2,
  Webhook,
} from "lucide-react";

import {
  cleanupRepositorySnapshots,
  deleteRepositorySnapshot,
  getRepositoryDetail,
  getRepositoryFiles,
  getRepositorySymbols,
  type IndexedFileItem,
  listRepositorySnapshots,
  listRepositoryWebhooks,
  protectRepositorySnapshot,
  type RepositoryDetailResponse,
  type SnapshotCleanupResponse,
  type SnapshotSummary,
  type SymbolItem,
  type WebhookDeliveryItem,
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
const HISTORY_PAGE_SIZE = 25;

function HistoryPagination({ label, offset, total, pending, onPage }: {
  label: string; offset: number; total: number; pending: boolean; onPage: (offset: number) => void;
}) {
  return (
    <nav aria-label={`${label} pagination`} className="flex items-center justify-between gap-2 text-xs">
      <button type="button" disabled={pending || offset === 0} onClick={() => onPage(Math.max(0, offset - HISTORY_PAGE_SIZE))} className="surface-muted rounded px-3 py-2 disabled:opacity-50">Previous</button>
      <span aria-live="polite">{pending ? "Loading..." : total ? `${Math.min(offset + 1, total)}–${Math.min(offset + HISTORY_PAGE_SIZE, total)} of ${total}` : "0 records"}</span>
      <button type="button" disabled={pending || offset + HISTORY_PAGE_SIZE >= total} onClick={() => onPage(offset + HISTORY_PAGE_SIZE)} className="surface-muted rounded px-3 py-2 disabled:opacity-50">Next</button>
    </nav>
  );
}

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
  const historyTabId = useId();
  const snapshotSelectId = useId();
  const tabs = [
    { name: "files", id: filesTabId },
    { name: "symbols", id: symbolsTabId },
    { name: "graph", id: graphTabId },
    { name: "search", id: searchTabId },
    { name: "ask", id: askTabId },
    { name: "history", id: historyTabId },
  ] as const;

  const [detail, setDetail] = useState<RepositoryDetailResponse | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const [activeTab, setActiveTab] = useState<
    "files" | "symbols" | "graph" | "search" | "ask" | "history"
  >("files");

  // Snapshot history & webhooks state
  const [snapshots, setSnapshots] = useState<SnapshotSummary[]>([]);
  const [snapshotOffset, setSnapshotOffset] = useState(0);
  const [snapshotTotal, setSnapshotTotal] = useState(0);
  const [webhookOffset, setWebhookOffset] = useState(0);
  const [webhookTotal, setWebhookTotal] = useState(0);
  const [selectedSummary, setSelectedSummary] = useState<SnapshotSummary | null>(null);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [selectedSnapshotId, setSelectedSnapshotId] = useState<string | null>(null);
  const [webhooks, setWebhooks] = useState<WebhookDeliveryItem[]>([]);
  const [historyActionPending, setHistoryActionPending] = useState<boolean>(false);
  const [historyMessage, setHistoryMessage] = useState<string | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);

  // Embedding status state
  const [rawEmbeddingStatus, setEmbeddingStatus] = useState<EmbeddingStatusResponse | null>(null);
  const [embeddingActionPending, setEmbeddingActionPending] = useState(false);
  const [embeddingActionError, setEmbeddingActionError] = useState<string | null>(null);

  // Files state
  const [rawFiles, setFiles] = useState<IndexedFileItem[]>([]);
  const [rawFilesTotal, setFilesTotal] = useState(0);
  const [filesOffset, setFilesOffset] = useState(0);
  const [fileLangFilter, setFileLangFilter] = useState("");
  const [filePrefixFilter, setFilePrefixFilter] = useState("");

  // Symbols state
  const [rawSymbols, setSymbols] = useState<SymbolItem[]>([]);
  const [rawSymbolsTotal, setSymbolsTotal] = useState(0);
  const [symbolsOffset, setSymbolsOffset] = useState(0);
  const [symbolTypeFilter, setSymbolTypeFilter] = useState("");
  const [symbolQuery, setSymbolQuery] = useState("");

  const [fileSnapshot, setFileSnapshot] = useState<string | null>(null);
  const [symbolSnapshot, setSymbolSnapshot] = useState<string | null>(null);
  const [detailSnapshot, setDetailSnapshot] = useState<string | null>(null);
  const currentSnapshot = selectedSnapshotId ?? detail?.repository.latest_snapshot_id ?? null;
  const files = fileSnapshot === currentSnapshot ? rawFiles : [];
  const filesTotal = fileSnapshot === currentSnapshot ? rawFilesTotal : 0;
  const symbols = symbolSnapshot === currentSnapshot ? rawSymbols : [];
  const symbolsTotal = symbolSnapshot === currentSnapshot ? rawSymbolsTotal : 0;
  const embeddingStatus = rawEmbeddingStatus?.snapshot_id === currentSnapshot ? rawEmbeddingStatus : null;

  useEffect(() => {
    setFilesOffset(0);
    setSymbolsOffset(0);
    setSelectedSnapshotId(null);
    setSelectedSummary(null);
    setSnapshotOffset(0);
    setWebhookOffset(0);
    setHistoryMessage(null);
    setHistoryError(null);
  }, [repoId]);

  const loadDetail = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const res = await getRepositoryDetail(repoId, signal, selectedSnapshotId ?? undefined);
        if (signal?.aborted) return;
        setDetail(res);
        setDetailSnapshot(selectedSnapshotId ?? res.repository.latest_snapshot_id);
        setDetailError(null);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setDetailError(err instanceof Error ? err.message : "Failed to load repository details.");
      }
    },
    [repoId, selectedSnapshotId],
  );

  const loadSnapshotsAndWebhooks = useCallback(
    async (signal?: AbortSignal) => {
      setHistoryLoading(true);
      try {
        const [snapsRes, whRes] = await Promise.all([
          listRepositorySnapshots(repoId, { limit: HISTORY_PAGE_SIZE, offset: snapshotOffset }, signal),
          listRepositoryWebhooks(repoId, { limit: HISTORY_PAGE_SIZE, offset: webhookOffset }, signal),
        ]);
        if (signal?.aborted) return;
        const snapItems = Array.isArray(snapsRes?.items) ? snapsRes.items.filter((s) => typeof s?.commit_sha === "string") : [];
        const whItems = Array.isArray(whRes?.items) ? whRes.items.filter((w) => typeof w?.delivery_id === "string") : [];
        const snapTotal = snapsRes?.total ?? snapItems.length;
        const whTotal = whRes?.total ?? whItems.length;
        setSnapshots(snapItems);
        setWebhooks(whItems);
        setSnapshotTotal(snapTotal);
        setWebhookTotal(whTotal);
        if (snapshotOffset >= snapTotal && snapshotOffset > 0) {
          setSnapshotOffset(Math.max(0, Math.floor((snapTotal - 1) / HISTORY_PAGE_SIZE) * HISTORY_PAGE_SIZE));
        }
        if (webhookOffset >= whTotal && webhookOffset > 0) {
          setWebhookOffset(Math.max(0, Math.floor((whTotal - 1) / HISTORY_PAGE_SIZE) * HISTORY_PAGE_SIZE));
        }
      } catch (err) {
        if (!signal?.aborted) setHistoryError(err instanceof Error ? err.message : "Failed to load history.");
      } finally {
        if (!signal?.aborted) setHistoryLoading(false);
      }
    },
    [repoId, snapshotOffset, webhookOffset],
  );

  const loadEmbeddingStatus = useCallback(
    async (signal?: AbortSignal) => {
      try {
        const res = await getEmbeddingStatus(
          repoId,
          selectedSnapshotId ?? undefined,
          signal,
        );
        if (!signal?.aborted) setEmbeddingStatus(res);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    },
    [repoId, selectedSnapshotId],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadDetail(controller.signal);
    void loadEmbeddingStatus(controller.signal);
    return () => controller.abort();
  }, [loadDetail, loadEmbeddingStatus, refreshToken]);

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshotsAndWebhooks(controller.signal);
    return () => controller.abort();
  }, [loadSnapshotsAndWebhooks, refreshToken]);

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
      await triggerRepositoryEmbedding(repoId, selectedSnapshotId ?? undefined);
      await loadEmbeddingStatus();
    } catch (err) {
      await loadEmbeddingStatus();
      setEmbeddingActionError(
        err instanceof Error ? err.message : "Failed to start embedding job.",
      );
    } finally {
      setEmbeddingActionPending(false);
    }
  }

  async function handleToggleSnapshotProtect(snapshotId: string, currentlyProtected: boolean) {
    setHistoryActionPending(true);
    setHistoryError(null);
    setHistoryMessage(null);
    try {
      await protectRepositorySnapshot(repoId, snapshotId, !currentlyProtected);
      await loadSnapshotsAndWebhooks();
      setHistoryMessage(
        !currentlyProtected
          ? "Snapshot pinned against automatic retention pruning."
          : "Snapshot retention pin removed.",
      );
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : "Failed to update snapshot pin.");
    } finally {
      setHistoryActionPending(false);
    }
  }

  async function handleDeleteSnapshot(snapshotId: string) {
    setHistoryActionPending(true);
    setHistoryError(null);
    setHistoryMessage(null);
    try {
      await deleteRepositorySnapshot(repoId, snapshotId);
      if (selectedSnapshotId === snapshotId) {
        setSelectedSnapshotId(null);
      }
      await loadSnapshotsAndWebhooks();
      setHistoryMessage("Historical snapshot deleted.");
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : "Failed to delete snapshot.");
    } finally {
      setHistoryActionPending(false);
    }
  }

  async function handleCleanupSnapshots() {
    setHistoryActionPending(true);
    setHistoryError(null);
    setHistoryMessage(null);
    try {
      const res: SnapshotCleanupResponse = await cleanupRepositorySnapshots(repoId);
      if (selectedSnapshotId && res.deleted_snapshot_ids.includes(selectedSnapshotId)) {
        setSelectedSnapshotId(null);
      }
      await loadSnapshotsAndWebhooks();
      setHistoryMessage(
        `Retention cleanup completed: removed ${res.deleted_count} old snapshot(s), preserved ${res.preserved_count} active/recent snapshot(s).`,
      );
    } catch (err) {
      setHistoryError(err instanceof Error ? err.message : "Retention cleanup failed.");
    } finally {
      setHistoryActionPending(false);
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
            snapshotId: selectedSnapshotId ?? undefined,
          },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setFileSnapshot(res.snapshot_id);
        setFiles(res.items);
        setFilesTotal(res.total);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    })();
    return () => controller.abort();
  }, [repoId, filesOffset, fileLangFilter, filePrefixFilter, selectedSnapshotId, refreshToken]);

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
            snapshotId: selectedSnapshotId ?? undefined,
          },
          controller.signal,
        );
        if (controller.signal.aborted) return;
        setSymbolSnapshot(res.snapshot_id);
        setSymbols(res.items);
        setSymbolsTotal(res.total);
      } catch (err) {
        if (err instanceof DOMException && err.name === "AbortError") return;
      }
    })();
    return () => controller.abort();
  }, [repoId, symbolsOffset, symbolTypeFilter, symbolQuery, selectedSnapshotId, refreshToken]);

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

  const { repository } = detail;
  const languages = detailSnapshot === currentSnapshot ? detail.language_distribution : [];
  const selectedSnapFromHistory =
    selectedSnapshotId !== null
      ? snapshots.find((s) => s.id === selectedSnapshotId) ?? (selectedSummary?.id === selectedSnapshotId ? selectedSummary : null)
      : null;
  const snap = selectedSnapshotId ? selectedSnapFromHistory : repository.latest_snapshot;
  const job = repository.latest_job;
  const totalLangFiles = languages.reduce((acc, item) => acc + item.file_count, 0);
  const completedSnapshots = [...new Map(
    [repository.latest_snapshot, selectedSnapFromHistory, ...snapshots]
      .filter((s): s is SnapshotSummary => s !== null && s.status === "completed")
      .map((s) => [s.id, s]),
  ).values()];
  const diffSummary = snap?.diff_summary_json;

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
          <div className="text-secondary space-y-1.5 text-right font-mono text-xs">
            <div className="flex flex-wrap items-center justify-end gap-2">
              {snap.indexing_mode && <StatusBadge status={snap.indexing_mode} />}
              <p>
                Commit: <strong className="text-inherit">{snap.commit_sha}</strong>
              </p>
            </div>
            <p>
              Ref: {snap.branch_or_ref} · Config: {snap.parser_config_version}
            </p>
            {completedSnapshots.length > 1 && (
              <div className="flex items-center justify-end gap-2 pt-1">
                <label htmlFor={snapshotSelectId} className="font-sans text-[11px] font-medium">
                  Snapshot:
                </label>
                <select
                  id={snapshotSelectId}
                  value={selectedSnapshotId ?? repository.latest_snapshot_id ?? snap.id}
                  onChange={(e) => {
                    const nextVal = e.target.value;
                    setSelectedSummary(completedSnapshots.find((s) => s.id === nextVal) ?? null);
                    setSelectedSnapshotId(
                      nextVal === repository.latest_snapshot_id ? null : nextVal,
                    );
                    setFilesOffset(0);
                    setSymbolsOffset(0);
                  }}
                  className="surface-muted min-h-8 rounded px-2 py-1 font-mono text-[11px]"
                >
                  {completedSnapshots.map((s) => (
                    <option key={s.id} value={s.id}>
                      {s.commit_sha.slice(0, 7)} ({s.indexing_mode ?? "full"}
                      {s.id === repository.latest_snapshot_id ? " · latest" : ""})
                    </option>
                  ))}
                </select>
              </div>
            )}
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

          {(diffSummary && Object.keys(diffSummary).length > 0) ||
          job?.current_stage === "completed_no_change" ||
          snap.fallback_reason ? (
            <div className="surface-muted mt-5 rounded-lg p-4">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <h3 className="flex items-center gap-2 text-sm font-semibold">
                  <GitCommitHorizontal
                    className="h-4 w-4 text-sky-600 dark:text-sky-400"
                    aria-hidden="true"
                  />
                  <span>Incremental Diff &amp; Reuse Summary</span>
                </h3>
                <div className="flex flex-wrap items-center gap-2 font-mono text-xs">
                  {snap.indexing_mode && <StatusBadge status={snap.indexing_mode} />}
                  {snap.fallback_reason && (
                    <span className="text-secondary">
                      Fallback: {snap.fallback_reason}
                    </span>
                  )}
                </div>
              </div>

              {job?.current_stage === "completed_no_change" && (
                <p className="text-secondary mt-2 text-xs">
                  Repository is already at commit{" "}
                  <code className="font-mono font-semibold">{snap.commit_sha.slice(0, 12)}</code>.
                  Reused {job.reused_files ?? snap.file_count} files,{" "}
                  {job.reused_chunks ?? snap.chunk_count} chunks, and{" "}
                  {job.reused_embeddings ?? 0} cached embeddings with zero reparsing.
                </p>
              )}

              {diffSummary && Object.keys(diffSummary).length > 0 && (
                <div className="mt-3 space-y-2 text-xs">
                  <div className="flex flex-wrap gap-3 font-mono">
                    <span className="text-emerald-700 dark:text-emerald-400">
                      +{diffSummary.added_files ?? 0} added
                    </span>
                    <span className="text-sky-700 dark:text-sky-400">
                      ~{diffSummary.modified_files ?? 0} modified
                    </span>
                    <span className="text-rose-700 dark:text-rose-400">
                      -{diffSummary.deleted_files ?? 0} deleted
                    </span>
                    <span className="text-amber-700 dark:text-amber-400">
                      -&gt;{diffSummary.renamed_files ?? 0} renamed
                    </span>
                    <span className="text-secondary">
                      ={diffSummary.unchanged_files ?? 0} unchanged
                    </span>
                    {snap.graph_recompute_duration_ms !== undefined &&
                      snap.graph_recompute_duration_ms !== null && (
                        <span className="text-secondary">
                          Graph: {snap.graph_recompute_duration_ms.toFixed(1)} ms
                        </span>
                      )}
                  </div>
                  <p className="text-secondary font-mono">
                    Files reused: {diffSummary.reused_files ?? 0} · Files reparsed:{" "}
                    {diffSummary.reparsed_files ?? 0} · Chunks reused:{" "}
                    {diffSummary.reused_chunks ?? 0} · Chunks recomputed:{" "}
                    {diffSummary.recomputed_chunks ?? 0}
                    {job?.reused_embeddings !== undefined
                      ? ` · Embeddings cached: ${job.reused_embeddings}`
                      : ""}
                  </p>
                  {((diffSummary.added_paths?.length ?? 0) > 0 ||
                    (diffSummary.modified_paths?.length ?? 0) > 0 ||
                    (diffSummary.deleted_paths?.length ?? 0) > 0 ||
                    (diffSummary.renamed_paths?.length ?? 0) > 0) && (
                    <details className="pt-1">
                      <summary className="cursor-pointer font-medium hover:underline">
                        View changed file paths
                      </summary>
                      <ul className="mt-2 max-h-36 space-y-1 overflow-y-auto font-mono text-[11px]">
                        {diffSummary.added_paths?.map((p) => (
                          <li key={`a-${p}`} className="text-emerald-700 dark:text-emerald-400">
                            + {p}
                          </li>
                        ))}
                        {diffSummary.modified_paths?.map((p) => (
                          <li key={`m-${p}`} className="text-sky-700 dark:text-sky-400">
                            ~ {p}
                          </li>
                        ))}
                        {diffSummary.renamed_paths?.map((p) => (
                          <li key={`r-${p}`} className="text-amber-700 dark:text-amber-400">
                            -&gt; {p}
                          </li>
                        ))}
                        {diffSummary.deleted_paths?.map((p) => (
                          <li key={`d-${p}`} className="text-rose-700 dark:text-rose-400">
                            - {p}
                          </li>
                        ))}
                      </ul>
                    </details>
                  )}
                </div>
              )}
            </div>
          ) : null}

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
              onKeyDown={(event) => {
                const index = tabs.findIndex((tab) => tab.id === (event.target as HTMLElement).id);
                if (index < 0) return;
                let next = index;
                if (event.key === "ArrowRight") next = (index + 1) % tabs.length;
                else if (event.key === "ArrowLeft") next = (index + tabs.length - 1) % tabs.length;
                else if (event.key === "Home") next = 0;
                else if (event.key === "End") next = tabs.length - 1;
                else return;
                event.preventDefault();
                setActiveTab(tabs[next].name);
                document.getElementById(tabs[next].id)?.focus();
              }}
              className="flex gap-1 overflow-x-auto border-b border-current/15"
            >
              <button
                type="button"
                id={filesTabId}
                role="tab"
                aria-selected={activeTab === "files"}
                tabIndex={activeTab === "files" ? 0 : -1}
                aria-controls={`${filesTabId}-panel`}
                onClick={() => setActiveTab("files")}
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
                tabIndex={activeTab === "symbols" ? 0 : -1}
                aria-controls={`${symbolsTabId}-panel`}
                onClick={() => setActiveTab("symbols")}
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
                tabIndex={activeTab === "graph" ? 0 : -1}
                aria-controls={`${graphTabId}-panel`}
                onClick={() => setActiveTab("graph")}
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
                tabIndex={activeTab === "search" ? 0 : -1}
                aria-controls={`${searchTabId}-panel`}
                onClick={() => setActiveTab("search")}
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
                tabIndex={activeTab === "ask" ? 0 : -1}
                aria-controls={`${askTabId}-panel`}
                onClick={() => setActiveTab("ask")}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <MessageSquareText className="h-4 w-4" aria-hidden="true" />
                <span>Ask Codebase</span>
              </button>
              <button
                type="button"
                id={historyTabId}
                role="tab"
                aria-selected={activeTab === "history"}
                tabIndex={activeTab === "history" ? 0 : -1}
                aria-controls={`${historyTabId}-panel`}
                onClick={() => setActiveTab("history")}
                className="inline-flex min-h-11 flex-none items-center gap-2 px-4 py-2 text-sm font-semibold"
              >
                <History className="h-4 w-4" aria-hidden="true" />
                <span>History &amp; Webhooks ({snapshotTotal})</span>
              </button>
            </div>

            {/* Files Explorer Tab Panel */}
            <div role="tabpanel" id={`${filesTabId}-panel`} aria-labelledby={filesTabId} hidden={activeTab !== "files"}>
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
            <div role="tabpanel" id={`${symbolsTabId}-panel`} aria-labelledby={symbolsTabId} hidden={activeTab !== "symbols"}>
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
            <div role="tabpanel" id={`${graphTabId}-panel`} aria-labelledby={graphTabId} hidden={activeTab !== "graph"}>
              {activeTab === "graph" && (
                <DependencyGraphPanel
                  key={snap.id}
                  repoId={repoId}
                  snapshotId={snap.id}
                  languages={languages}
                  refreshToken={refreshToken}
                />
              )}
            </div>

            {/* Code Search Tab Panel */}
            <div role="tabpanel" id={`${searchTabId}-panel`} aria-labelledby={searchTabId} hidden={activeTab !== "search"}>
              <CodeSearchPanel
                  key={snap.id}
                repoId={repoId}
                snapshotId={snap.id}
                languages={languages}
                embeddingStatus={embeddingStatus}
              />
            </div>

            {/* Ask Codebase RAG Tab Panel */}
            <div role="tabpanel" id={`${askTabId}-panel`} aria-labelledby={askTabId} hidden={activeTab !== "ask"}>
              <AskCodebasePanel
                  key={snap.id}
                repoId={repoId}
                snapshotId={snap.id}
                repoOwner={repository.owner}
                repoName={repository.name}
                languages={languages}
                files={files}
                symbols={symbols}
                embeddingStatus={embeddingStatus}
              />
            </div>

            {/* Snapshot History, Retention & Webhook Deliveries Tab Panel */}
            <div role="tabpanel" id={`${historyTabId}-panel`} aria-labelledby={historyTabId} hidden={activeTab !== "history"}>
              <div className="space-y-6 pt-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div>
                    <h3 className="text-sm font-semibold">Snapshot History &amp; Retention</h3>
                    <p className="text-secondary text-xs">
                      Active, pinned, and recent snapshots are automatically protected during
                      retention cleanup.
                    </p>
                  </div>
                  <button
                    type="button"
                    disabled={historyActionPending}
                    onClick={() => void handleCleanupSnapshots()}
                    className="surface-muted inline-flex min-h-9 items-center gap-1.5 rounded-md px-3 py-1.5 text-xs font-semibold hover:opacity-90 disabled:opacity-50"
                  >
                    <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                    <span>Run Retention Cleanup</span>
                  </button>
                </div>

                {historyMessage && (
                  <p className="text-xs font-medium text-emerald-700 dark:text-emerald-400">
                    {historyMessage}
                  </p>
                )}
                {historyError && (
                  <p role="alert" className="text-xs font-medium text-rose-700 dark:text-rose-400">
                    {historyError}
                  </p>
                )}

                <div
                  tabIndex={0}
                  role="region"
                  aria-label="Repository snapshot history"
                  className="table-wrapper"
                >
                  <table className="data-table">
                    <caption className="visually-hidden">
                      Commit-pinned snapshots and incremental lineage
                    </caption>
                    <thead>
                      <tr>
                        <th scope="col">Commit</th>
                        <th scope="col">Mode</th>
                        <th scope="col">Files / Chunks</th>
                        <th scope="col">Graph</th>
                        <th scope="col">Status</th>
                        <th scope="col">Actions</th>
                      </tr>
                    </thead>
                    <tbody>
                      {snapshots.map((s) => {
                        const isActive = s.id === repository.latest_snapshot_id;
                        const isPinned = Boolean(s.retention_protected);
                        return (
                          <tr key={s.id}>
                            <td data-label="Commit" className="font-mono text-xs">
                              <button
                                type="button"
                                onClick={() => {
                                  setSelectedSummary(s);
                                  setSelectedSnapshotId(isActive ? null : s.id);
                                  setFilesOffset(0);
                                  setSymbolsOffset(0);
                                }}
                                className="font-semibold hover:underline"
                              >
                                {(s.commit_sha ?? "").slice(0, 7)}
                              </button>
                              {isActive && (
                                <span className="ml-1.5 rounded bg-sky-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-sky-700 dark:text-sky-300">
                                  Latest
                                </span>
                              )}
                            </td>
                            <td data-label="Mode">
                              <StatusBadge status={s.indexing_mode ?? "full"} />
                            </td>
                            <td data-label="Files / Chunks" className="font-mono text-xs">
                              {s.file_count} / {s.chunk_count}
                            </td>
                            <td data-label="Graph" className="font-mono text-xs">
                              {s.graph_node_count ?? 0}n · {s.graph_edge_count ?? 0}e
                            </td>
                            <td data-label="Status">
                              <StatusBadge status={s.status} />
                            </td>
                            <td data-label="Actions">
                              <div className="flex items-center gap-2">
                                <button
                                  type="button"
                                  disabled={historyActionPending}
                                  onClick={() => void handleToggleSnapshotProtect(s.id, isPinned)}
                                  className="surface-muted inline-flex min-h-8 items-center gap-1 rounded px-2 py-1 text-[11px] font-semibold disabled:opacity-50"
                                >
                                  <Pin className="h-3 w-3" aria-hidden="true" />
                                  <span>{isPinned ? "Pinned" : "Pin"}</span>
                                </button>
                                <button
                                  type="button"
                                  disabled={historyActionPending || isActive || isPinned}
                                  onClick={() => void handleDeleteSnapshot(s.id)}
                                  title={
                                    isActive
                                      ? "Latest active snapshot is protected"
                                      : isPinned
                                        ? "Pinned snapshot is protected"
                                        : "Delete historical snapshot"
                                  }
                                  className="surface-muted inline-flex min-h-8 items-center gap-1 rounded px-2 py-1 text-[11px] font-semibold text-rose-700 disabled:opacity-40 dark:text-rose-400"
                                >
                                  <Trash2 className="h-3 w-3" aria-hidden="true" />
                                  <span>Delete</span>
                                </button>
                              </div>
                            </td>
                          </tr>
                        );
                      })}
                      {snapshots.length === 0 && (
                        <tr>
                          <td colSpan={6} className="text-secondary py-6 text-center text-xs">
                            No snapshots recorded yet.
                          </td>
                        </tr>
                      )}
                    </tbody>
                  </table>
                </div>

                <HistoryPagination label="Snapshot history" offset={snapshotOffset} total={snapshotTotal} pending={historyLoading || historyActionPending} onPage={setSnapshotOffset} />
                <div className="space-y-3">
                  <div>
                    <h3 className="flex items-center gap-1.5 text-sm font-semibold">
                      <Webhook className="h-4 w-4" aria-hidden="true" />
                      <span>GitHub Webhook Deliveries ({webhookTotal})</span>
                    </h3>
                    <p className="text-secondary text-xs">
                      Signed <code className="font-mono">POST /api/v1/webhooks/github</code>{" "}
                      events trigger automatic incremental updates. Without webhooks, use manual{" "}
                      <strong>Reindex</strong> or <strong>Full Rebuild</strong> above.
                    </p>
                  </div>

                  <div
                    tabIndex={0}
                    role="region"
                    aria-label="Webhook delivery audit log"
                    className="table-wrapper"
                  >
                    <table className="data-table">
                      <caption className="visually-hidden">
                        Recent signature-verified GitHub webhook deliveries
                      </caption>
                      <thead>
                        <tr>
                          <th scope="col">Delivery</th>
                          <th scope="col">Event</th>
                          <th scope="col">Branch / Commit</th>
                          <th scope="col">Status</th>
                          <th scope="col">Reason</th>
                        </tr>
                      </thead>
                      <tbody>
                        {webhooks.map((wh) => (
                          <tr key={wh.id}>
                            <td data-label="Delivery" className="font-mono text-xs">
                              {(wh.delivery_id ?? "").slice(0, 14)}
                            </td>
                            <td data-label="Event" className="font-mono text-xs">
                              {wh.event_type}
                            </td>
                            <td data-label="Branch / Commit" className="font-mono text-xs">
                              {wh.branch_ref ?? "—"} @ {wh.after_sha ? wh.after_sha.slice(0, 7) : "—"}
                            </td>
                            <td data-label="Status">
                              <StatusBadge status={wh.status} />
                            </td>
                            <td data-label="Reason" className="text-secondary font-mono text-xs">
                              {wh.status_reason ?? "—"}
                            </td>
                          </tr>
                        ))}
                        {webhooks.length === 0 && (
                          <tr>
                            <td colSpan={5} className="text-secondary py-6 text-center text-xs">
                              No webhook deliveries recorded for this repository yet.
                            </td>
                          </tr>
                        )}
                      </tbody>
                    </table>
                  </div>
                  <HistoryPagination label="Webhook deliveries" offset={webhookOffset} total={webhookTotal} pending={historyLoading || historyActionPending} onPage={setWebhookOffset} />
                </div>
              </div>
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
