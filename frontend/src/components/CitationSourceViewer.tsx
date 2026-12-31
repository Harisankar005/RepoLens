import { useEffect, useState } from "react";
import { AlertTriangle, ExternalLink, FileCode2, Loader2, X } from "lucide-react";

import { type ChunkDetailResponse, getChunkDetail } from "../api/retrieval";

interface CitationSourceViewerProps {
  repoId: string;
  chunkId: string;
  evidenceId?: string | null;
  onClose: () => void;
}

export function CitationSourceViewer({
  repoId,
  chunkId,
  evidenceId,
  onClose,
}: CitationSourceViewerProps) {
  const [loadedDetail, setDetail] = useState<ChunkDetailResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setDetail(null);
    void (async () => {
      try {
        const res = await getChunkDetail(repoId, chunkId, controller.signal);
        if (!controller.signal.aborted) setDetail(res);
      } catch (err) {
        if (controller.signal.aborted || (err instanceof DOMException && err.name === "AbortError")) return;
        setError(err instanceof Error ? err.message : "Failed to load cited source excerpt.");
      } finally {
        if (!controller.signal.aborted) {
          setLoading(false);
        }
      }
    })();
    return () => controller.abort();
  }, [repoId, chunkId]);

  const detail = loadedDetail?.chunk_id === chunkId && loadedDetail.repository_id === repoId
    ? loadedDetail : null;
  function numberedLines(text: string | null | undefined, start: number, end: number) {
    if (!text) return [];
    const lines = text.split(/\r?\n/);
    if (lines.at(-1) === "") lines.pop();
    return lines.map((line, idx) => ({ line, lineNum: start + idx }))
      .filter(({ lineNum }) => lineNum <= end);
  }
  const citedLines = detail ? numberedLines(detail.source_text, detail.start_line, detail.end_line) : [];
  const beforeLines = detail ? numberedLines(
    detail.context_before, detail.context_start_line,
    Math.min(detail.context_before_end_line ?? detail.start_line - 1, detail.start_line - 1),
  ) : [];
  const afterLines = detail ? numberedLines(
    detail.context_after, detail.context_after_start_line ?? detail.end_line + 1, detail.context_end_line,
  ).filter(({ lineNum }) => lineNum > detail.end_line) : [];

  return (
    <section
      aria-label="Cited source code viewer"
      className="surface-card mt-4 rounded-xl border-2 border-sky-600/40 p-4 dark:border-sky-400/40"
    >
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-current/10 pb-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <FileCode2 className="h-4 w-4 shrink-0 text-sky-600 dark:text-sky-400" aria-hidden="true" />
            {evidenceId && (
              <span className="rounded bg-sky-600 px-1.5 py-0.5 font-mono text-xs font-bold text-white dark:bg-sky-500 dark:text-slate-950">
                {evidenceId}
              </span>
            )}
            <h4 className="truncate font-mono text-sm font-semibold">
              {detail ? detail.file_path : "Loading source excerpt…"}
            </h4>
          </div>
          {detail && (
            <p className="text-secondary mt-1 font-mono text-xs">
              Lines L{detail.start_line}–L{detail.end_line} · {detail.language}
              {detail.qualified_name ? ` · ${detail.qualified_name}` : ""} · Commit{" "}
              {detail.commit_sha.slice(0, 8)}
            </p>
          )}
        </div>

        <div className="flex items-center gap-2">
          {detail && (
            <a
              href={detail.github_url}
              target="_blank"
              rel="noreferrer"
              className="surface-muted inline-flex min-h-9 items-center gap-1.5 rounded-md px-3 py-1 text-xs font-semibold hover:underline"
            >
              <span>View on GitHub</span>
              <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
            </a>
          )}
          <button
            type="button"
            onClick={onClose}
            aria-label="Close source viewer"
            className="surface-muted inline-flex min-h-9 min-w-9 items-center justify-center rounded-md p-1.5"
          >
            <X className="h-4 w-4" aria-hidden="true" />
          </button>
        </div>
      </div>

      {loading && (
        <div className="text-secondary flex items-center gap-2 py-6 text-xs">
          <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" />
          <span>Fetching verified source range…</span>
        </div>
      )}

      {error && (
        <div role="alert" className="mt-3 flex items-center gap-2 text-xs text-rose-700 dark:text-rose-400">
          <AlertTriangle className="h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {detail && !loading && (
        <div className="mt-3 max-h-96 overflow-auto rounded-lg border border-current/15 bg-slate-950/5 font-mono text-xs dark:bg-slate-950/60">
          <table className="w-full border-collapse">
            <tbody>
              {beforeLines.map(({ line, lineNum }) => {
                return (
                  <tr key={`before-${lineNum}`} className="text-secondary opacity-70">
                    <td className="w-12 select-none border-r border-current/10 px-2 py-0.5 text-right">
                      {lineNum}
                    </td>
                    <td className="whitespace-pre px-3 py-0.5">{line || " "}</td>
                  </tr>
                );
              })}

              {citedLines.map(({ line, lineNum }) => {
                return (
                  <tr
                    key={`cited-${lineNum}`}
                    className="bg-sky-500/15 dark:bg-sky-400/15"
                  >
                    <td className="w-12 select-none border-r border-sky-600/40 px-2 py-0.5 text-right font-semibold text-sky-700 dark:border-sky-400/40 dark:text-sky-300">
                      {lineNum}
                    </td>
                    <td className="whitespace-pre px-3 py-0.5">{line || " "}</td>
                  </tr>
                );
              })}

              {afterLines.map(({ line, lineNum }) => {
                return (
                  <tr key={`after-${lineNum}`} className="text-secondary opacity-70">
                    <td className="w-12 select-none border-r border-current/10 px-2 py-0.5 text-right">
                      {lineNum}
                    </td>
                    <td className="whitespace-pre px-3 py-0.5">{line || " "}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}
