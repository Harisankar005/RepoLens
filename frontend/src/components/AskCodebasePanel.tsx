import { FormEvent, Fragment, useEffect, useId, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ExternalLink,
  Eye,
  Loader2,
  Send,
  Sparkles,
  Square,
} from "lucide-react";

import {
  type IndexedFileItem,
  type LanguageStat,
  type SymbolItem,
} from "../api/repositories";
import {
  type CitationItem,
  type EmbeddingStatusResponse,
  type RetrievalMode,
  type StreamCitationsPayload,
  type StreamDonePayload,
  type StreamRetrievalPayload,
  streamAskRepository,
} from "../api/retrieval";
import { CitationSourceViewer } from "./CitationSourceViewer";
import { StatusBadge } from "./StatusBadge";

interface AskCodebasePanelProps {
  repoId: string;
  snapshotId?: string | null;
  repoOwner: string;
  repoName: string;
  languages: LanguageStat[];
  files: IndexedFileItem[];
  symbols: SymbolItem[];
  embeddingStatus: EmbeddingStatusResponse | null;
}

function buildExampleQuestions(
  repoOwner: string,
  repoName: string,
  languages: LanguageStat[],
  files: IndexedFileItem[],
  symbols: SymbolItem[],
): string[] {
  const questions: string[] = [];
  if (symbols.length > 0) {
    const firstSym = symbols[0];
    questions.push(
      `How does ${firstSym.qualified_name} in ${firstSym.file_path} work?`,
    );
  }
  if (files.length > 0) {
    questions.push(
      `What is the main responsibility of ${files[0].path} in ${repoOwner}/${repoName}?`,
    );
  }
  const primaryLang = languages[0]?.language;
  if (primaryLang) {
    questions.push(
      `Where are errors, validation, or configuration handled in the ${primaryLang} code?`,
    );
  } else {
    questions.push(`What are the core entry points of ${repoOwner}/${repoName}?`);
  }
  return questions.slice(0, 3);
}

const INLINE_EID_REGEX = /(\[E\d+(?:\s*,\s*E\d+)*\])/g;

