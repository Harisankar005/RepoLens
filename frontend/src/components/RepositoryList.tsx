import { FolderGit2, RefreshCw, Square } from "lucide-react";

import type { RepositorySummary } from "../api/repositories";
import { StatusBadge } from "./StatusBadge";

interface RepositoryListProps {
  repositories: RepositorySummary[];
  total: number;
  offset: number;
  pageSize: number;
  error: string | null;
  onPageChange: (offset: number) => void;
  selectedRepoId: string | null;
  loading: boolean;
  actionPendingId: string | null;
  onSelect: (repoId: string) => void;
  onReindex: (repoId: string, mode?: "auto" | "full") => Promise<void>;
  onCancelJob: (jobId: string) => Promise<void>;
  onRefresh: () => void;
}

export function RepositoryList({
  repositories,
  total,
  offset,
  pageSize,
  error,
  onPageChange,
  selectedRepoId,
  loading,
  actionPendingId,
  onSelect,
  onReindex,
  onCancelJob,
  onRefresh,
}: RepositoryListProps) {
  return (
    <section
      id="repositories"
      aria-labelledby="repositories-heading"
      className="surface-card rounded-xl p-6"
    >
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-current/10 pb-4">
        <div>
          <h2 id="repositories-heading" className="text-lg font-semibold">
            Indexed Repositories ({total})
          </h2>
          <p className="text-secondary text-sm">
            Live job states and committed PostgreSQL snapshots. Select a repository to inspect its
            AST symbols and indexed files.
          </p>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          disabled={loading}
          className="surface-muted inline-flex min-h-10 items-center gap-2 rounded-lg px-3.5 py-2 text-xs font-semibold hover:opacity-90 disabled:opacity-60"
        >
          <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
          <span>Refresh List</span>
        </button>
      </div>

      {error && <p role="alert" className="mt-4 text-sm text-rose-700 dark:text-rose-400">Repository list: {error}</p>}
      {repositories.length === 0 ? (
        <div className="surface-muted mt-5 rounded-lg p-6 text-center text-sm">
          <FolderGit2 className="text-secondary mx-auto h-7 w-7" aria-hidden="true" />
          <p className="mt-2 font-medium">No repositories indexed yet</p>
          <p className="text-secondary mt-1 text-xs">
            Submit a public GitHub URL above to run the asynchronous AST indexing pipeline.
          </p>
        </div>
      ) : (
        <ul className="mt-5 space-y-3">
          {repositories.map((repo) => {
            const job = repo.latest_job;
            const snap = repo.latest_snapshot;
            const isActive = job?.status === "queued" || job?.status === "running";
            const isSelected = repo.id === selectedRepoId;
            const busy = actionPendingId === repo.id || (job ? actionPendingId === job.id : false);

            return (
              <li
                key={repo.id}
                className={`surface-muted rounded-lg p-4 transition-colors ${
                  isSelected ? "ring-2 ring-sky-600 dark:ring-sky-400" : ""
                }`}
              >
                <div className="flex flex-wrap items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-2.5">
                      <button
                        type="button"
                        onClick={() => onSelect(repo.id)}
                        className="text-left font-mono text-sm font-semibold hover:underline"
                      >
                        {repo.owner}/{repo.name}
                      </button>
                      {job && <StatusBadge status={job.status} />}
                      {job?.current_stage === "completed_no_change" && (
                        <StatusBadge status="completed_no_change" />
                      )}
                      {job?.indexing_mode &&
                        job.indexing_mode !== "auto" &&
                        job.current_stage !== "completed_no_change" && (
                          <StatusBadge status={job.indexing_mode} />
                        )}
                      {job?.trigger_source === "webhook" && (
                        <span className="rounded border border-sky-500/30 bg-sky-500/10 px-1.5 py-0.5 font-mono text-[11px] font-semibold text-sky-700 dark:text-sky-300">
                          webhook{job.coalesced_count ? ` (+${job.coalesced_count})` : ""}
                        </span>
                      )}
                      {isActive && job && (
                        <span className="text-secondary font-mono text-xs">
                          stage: {job.current_stage}
                          {job.discovered_files > 0
                            ? ` (${job.processed_files}/${job.discovered_files} files)`
                            : ""}
                        </span>
                      )}
                    </div>

                    <p className="text-secondary mt-1 truncate font-mono text-xs">
                      {repo.canonical_url}
                    </p>

                    <div className="text-secondary mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
                      {snap ? (
                        <>
                          <span>
                            Commit:{" "}
                            <code className="font-mono font-semibold">
                              {snap.commit_sha.slice(0, 7)}
                            </code>
                          </span>
                          <span>Files: {snap.file_count}</span>
                          <span>Chunks: {snap.chunk_count}</span>
                          <span>Symbols: {snap.symbol_count}</span>
                        </>
                      ) : (
                        <span>No completed snapshot yet</span>
                      )}
                      {job && <span>Elapsed: {job.elapsed_seconds.toFixed(1)}s</span>}
                      {job?.status === "completed" &&
                        (job.reused_files || job.reparsed_files) ? (
                          <span className="font-mono">
                            Reused: {job.reused_files ?? 0} · Reparsed: {job.reparsed_files ?? 0}
                          </span>
                        ) : null}
                    </div>

                    {job?.status === "failed" && job.error_message && (
                      <p className="mt-2 text-xs text-rose-700 dark:text-rose-400">
                        {job.error_message}
                      </p>
                    )}
                  </div>

                  <div className="flex flex-wrap items-center gap-2">
                    <button
                      type="button"
                      onClick={() => onSelect(repo.id)}
                      className="surface-card min-h-9 rounded-md px-3 py-1.5 text-xs font-semibold hover:opacity-90"
                    >
                      {isSelected ? "Inspecting" : "Inspect"}
                    </button>

                    {isActive && job ? (
                      <button
                        type="button"
                        disabled={busy || job.cancel_requested}
                        onClick={() => void onCancelJob(job.id)}
                        className="inline-flex min-h-9 items-center gap-1.5 rounded-md border border-rose-500/40 bg-rose-500/10 px-3 py-1.5 text-xs font-semibold text-rose-700 hover:bg-rose-500/20 disabled:opacity-60 dark:text-rose-400"
                      >
                        <Square className="h-3 w-3" aria-hidden="true" />
                        <span>{job.cancel_requested ? "Cancelling…" : "Cancel"}</span>
                      </button>
                    ) : (
                      <>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void onReindex(repo.id, "auto")}
                          className="inline-flex min-h-9 items-center gap-1.5 rounded-md bg-sky-700 px-3 py-1.5 text-xs font-semibold text-white hover:bg-sky-800 disabled:opacity-60"
                        >
                          <RefreshCw className="h-3 w-3" aria-hidden="true" />
                          <span>Reindex</span>
                        </button>
                        <button
                          type="button"
                          disabled={busy}
                          onClick={() => void onReindex(repo.id, "full")}
                          className="surface-card min-h-9 rounded-md px-2.5 py-1.5 text-xs font-semibold hover:opacity-90 disabled:opacity-60"
                          title="Force a full rebuild without reusing prior snapshot files"
                        >
                          Full Rebuild
                        </button>
                      </>
                    )}
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      {total > pageSize && (
        <nav aria-label="Repository pages" className="mt-4 flex items-center justify-between gap-3">
          <button type="button" className="surface-muted rounded-md px-3 py-2 text-xs"
            disabled={loading || offset === 0} onClick={() => onPageChange(Math.max(0, offset - pageSize))}>
            Previous
          </button>
          <span className="text-secondary text-xs">Page {Math.floor(offset / pageSize) + 1} of {Math.ceil(total / pageSize)}</span>
          <button type="button" className="surface-muted rounded-md px-3 py-2 text-xs"
            disabled={loading || offset + pageSize >= total} onClick={() => onPageChange(offset + pageSize)}>
            Next
          </button>
        </nav>
      )}
    </section>
  );
}
