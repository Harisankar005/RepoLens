import { FormEvent, useEffect, useId, useRef, useState } from "react";
import { AlertTriangle, ExternalLink, Eye, Loader2, Search } from "lucide-react";

import {
  type EmbeddingStatusResponse,
  type RetrievalMode,
  type SearchResponse,
  type SearchResultItem,
  searchRepository,
} from "../api/retrieval";
import { type LanguageStat } from "../api/repositories";
import { CitationSourceViewer } from "./CitationSourceViewer";

interface CodeSearchPanelProps {
  repoId: string;
  snapshotId?: string | null;
  languages: LanguageStat[];
  embeddingStatus: EmbeddingStatusResponse | null;
}

export function CodeSearchPanel({
  repoId,
  snapshotId,
  languages,
  embeddingStatus,
}: CodeSearchPanelProps) {
  const queryId = useId();
  const modeId = useId();
  const langId = useId();
  const prefixId = useId();

  const [query, setQuery] = useState("");
  const [mode, setMode] = useState<RetrievalMode>(
    embeddingStatus?.embedding_ready ? "hybrid" : "lexical",
  );
  const [language, setLanguage] = useState("");
  const [pathPrefix, setPathPrefix] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [response, setResponse] = useState<SearchResponse | null>(null);
  const [inspectedChunk, setInspectedChunk] = useState<SearchResultItem | null>(null);

  const abortRef = useRef<AbortController | null>(null);
  useEffect(() => () => abortRef.current?.abort(), []);

  const needsEmbeddings = mode === "dense" || mode === "hybrid";
  const embeddingsReady = Boolean(embeddingStatus?.embedding_ready);

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!query.trim()) return;
    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    setLoading(true);
    setResponse(null);
    setInspectedChunk(null);
    setError(null);
    try {
      const res = await searchRepository(repoId, {
        query,
        mode,
        top_k: 10,
        language: language || undefined,
        path_prefix: pathPrefix || undefined,
        snapshot_id: snapshotId ?? undefined,
      }, controller.signal);
      if (controller.signal.aborted || abortRef.current !== controller) return;
      setResponse(res);
      setInspectedChunk(null);
    } catch (err) {
      if (controller.signal.aborted || abortRef.current !== controller) return;
      setError(err instanceof Error ? err.message : "Code search failed.");
    } finally {
      if (abortRef.current === controller && !controller.signal.aborted) {
        setLoading(false);
        abortRef.current = null;
      }
    }
  }

  return (
    <div className="pt-4">
      <form onSubmit={(e) => void handleSubmit(e)} className="space-y-3">
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-60 flex-1 flex flex-col gap-1">
            <label htmlFor={queryId} className="text-xs font-medium">
              Search Query (symbols, identifiers, paths, or natural language)
            </label>
            <input
              id={queryId}
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="e.g. IndexEngine.run or retry backoff"
              className="surface-muted min-h-11 rounded-md px-3 py-2 text-sm"
            />
          </div>

          <div className="flex flex-col gap-1">
            <label htmlFor={modeId} className="text-xs font-medium">
              Retrieval Mode
            </label>
            <select
              id={modeId}
              value={mode}
              onChange={(e) => setMode(e.target.value as RetrievalMode)}
              className="surface-muted min-h-11 rounded-md px-3 py-2 text-xs font-medium"
            >
              <option value="hybrid">Hybrid (RRF)</option>
              <option value="lexical">Lexical (Code)</option>
              <option value="dense">Dense (Semantic)</option>
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label htmlFor={langId} className="text-xs font-medium">
              Language
            </label>
            <select
              id={langId}
              value={language}
              onChange={(e) => setLanguage(e.target.value)}
              className="surface-muted min-h-11 rounded-md px-3 py-2 text-xs"
            >
              <option value="">All languages</option>
              {languages.map((l) => (
                <option key={l.language} value={l.language}>
                  {l.language}
                </option>
              ))}
            </select>
          </div>

          <div className="flex flex-col gap-1">
            <label htmlFor={prefixId} className="text-xs font-medium">
              Path Prefix
            </label>
            <input
              id={prefixId}
              type="text"
              value={pathPrefix}
              onChange={(e) => setPathPrefix(e.target.value)}
              placeholder="src/"
              className="surface-muted min-h-11 w-32 rounded-md px-3 py-2 text-xs"
            />
          </div>

          <button
            type="submit"
            disabled={loading || !query.trim()}
            className="inline-flex min-h-11 items-center gap-2 rounded-md bg-sky-700 px-4 py-2 text-sm font-semibold text-white hover:bg-sky-800 disabled:opacity-50 dark:bg-sky-500 dark:text-slate-950 dark:hover:bg-sky-400"
          >
            {loading ? (
              <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
            ) : (
              <Search className="h-4 w-4" aria-hidden="true" />
            )}
            <span>Search Code</span>
          </button>
        </div>

        {needsEmbeddings && !embeddingsReady && (
          <p className="text-secondary text-xs">
            Note: Embeddings are not ready yet for this snapshot. Generate embeddings above for
            dense/hybrid vector search, or switch to <strong>Lexical (Code)</strong> mode.
          </p>
        )}
      </form>

      {error && (
        <div
          role="alert"
          className="mt-4 flex items-start gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-400"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {response && (
        <div className="mt-5 space-y-3">
          <div className="text-secondary flex flex-wrap items-center justify-between gap-2 text-xs">
            <span>
              <strong>{response.items.length}</strong> results via{" "}
              <code className="font-mono">{response.mode}</code>
              {response.mode === "hybrid" ? ` (RRF k=${response.rrf_k})` : ""}
            </span>
            <span className="font-mono">
              Total {response.total_ms.toFixed(1)} ms · Embed{" "}
              {response.query_embedding_ms.toFixed(1)} ms · Dense{" "}
              {response.dense_db_ms.toFixed(1)} ms · Lexical{" "}
              {response.lexical_db_ms.toFixed(1)} ms
            </span>
          </div>

          {response.items.length === 0 ? (
            <p className="surface-muted rounded-lg p-4 text-xs text-secondary">
              No matching chunks were found in commit {response.commit_sha.slice(0, 8)}.
            </p>
          ) : (
            <ul className="space-y-3">
              {response.items.map((item) => (
                <li key={item.chunk_id} className="surface-muted rounded-lg p-4">
                  <div className="flex flex-wrap items-start justify-between gap-2">
                    <div>
                      <p className="font-mono text-xs font-semibold">
                        #{item.fused_rank ?? "?"} · {item.file_path} (L{item.start_line}–L
                        {item.end_line})
                      </p>
                      <p className="text-secondary mt-0.5 font-mono text-xs">
                        {item.language} · {item.chunk_type}
                        {item.qualified_name ? ` · ${item.qualified_name}` : ""}
                      </p>
                    </div>

                    <div className="flex flex-wrap items-center gap-2 text-xs">
                      {item.rrf_score !== null && (
                        <span className="rounded border border-current/20 px-2 py-0.5 font-mono">
                          RRF {item.rrf_score.toFixed(4)}
                        </span>
                      )}
                      {item.dense_rank !== null && (
                        <span className="rounded border border-current/20 px-2 py-0.5 font-mono">
                          Dense #{item.dense_rank} ({item.dense_score?.toFixed(3)})
                        </span>
                      )}
                      {item.lexical_rank !== null && (
                        <span className="rounded border border-current/20 px-2 py-0.5 font-mono">
                          Lex #{item.lexical_rank}
                        </span>
                      )}
                      <button
                        type="button"
                        onClick={() => setInspectedChunk(item)}
                        className="inline-flex min-h-8 items-center gap-1 rounded border border-current/25 px-2.5 py-1 font-semibold hover:bg-current/5"
                      >
                        <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>Inspect</span>
                      </button>
                      <a
                        href={item.github_url}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex min-h-8 items-center gap-1 rounded border border-current/25 px-2.5 py-1 font-semibold hover:underline"
                      >
                        <span>GitHub</span>
                        <ExternalLink className="h-3 w-3" aria-hidden="true" />
                      </a>
                    </div>
                  </div>

                  <pre className="mt-2.5 max-h-40 overflow-auto rounded bg-slate-950/5 p-2.5 font-mono text-xs dark:bg-slate-950/50">
                    <code>{item.source_text}</code>
                  </pre>
                </li>
              ))}
            </ul>
          )}

          {inspectedChunk && (
            <CitationSourceViewer
              repoId={repoId}
              chunkId={inspectedChunk.chunk_id}
              onClose={() => setInspectedChunk(null)}
            />
          )}
        </div>
      )}
    </div>
  );
}
