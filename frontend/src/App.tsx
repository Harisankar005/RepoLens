import { useCallback, useEffect, useState } from "react";

import {
  cancelIndexingJob,
  listRepositories,
  reindexRepository,
  type RepositorySummary,
  submitRepository,
} from "./api/repositories";
import { fetchSystemSnapshot, type SystemSnapshot } from "./api/system";
import { ArchitectureOverview } from "./components/ArchitectureOverview";
import { Header } from "./components/Header";
import { RepoSubmissionForm } from "./components/RepoSubmissionForm";
import { RepositoryDetailPanel } from "./components/RepositoryDetailPanel";
import { RepositoryList } from "./components/RepositoryList";
import { SystemStatusPanel } from "./components/SystemStatusPanel";

const POLL_INTERVAL_MS = 1500;
const REPO_PAGE_SIZE = 50;

export function App() {
  const [snapshot, setSnapshot] = useState<SystemSnapshot | null>(null);
  const [loadingSystem, setLoadingSystem] = useState<boolean>(true);

  const [repositories, setRepositories] = useState<RepositorySummary[]>([]);
  const [repoOffset, setRepoOffset] = useState(0);
  const [repoError, setRepoError] = useState<string | null>(null);
  const [repoTotal, setRepoTotal] = useState<number>(0);
  const [loadingRepos, setLoadingRepos] = useState<boolean>(false);
  const [selectedRepoId, setSelectedRepoId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState<boolean>(false);
  const [submitError, setSubmitError] = useState<string | null>(null);
  const [actionPendingId, setActionPendingId] = useState<string | null>(null);
  const [detailRefreshToken, setDetailRefreshToken] = useState<number>(0);

  const loadSnapshot = useCallback(async (signal?: AbortSignal) => {
    setLoadingSystem(true);
    try {
      const next = await fetchSystemSnapshot(signal);
      setSnapshot(next);
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      throw err;
    } finally {
      if (!signal?.aborted) {
        setLoadingSystem(false);
      }
    }
  }, []);

  const loadRepositories = useCallback(
    async (signal?: AbortSignal, preferredRepoId?: string) => {
      setLoadingRepos(true);
      try {
        const res = await listRepositories({ limit: REPO_PAGE_SIZE, offset: repoOffset }, signal);
        if (signal?.aborted) return;
        setRepositories(res.items);
        setRepoTotal(res.total);
        setRepoError(null);
        setSelectedRepoId((current) => {
          const candidate = preferredRepoId ?? current;
          if (candidate) {
            return candidate;
          }
          return res.items[0]?.id ?? null;
        });
      } catch (err) {
        if (signal?.aborted) return;
        setRepoError(err instanceof Error ? err.message : "Repository list failed to load.");
      } finally {
        if (!signal?.aborted) setLoadingRepos(false);
      }
    },
    [repoOffset],
  );

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshot(controller.signal);
    return () => controller.abort();
  }, [loadSnapshot]);

  useEffect(() => {
    const controller = new AbortController();
    void loadRepositories(controller.signal);
    return () => controller.abort();
  }, [loadRepositories]);

  const hasActiveJobs = repositories.some(
    (r) => r.latest_job?.status === "queued" || r.latest_job?.status === "running",
  );

  useEffect(() => {
    if (!hasActiveJobs) {
      return;
    }
    const controller = new AbortController();
    let polling = false;
    const timer = window.setInterval(() => {
      if (polling) return;
      polling = true;
      void (async () => {
        try {
          await loadRepositories(controller.signal);
          if (!controller.signal.aborted) setDetailRefreshToken((t) => t + 1);
        } finally {
          polling = false;
        }
      })();
    }, POLL_INTERVAL_MS);

    return () => {
      window.clearInterval(timer);
      controller.abort();
    };
  }, [hasActiveJobs, loadRepositories]);

  async function handleSubmitRepo(url: string, branchOrRef?: string) {
    setSubmitting(true);
    setSubmitError(null);
    try {
      const res = await submitRepository(url, branchOrRef);
      setSelectedRepoId(res.repository.id);
      await loadRepositories(undefined, res.repository.id);
      setDetailRefreshToken((t) => t + 1);
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : "Failed to submit repository.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleReindex(repoId: string, mode: "auto" | "full" = "auto") {
    setActionPendingId(repoId);
    setSubmitError(null);
    try {
      await reindexRepository(repoId, undefined, mode);
      setSelectedRepoId(repoId);
      await loadRepositories(undefined, repoId);
      setDetailRefreshToken((t) => t + 1);
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : "Failed to trigger reindex.");
    } finally {
      setActionPendingId(null);
    }
  }

  async function handleCancelJob(jobId: string) {
    setActionPendingId(jobId);
    try {
      await cancelIndexingJob(jobId);
      await loadRepositories();
      setDetailRefreshToken((t) => t + 1);
    } catch (err) {
      setSubmitError(err instanceof Error ? err.message : "Failed to cancel indexing job.");
    } finally {
      setActionPendingId(null);
    }
  }

  return (
    <div className="flex min-h-screen flex-col">
      <Header />

      <main className="mx-auto w-full max-w-6xl flex-1 space-y-6 px-6 py-8">
        <div>
          <h1 id="main-content" tabIndex={-1} className="text-2xl font-bold tracking-tight">
            RepoLens Control Plane
          </h1>
          <p className="text-secondary mt-1 max-w-3xl text-sm">
            AST-aware codebase intelligence engine. Index public GitHub repositories, generate
            Gemini vector embeddings, run RRF hybrid code search, and ask grounded questions with
            verified source citations.
          </p>
        </div>

        <RepoSubmissionForm
          submitting={submitting}
          error={submitError}
          onSubmit={handleSubmitRepo}
        />

        <RepositoryList
          repositories={repositories}
          total={repoTotal}
          offset={repoOffset}
          pageSize={REPO_PAGE_SIZE}
          error={repoError}
          onPageChange={setRepoOffset}
          selectedRepoId={selectedRepoId}
          loading={loadingRepos}
          actionPendingId={actionPendingId}
          onSelect={(repoId) => {
            setSelectedRepoId(repoId);
            setDetailRefreshToken((t) => t + 1);
          }}
          onReindex={handleReindex}
          onCancelJob={handleCancelJob}
          onRefresh={() => {
            void loadRepositories();
            setDetailRefreshToken((t) => t + 1);
          }}
        />

        {selectedRepoId && (
          <RepositoryDetailPanel key={selectedRepoId} repoId={selectedRepoId} refreshToken={detailRefreshToken} />
        )}

        <SystemStatusPanel
          snapshot={snapshot}
          loading={loadingSystem}
          onRefresh={() => void loadSnapshot()}
        />

        <ArchitectureOverview capabilities={snapshot?.systemInfo?.capabilities ?? []} />
      </main>

      <footer className="mx-auto w-full max-w-6xl px-6 py-6 text-xs text-secondary">
        RepoLens · Open-Source Codebase Intelligence · Incremental Indexing, Dependency Graph &amp;
        Citation-Backed RAG
      </footer>
    </div>
  );
}

export default App;
