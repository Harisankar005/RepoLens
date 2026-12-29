import { useCallback, useEffect, useState } from "react";

import { fetchSystemSnapshot, type SystemSnapshot } from "./api/system";
import { ArchitectureOverview } from "./components/ArchitectureOverview";
import { Header } from "./components/Header";
import { SystemStatusPanel } from "./components/SystemStatusPanel";

export function App() {
  const [snapshot, setSnapshot] = useState<SystemSnapshot | null>(null);
  const [loading, setLoading] = useState<boolean>(true);

  const loadSnapshot = useCallback(async (signal?: AbortSignal) => {
    setLoading(true);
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
        setLoading(false);
      }
    }
  }, []);

  useEffect(() => {
    const controller = new AbortController();
    void loadSnapshot(controller.signal);
    return () => controller.abort();
  }, [loadSnapshot]);

  return (
    <div className="flex min-h-screen flex-col">
      <Header />

      <main className="mx-auto w-full max-w-6xl flex-1 space-y-6 px-6 py-8">
        <div>
          <h1 id="main-content" tabIndex={-1} className="text-2xl font-bold tracking-tight">
            RepoLens Control Plane
          </h1>
          <p className="text-secondary mt-1 max-w-3xl text-sm">
            AST-aware codebase indexing, hybrid pgvector + lexical retrieval, and citation-backed
            RAG workspace. Phase 1 verifies live API, PostgreSQL (<code className="font-mono">pgvector</code>),
            and Redis readiness.
          </p>
        </div>

        <SystemStatusPanel
          snapshot={snapshot}
          loading={loading}
          onRefresh={() => void loadSnapshot()}
        />

        <ArchitectureOverview capabilities={snapshot?.systemInfo?.capabilities ?? []} />
      </main>

      <footer className="mx-auto w-full max-w-6xl px-6 py-6 text-xs text-secondary">
        RepoLens · Open-Source Codebase Intelligence · Phase 1 Foundation
      </footer>
    </div>
  );
}

export default App;
