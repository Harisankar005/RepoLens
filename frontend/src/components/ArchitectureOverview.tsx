import { CheckCircle2, Clock } from "lucide-react";

import type { PhaseCapability } from "../api/system";

interface ArchitectureOverviewProps {
  capabilities: PhaseCapability[];
}

const FALLBACK_CAPABILITIES: PhaseCapability[] = [
  {
    id: "foundation-api",
    name: "Control Plane, Liveness & Readiness Probes",
    target_phase: "Phase 1",
    status: "implemented",
    summary:
      "FastAPI service with structured JSON logging, secret-safe config, and real Postgres/pgvector + Redis probes.",
  },
  {
    id: "ast-indexing",
    name: "GitHub Ingestion & Tree-sitter AST Indexing",
    target_phase: "Phase 2",
    status: "implemented",
    summary:
      "Secure shallow Git cloning, Python/JS/TS/TSX/Go AST parsing, deterministic structural chunking, and Redis-backed async worker.",
  },
  {
    id: "hybrid-rag",
    name: "Hybrid Retrieval & Citation-Backed RAG",
    target_phase: "Phase 3",
    status: "implemented",
    summary:
      "pgvector HNSW + PostgreSQL lexical search fused with RRF and Gemini citation synthesis with SSE streaming.",
  },
  {
    id: "dependency-graph",
    name: "Dependency Graph Extraction & Explorer",
    target_phase: "Phase 4",
    status: "implemented",
    summary:
      "Tree-sitter import, call, inheritance, and interface graphs with Tarjan SCC cycles, blast-radius impact analysis, and interactive UI.",
  },
  {
    id: "incremental-sync",
    name: "Incremental Commit-Diff Indexing & Webhooks",
    target_phase: "Phase 5",
    status: "implemented",
    summary:
      "Git commit-diff incremental indexing with embedding reuse, signature-verified GitHub webhooks with coalescing, and snapshot retention.",
  },
];

export function ArchitectureOverview({ capabilities }: ArchitectureOverviewProps) {
  const items = capabilities.length > 0 ? capabilities : FALLBACK_CAPABILITIES;

  return (
    <section id="roadmap" aria-labelledby="roadmap-heading" className="surface-card rounded-xl p-6">
      <h2 id="roadmap-heading" className="text-lg font-semibold">
        Subsystem Implementation Status
      </h2>
      <p className="text-secondary mt-1 text-sm">
        Phases 1–5 are active and verified across ingestion, incremental sync, hybrid retrieval,
        dependency intelligence, and citation-backed RAG.
      </p>

      <ul className="mt-5 grid gap-3 md:grid-cols-2">
        {items.map((cap) => {
          const implemented = cap.status === "implemented";
          return (
            <li key={cap.id} className="surface-muted flex flex-col justify-between rounded-lg p-4">
              <div>
                <div className="flex items-center justify-between gap-2">
                  <span className="font-mono text-xs font-semibold uppercase tracking-wider text-sky-700 dark:text-sky-400">
                    {cap.target_phase}
                  </span>
                  <span className="inline-flex items-center gap-1.5 text-xs font-semibold">
                    {implemented ? (
                      <>
                        <CheckCircle2
                          className="h-4 w-4 text-emerald-600 dark:text-emerald-400"
                          aria-hidden="true"
                        />
                        <span>Implemented</span>
                      </>
                    ) : (
                      <>
                        <Clock
                          className="h-4 w-4 text-amber-600 dark:text-amber-400"
                          aria-hidden="true"
                        />
                        <span>Planned</span>
                      </>
                    )}
                  </span>
                </div>
                <h3 className="mt-2 text-sm font-semibold">{cap.name}</h3>
                <p className="text-secondary mt-1 text-xs leading-relaxed">{cap.summary}</p>
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}