export function AskCodebasePanel({
  repoId,
  snapshotId,
  repoOwner,
  repoName,
  languages,
  files,
  symbols,
  embeddingStatus,
}: AskCodebasePanelProps) {
  const questionInputId = useId();
  const modeId = useId();

  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState<RetrievalMode>(
    embeddingStatus?.embedding_ready ? "hybrid" : "lexical",
  );
  const [streaming, setStreaming] = useState(false);
  const [answerText, setAnswerText] = useState("");
  const [retrievalInfo, setRetrievalInfo] = useState<StreamRetrievalPayload | null>(null);
  const [citationInfo, setCitationInfo] = useState<StreamCitationsPayload | null>(null);
  const [doneInfo, setDoneInfo] = useState<StreamDonePayload | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [selectedCitation, setSelectedCitation] = useState<{
    chunkId: string;
    evidenceId: string;
  } | null>(null);

  const abortRef = useRef<AbortController | null>(null);

  useEffect(() => () => abortRef.current?.abort(), []);

  const exampleQuestions = useMemo(
    () => buildExampleQuestions(repoOwner, repoName, languages, files, symbols),
    [repoOwner, repoName, languages, files, symbols],
  );

  const citationByEvidenceId = useMemo(() => {
    const map = new Map<string, CitationItem>();
    for (const cit of citationInfo?.citations ?? []) {
      map.set(cit.evidence_id, cit);
    }
    return map;
  }, [citationInfo]);

  async function runQuestion(qText: string) {
    const trimmed = qText.trim();
    if (!trimmed) return;

    abortRef.current?.abort();
    const controller = new AbortController();
    abortRef.current = controller;
    const isCurrent = () => abortRef.current === controller && !controller.signal.aborted;

    setStreaming(true);
    setError(null);
    setAnswerText("");
    setRetrievalInfo(null);
    setCitationInfo(null);
    setDoneInfo(null);
    setSelectedCitation(null);

    try {
      await streamAskRepository(
        repoId,
        { question: trimmed, mode, top_k: 8, snapshot_id: snapshotId ?? undefined },
        {
          onRetrieval: (payload) => { if (isCurrent()) setRetrievalInfo(payload); },
          onDelta: (delta) => { if (isCurrent()) setAnswerText((prev) => prev + delta); },
          onCitations: (payload) => { if (isCurrent()) setCitationInfo(payload); },
          onDone: (payload) => {
            if (!isCurrent()) return;
            setDoneInfo(payload);
            setAnswerText(payload.answer);
          },
          onError: (errPayload) => {
            if (!isCurrent()) return;
            setAnswerText("");
            setCitationInfo(null);
            setDoneInfo(null);
            setError(`${errPayload.message} (${errPayload.code})`);
          },
        },
        controller.signal,
      );
    } catch (err) {
      if (!isCurrent()) return;
      if (err instanceof DOMException && err.name === "AbortError") {
        setAnswerText("");
        setCitationInfo(null);
        return;
      }
      setAnswerText("");
      setCitationInfo(null);
      setDoneInfo(null);
      setError(err instanceof Error ? err.message : "Failed to answer question.");
    } finally {
      if (abortRef.current === controller) {
        abortRef.current = null;
        setStreaming(false);
      }
    }
  }

  function handleSubmit(e: FormEvent) {
    e.preventDefault();
    void runQuestion(question);
  }

  function handleCancel() {
    abortRef.current?.abort();
    abortRef.current = null;
    setStreaming(false);
    setAnswerText("");
    setCitationInfo(null);
    setDoneInfo(null);
    setSelectedCitation(null);
  }

  function renderAnswerWithCitations(text: string) {
    const parts = text.split(INLINE_EID_REGEX);
    return parts.map((part, idx) => {
      if (/^\[E\d+(?:\s*,\s*E\d+)*\]$/.test(part)) {
        const ids = part.slice(1, -1).split(",").map((s) => s.trim());
        return (
          <span key={`cit-${idx}`} className="inline-flex flex-wrap items-center gap-1 mx-0.5">
            {ids.map((eid) => {
              const cit = citationByEvidenceId.get(eid);
              const targetChunkId = cit?.chunk_id;
              if (!targetChunkId) {
                return (
                  <span key={eid} className="font-mono text-xs text-secondary">
                    [{eid}]
                  </span>
                );
              }
              return (
                <button
                  key={eid}
                  type="button"
                  onClick={() => setSelectedCitation({ chunkId: targetChunkId, evidenceId: eid })}
                  title={cit ? `${cit.file_path} L${cit.start_line}-L${cit.end_line}` : eid}
                  className="inline-flex items-center rounded bg-sky-600/15 px-1.5 py-0.5 font-mono text-xs font-bold text-sky-700 hover:bg-sky-600/25 dark:bg-sky-400/20 dark:text-sky-300"
                >
                  [{eid}]
                </button>
              );
            })}
          </span>
        );
      }
      return <Fragment key={`txt-${idx}`}>{part}</Fragment>;
    });
  }

  const displayedStatus = doneInfo?.grounding_status ?? citationInfo?.grounding_status ?? null;
  const isInsufficient = Boolean(
    doneInfo?.insufficient_evidence ?? citationInfo?.insufficient_evidence,
  );

  return (
    <div className="pt-4 space-y-4">
      {exampleQuestions.length > 0 && (
        <div>
          <p className="text-secondary flex items-center gap-1.5 text-xs font-medium">
            <Sparkles className="h-3.5 w-3.5" aria-hidden="true" />
            <span>Example Questions for {repoOwner}/{repoName}</span>
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            {exampleQuestions.map((ex) => (
              <button
                key={ex}
                type="button"
                disabled={streaming}
                onClick={() => {
                  setQuestion(ex);
                  void runQuestion(ex);
                }}
                className="surface-muted min-h-9 rounded-md px-3 py-1.5 text-left text-xs hover:bg-current/5 disabled:opacity-50"
              >
                {ex}
              </button>
            ))}
          </div>
        </div>
      )}

      <form onSubmit={handleSubmit} className="space-y-3">
        <div className="flex flex-wrap items-end gap-3">
          <div className="min-w-64 flex-1 flex flex-col gap-1">
            <label htmlFor={questionInputId} className="text-xs font-medium">
              Ask a Question About {repoOwner}/{repoName}
            </label>
            <input
              id={questionInputId}
              type="text"
              value={question}
              onChange={(e) => setQuestion(e.target.value)}
              placeholder="e.g. How is job ownership fenced and verified during persistence?"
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
              disabled={streaming}
              className="surface-muted min-h-11 rounded-md px-3 py-2 text-xs font-medium"
            >
              <option value="hybrid">Hybrid (RRF)</option>
              <option value="lexical">Lexical (Code)</option>
              <option value="dense">Dense (Semantic)</option>
            </select>
          </div>

          {streaming ? (
            <button
              type="button"
              onClick={handleCancel}
              className="inline-flex min-h-11 items-center gap-2 rounded-md bg-rose-700 px-4 py-2 text-sm font-semibold text-white hover:bg-rose-800"
            >
              <Square className="h-4 w-4" aria-hidden="true" />
              <span>Stop</span>
            </button>
          ) : (
            <button
              type="submit"
              disabled={!question.trim()}
              className="inline-flex min-h-11 items-center gap-2 rounded-md bg-sky-700 px-4 py-2 text-sm font-semibold text-white hover:bg-sky-800 disabled:opacity-50 dark:bg-sky-500 dark:text-slate-950 dark:hover:bg-sky-400"
            >
              <Send className="h-4 w-4" aria-hidden="true" />
              <span>Ask Codebase</span>
            </button>
          )}
        </div>
      </form>

      {error && (
        <div
          role="alert"
          className="flex items-start gap-2 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-700 dark:text-rose-400"
        >
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
          <span>{error}</span>
        </div>
      )}

      {(streaming || answerText || retrievalInfo) && (
        <div aria-live="polite" className="surface-muted rounded-xl p-4 space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2 border-b border-current/10 pb-2.5">
            <div className="flex flex-wrap items-center gap-2">
              {streaming && (
                <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-sky-700 dark:text-sky-300">
                  <Loader2 className="h-3.5 w-3.5 animate-spin" aria-hidden="true" />
                  <span>Retrieving & verifying grounded answer…</span>
                </span>
              )}
              {displayedStatus && <StatusBadge status={displayedStatus} />}
              {retrievalInfo && (
                <span className="text-secondary font-mono text-xs">
                  {retrievalInfo.chunks.length} evidence chunks · commit{" "}
                  {retrievalInfo.commit_sha.slice(0, 8)}
                </span>
              )}
            </div>
            {doneInfo && (
              <span className="text-secondary font-mono text-xs">
                {doneInfo.model_name} · {doneInfo.usage.total_tokens} tok ·{" "}
                {doneInfo.latency_ms.total_ms.toFixed(0)} ms
              </span>
            )}
          </div>

          {isInsufficient && (
            <div
              role="status"
              className="flex items-start gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-3 text-xs text-amber-800 dark:text-amber-300"
            >
              <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0" aria-hidden="true" />
              <span>
                Insufficient evidence was found in the indexed repository snapshot to fully
                support an answer with valid citations.
              </span>
            </div>
          )}

          {answerText && (
            <div className="whitespace-pre-wrap text-sm leading-relaxed">
              {renderAnswerWithCitations(answerText)}
            </div>
          )}

          {citationInfo && citationInfo.citations.length > 0 && (
            <div className="border-t border-current/10 pt-3">
              <h4 className="text-xs font-semibold uppercase tracking-wider text-secondary">
                Source Citations (provenance checked) ({citationInfo.citations.length})
              </h4>
              <ul className="mt-2 grid gap-2 sm:grid-cols-2">
                {citationInfo.citations.map((cit) => (
                  <li
                    key={`${cit.evidence_id}-${cit.chunk_id}`}
                    className="surface-card flex items-center justify-between gap-2 rounded-lg p-2.5 text-xs"
                  >
                    <div className="min-w-0">
                      <p className="truncate font-mono font-semibold">
                        <span className="text-sky-700 dark:text-sky-300">[{cit.evidence_id}]</span>{" "}
                        {cit.file_path}
                      </p>
                      <p className="text-secondary truncate font-mono">
                        L{cit.start_line}–L{cit.end_line}
                        {cit.qualified_name ? ` · ${cit.qualified_name}` : ""}
                      </p>
                    </div>
                    <div className="flex shrink-0 items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() =>
                          setSelectedCitation({
                            chunkId: cit.chunk_id,
                            evidenceId: cit.evidence_id,
                          })
                        }
                        className="surface-muted inline-flex min-h-8 items-center gap-1 rounded px-2 py-1 font-semibold hover:bg-current/5"
                      >
                        <Eye className="h-3.5 w-3.5" aria-hidden="true" />
                        <span>View</span>
                      </button>
                      <a
                        href={cit.github_url}
                        target="_blank"
                        rel="noreferrer"
                        aria-label={`Open ${cit.file_path} on GitHub`}
                        className="surface-muted inline-flex min-h-8 items-center rounded p-1.5 hover:underline"
                      >
                        <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
                      </a>
                    </div>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}

      {selectedCitation && (
        <CitationSourceViewer
          repoId={repoId}
          chunkId={selectedCitation.chunkId}
          evidenceId={selectedCitation.evidenceId}
          onClose={() => setSelectedCitation(null)}
        />
      )}
    </div>
  );
}
