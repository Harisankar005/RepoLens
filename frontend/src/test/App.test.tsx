import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import { AskCodebasePanel } from "../components/AskCodebasePanel";
import { DependencyGraphPanel } from "../components/DependencyGraphPanel";

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("RepoLens App", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders live liveness and dependency readiness statuses from the API", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return jsonResponse({
          status: "ok",
          service: "RepoLens",
          version: "0.2.0",
          phase: "phase-2-repository-indexing",
          timestamp: "2026-12-29T00:00:00Z",
        });
      }
      if (url.endsWith("/ready")) {
        return jsonResponse({
          status: "ready",
          service: "RepoLens",
          version: "0.2.0",
          timestamp: "2026-12-29T00:00:00Z",
          checks: {
            postgres: {
              name: "postgres",
              status: "ok",
              latency_ms: 2.1,
              detail: "Connected and pgvector extension verified.",
              metadata: { pgvector_installed: true },
            },
            redis: {
              name: "redis",
              status: "ok",
              latency_ms: 0.9,
              detail: "Connected and PING succeeded.",
              metadata: {},
            },
          },
        });
      }
      if (url.includes("/api/v1/repositories")) {
        return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 });
      }
      return jsonResponse({
        service: "RepoLens",
        version: "0.2.0",
        phase: "phase-2-repository-indexing",
        environment: "test",
        targets: {
          postgres: "localhost:5432/repolens",
          redis: "localhost:6379/0",
        },
        integrations: {
          gemini_api_key_configured: false,
          github_token_configured: false,
        },
        capabilities: [
          {
            id: "foundation-api",
            name: "Control Plane, Liveness & Readiness Probes",
            target_phase: "Phase 1",
            status: "implemented",
            summary: "FastAPI control plane.",
          },
        ],
      });
    });

    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    expect(
      screen.getByRole("heading", { level: 1, name: /RepoLens Control Plane/i }),
    ).toBeInTheDocument();

    await waitFor(() => {
      expect(screen.getByText(/Online/i)).toBeInTheDocument();
      expect(screen.getByText(/Ready \(HTTP 200\)/i)).toBeInTheDocument();
    });

    expect(screen.getByText("postgres")).toBeInTheDocument();
    expect(screen.getByText("redis")).toBeInTheDocument();
    expect(screen.getByText(/Connected and pgvector extension verified\./i)).toBeInTheDocument();
  });

  it("displays an explicit error alert when the backend is unreachable", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));

    render(<App />);

    await waitFor(() => {
      expect(screen.getAllByRole("alert").some((alert) => /Backend Connection Failed/i.test(alert.textContent ?? ""))).toBe(true);
      expect(screen.getByText(/Repository list: Failed to fetch/i)).toBeInTheDocument();
    });
  });

  it("displays repository metrics, language distribution, files, and symbols from live endpoints", async () => {
    const repoId = "11111111-1111-1111-1111-111111111111";
    const snapId = "22222222-2222-2222-2222-222222222222";
    const jobId = "33333333-3333-3333-3333-333333333333";

    const repoSummary = {
      id: repoId,
      canonical_url: "https://github.com/pallets/flask",
      owner: "pallets",
      name: "flask",
      default_branch: "main",
      latest_snapshot_id: snapId,
      latest_snapshot: {
        id: snapId,
        repository_id: repoId,
        commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
        branch_or_ref: "main",
        status: "completed",
        parser_config_version: "ts-0.24-v1",
        chunk_config: { max_chars: 1800 },
        file_count: 12,
        skipped_file_count: 2,
        failed_file_count: 0,
        chunk_count: 34,
        symbol_count: 19,
        total_source_bytes: 4096,
        clone_duration_ms: 420,
        parse_duration_ms: 150,
        persist_duration_ms: 80,
        started_at: "2026-12-29T00:00:00Z",
        completed_at: "2026-12-29T00:00:02Z",
        created_at: "2026-12-29T00:00:00Z",
      },
      latest_job: {
        id: jobId,
        repository_id: repoId,
        snapshot_id: snapId,
        requested_ref: "main",
        resolved_commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
        status: "completed",
        current_stage: "completed",
        attempt_count: 1,
        max_attempts: 3,
        cancel_requested: false,
        discovered_files: 12,
        processed_files: 12,
        produced_chunks: 34,
        extracted_symbols: 19,
        elapsed_seconds: 2.0,
        error_code: null,
        error_message: null,
        retryable: false,
        worker_id: "worker-1",
        heartbeat_at: null,
        next_retry_at: null,
        started_at: "2026-12-29T00:00:00Z",
        completed_at: "2026-12-29T00:00:02Z",
        created_at: "2026-12-29T00:00:00Z",
        updated_at: "2026-12-29T00:00:02Z",
      },
      created_at: "2026-12-29T00:00:00Z",
      updated_at: "2026-12-29T00:00:02Z",
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return jsonResponse({
          status: "ok",
          service: "RepoLens",
          version: "0.2.0",
          phase: "phase-2-repository-indexing",
          timestamp: "2026-12-29T00:00:00Z",
        });
      }
      if (url.endsWith("/ready")) {
        return jsonResponse({
          status: "ready",
          service: "RepoLens",
          version: "0.2.0",
          timestamp: "2026-12-29T00:00:00Z",
          checks: {},
        });
      }
      if (url.endsWith("/api/v1/system/info")) {
        return jsonResponse({
          service: "RepoLens",
          version: "0.2.0",
          phase: "phase-2-repository-indexing",
          environment: "test",
          targets: { postgres: "localhost:5432/repolens", redis: "localhost:6379/0" },
          integrations: { gemini_api_key_configured: false, github_token_configured: false },
          capabilities: [],
        });
      }
      if (url.includes(`/api/v1/repositories/${repoId}/files`)) {
        return jsonResponse({
          snapshot_id: snapId,
          items: [
            {
              id: "f1",
              snapshot_id: snapId,
              path: "src/flask/app.py",
              language: "python",
              size_bytes: 2048,
              content_sha256: "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
              line_count: 85,
              parse_status: "parsed_ast",
              parse_error: null,
              created_at: "2026-12-29T00:00:00Z",
            },
          ],
          total: 1,
          limit: 25,
          offset: 0,
        });
      }
      if (url.includes(`/api/v1/repositories/${repoId}/symbols`)) {
        return jsonResponse({
          snapshot_id: snapId,
          items: [
            {
              id: "s1",
              snapshot_id: snapId,
              file_id: "f1",
              file_path: "src/flask/app.py",
              language: "python",
              name: "Flask",
              qualified_name: "Flask",
              symbol_type: "class",
              scope: null,
              signature: "class Flask(App)",
              docstring: null,
              start_line: 10,
              end_line: 80,
              start_byte: 100,
              end_byte: 1900,
              metadata: {},
              created_at: "2026-12-29T00:00:00Z",
            },
          ],
          total: 1,
          limit: 25,
          offset: 0,
        });
      }
      if (url.endsWith(`/api/v1/repositories/${repoId}`)) {
        return jsonResponse({
          repository: repoSummary,
          language_distribution: [
            { language: "python", file_count: 12, line_count: 600, total_bytes: 4096 },
          ],
        });
      }
      return jsonResponse({ items: [repoSummary], total: 1, limit: 50, offset: 0 });
    });

    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await waitFor(() => {
      expect(screen.getAllByText("src/flask/app.py").length).toBeGreaterThanOrEqual(1);
    });

    expect(screen.getByText("Indexed Repositories (1)")).toBeInTheDocument();
    expect(screen.getByText("abcdef1234567890abcdef1234567890abcdef12")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /Symbols \(1\)/i }));
    await waitFor(() => {
      expect(screen.getByText("class Flask(App)")).toBeInTheDocument();
    });
  });

  it("validates invalid repository URLs before submitting", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/api/v1/repositories")) {
          return jsonResponse({ items: [], total: 0, limit: 50, offset: 0 });
        }
        return jsonResponse({
          status: "ok",
          service: "RepoLens",
          version: "0.2.0",
          phase: "p2",
          timestamp: "2026-12-29T00:00:00Z",
          checks: {},
          targets: { postgres: "x", redis: "y" },
          integrations: {},
          capabilities: [],
        });
      }),
    );

    render(<App />);
    const input = screen.getByLabelText(/GitHub Repository URL/i);
    fireEvent.change(input, { target: { value: "file:///etc/passwd" } });
    fireEvent.click(screen.getByRole("button", { name: /Index Repository/i }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(/Only public https:\/\/github\.com/i);
    });
  });

  it("supports embedding readiness, code search, streaming Q&A, and clickable source citations", async () => {
    const repoId = "11111111-1111-1111-1111-111111111111";
    const snapId = "22222222-2222-2222-2222-222222222222";
    const chunkId = "44444444-4444-4444-4444-444444444444";

    const repoSummary = {
      id: repoId,
      canonical_url: "https://github.com/pallets/flask",
      owner: "pallets",
      name: "flask",
      default_branch: "main",
      latest_snapshot_id: snapId,
      latest_snapshot: {
        id: snapId,
        repository_id: repoId,
        commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
        branch_or_ref: "main",
        status: "completed",
        parser_config_version: "ts-0.24-v1",
        chunk_config: { max_chars: 1800 },
        file_count: 1,
        skipped_file_count: 0,
        failed_file_count: 0,
        chunk_count: 1,
        symbol_count: 1,
        total_source_bytes: 200,
        clone_duration_ms: 100,
        parse_duration_ms: 50,
        persist_duration_ms: 20,
        started_at: "2026-12-30T00:00:00Z",
        completed_at: "2026-12-30T00:00:01Z",
        created_at: "2026-12-30T00:00:00Z",
      },
      latest_job: null,
      created_at: "2026-12-30T00:00:00Z",
      updated_at: "2026-12-30T00:00:01Z",
    };

    const sseBody = new ReadableStream({
      start(controller) {
        const enc = new TextEncoder();
        controller.enqueue(
          enc.encode(
            `event: retrieval\ndata: ${JSON.stringify({
              repository_id: repoId,
              snapshot_id: snapId,
              commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
              mode: "hybrid",
              retrieval_ms: 12.5,
              chunks: [
                {
                  evidence_id: "E1",
                  chunk_id: chunkId,
                  file_path: "src/flask/app.py",
                  language: "python",
                  chunk_type: "class",
                  qualified_name: "Flask",
                  start_line: 10,
                  end_line: 20,
                  dense_rank: 1,
                  dense_score: 0.91,
                  lexical_rank: 1,
                  lexical_score: 1.5,
                  rrf_score: 0.0328,
                  fused_rank: 1,
                  retrieval_sources: ["dense", "lexical"],
                  github_url:
                    "https://github.com/pallets/flask/blob/abcdef1234567890abcdef1234567890abcdef12/src/flask/app.py#L10-L20",
                },
              ],
            })}\n\n`,
          ),
        );
        controller.enqueue(
          enc.encode(`event: delta\ndata: ${JSON.stringify({ text: "Flask defines the WSGI app [E1]." })}\n\n`),
        );
        controller.enqueue(
          enc.encode(
            `event: citations\ndata: ${JSON.stringify({
              citations: [
                {
                  evidence_id: "E1",
                  chunk_id: chunkId,
                  snapshot_id: snapId,
                  repository_id: repoId,
                  commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
                  file_path: "src/flask/app.py",
                  language: "python",
                  qualified_name: "Flask",
                  start_line: 10,
                  end_line: 20,
                  source_excerpt: "class Flask:\n    pass",
                  github_url:
                    "https://github.com/pallets/flask/blob/abcdef1234567890abcdef1234567890abcdef12/src/flask/app.py#L10-L20",
                },
              ],
              insufficient_evidence: false,
              grounding_status: "verified",
              repair_applied: false,
            })}\n\n`,
          ),
        );
        controller.enqueue(
          enc.encode(
            `event: done\ndata: ${JSON.stringify({
              answer: "Flask defines the WSGI app [E1].",
              insufficient_evidence: false,
              grounding_status: "verified",
              repair_applied: false,
              model_name: "gemini-helium",
              usage: { input_tokens: 100, output_tokens: 15, total_tokens: 115, reported_by_provider: true },
              latency_ms: { retrieval_ms: 12.5, generation_ms: 80.0, total_ms: 92.5 },
            })}\n\n`,
          ),
        );
        controller.close();
      },
    });

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/health")) {
          return jsonResponse({ status: "ok", service: "RepoLens", version: "0.3.0", phase: "p3", timestamp: "2026-12-30T00:00:00Z" });
        }
        if (url.endsWith("/ready")) {
          return jsonResponse({ status: "ready", service: "RepoLens", version: "0.3.0", timestamp: "2026-12-30T00:00:00Z", checks: {} });
        }
        if (url.endsWith("/api/v1/system/info")) {
          return jsonResponse({
            service: "RepoLens",
            version: "0.3.0",
            phase: "phase-3-hybrid-retrieval-rag",
            environment: "test",
            targets: { postgres: "localhost:5432/repolens", redis: "localhost:6379/0" },
            integrations: { gemini_api_key_configured: true, github_token_configured: false },
            capabilities: [],
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/embedding-status`)) {
          return jsonResponse({
            repository_id: repoId,
            indexing_ready: true,
            latest_snapshot_id: snapId,
            snapshot_id: snapId,
            commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
            embedding_ready: true,
            embedding_status: "ready",
            provider_name: "gemini",
            model_name: "gemini-embedding-001",
            dimensions: 1536,
            config_version: "emb-v1",
            total_chunks: 1,
            embedded_chunks: 1,
            last_error_code: null,
            last_error_message: null,
            ready_at: "2026-12-30T00:00:02Z",
            latest_job: null,
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/search`)) {
          return jsonResponse({
            repository_id: repoId,
            snapshot_id: snapId,
            commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
            mode: "hybrid",
            vector_search_mode: "hnsw",
            rrf_k: 60,
            model_name: "gemini-embedding-001",
            dimensions: 1536,
            config_version: "emb-v1",
            query_embedding_ms: 4.0,
            dense_db_ms: 2.0,
            lexical_db_ms: 1.5,
            fusion_ms: 0.2,
            total_ms: 7.7,
            dense_candidate_count: 1,
            lexical_candidate_count: 1,
            hnsw_fallback_used: false,
            items: [
              {
                chunk_id: chunkId,
                snapshot_id: snapId,
                file_id: "f1",
                file_path: "src/flask/app.py",
                language: "python",
                chunk_type: "class",
                qualified_name: "Flask",
                start_line: 10,
                end_line: 20,
                source_text: "class Flask:\n    pass",
                char_count: 21,
                dense_rank: 1,
                dense_score: 0.91,
                lexical_rank: 1,
                lexical_score: 1.5,
                lexical_ts_score: 0.5,
                lexical_trgm_score: 0.4,
                lexical_exact_match: true,
                rrf_score: 0.0328,
                fused_rank: 1,
                retrieval_sources: ["dense", "lexical"],
                github_url: "https://github.com/pallets/flask/blob/abcdef1234567890abcdef1234567890abcdef12/src/flask/app.py#L10-L20",
              },
            ],
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/ask/stream`)) {
          return new Response(sseBody, {
            status: 200,
            headers: { "Content-Type": "text/event-stream" },
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/chunks/${chunkId}`)) {
          return jsonResponse({
            chunk_id: chunkId,
            snapshot_id: snapId,
            repository_id: repoId,
            commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
            file_id: "f1",
            file_path: "src/flask/app.py",
            language: "python",
            chunk_type: "class",
            qualified_name: "Flask",
            start_line: 10,
            end_line: 11,
            source_text: "class Flask:\n    pass",
            context_before: "# header",
            context_after: "# footer",
            context_start_line: 9,
            context_end_line: 12,
            github_url: "https://github.com/pallets/flask/blob/abcdef1234567890abcdef1234567890abcdef12/src/flask/app.py#L10-L11",
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/files`)) {
          return jsonResponse({
            snapshot_id: snapId,
            items: [
              {
                id: "f1",
                snapshot_id: snapId,
                path: "src/flask/app.py",
                language: "python",
                size_bytes: 200,
                content_sha256: "0123456789abcdef",
                line_count: 20,
                parse_status: "parsed_ast",
                parse_error: null,
                created_at: "2026-12-30T00:00:00Z",
              },
            ],
            total: 1,
            limit: 25,
            offset: 0,
          });
        }
        if (url.includes(`/api/v1/repositories/${repoId}/symbols`)) {
          return jsonResponse({
            snapshot_id: snapId,
            items: [
              {
                id: "s1",
                snapshot_id: snapId,
                file_id: "f1",
                file_path: "src/flask/app.py",
                language: "python",
                name: "Flask",
                qualified_name: "Flask",
                symbol_type: "class",
                scope: null,
                signature: "class Flask",
                docstring: null,
                start_line: 10,
                end_line: 20,
                start_byte: 0,
                end_byte: 21,
                metadata: {},
                created_at: "2026-12-30T00:00:00Z",
              },
            ],
            total: 1,
            limit: 25,
            offset: 0,
          });
        }
        if (url.endsWith(`/api/v1/repositories/${repoId}`)) {
          return jsonResponse({
            repository: repoSummary,
            language_distribution: [
              { language: "python", file_count: 1, line_count: 20, total_bytes: 200 },
            ],
          });
        }
        return jsonResponse({ items: [repoSummary], total: 1, limit: 50, offset: 0 });
      }),
    );

    render(<App />);

    await waitFor(() => {
      expect(screen.getByText("Embeddings Ready")).toBeInTheDocument();
    });

    // Switch to Code Search tab and search
    fireEvent.click(screen.getByRole("tab", { name: /Code Search/i }));
    const searchInput = screen.getByLabelText(/Search Query/i);
    fireEvent.change(searchInput, { target: { value: "Flask" } });
    fireEvent.click(screen.getByRole("button", { name: /Search Code/i }));

    await waitFor(() => {
      expect(screen.getByText(/RRF 0\.0328/i)).toBeInTheDocument();
    });

    // Switch to Ask Codebase tab, run streamed Q&A, click citation [E1]
    fireEvent.click(screen.getByRole("tab", { name: /Ask Codebase/i }));
    const askInput = screen.getByLabelText(/Ask a Question About/i);
    fireEvent.change(askInput, { target: { value: "What is Flask?" } });
    fireEvent.click(screen.getByRole("button", { name: /Ask Codebase/i }));

    await waitFor(() => {
      expect(screen.getByText(/Flask defines the WSGI app/i)).toBeInTheDocument();
      expect(screen.getByText("Verified Citations")).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "[E1]" }));
    await waitFor(() => {
      expect(screen.getByLabelText("Cited source code viewer")).toBeInTheDocument();
      expect(screen.getByText("# header")).toBeInTheDocument();
    });
  });

  it("clears unverified SSE drafts on error and never renders unverified citations as clickable", async () => {
    const repoId = "11111111-1111-1111-1111-111111111111";
    const snapId = "22222222-2222-2222-2222-222222222222";
    const chunkId = "44444444-4444-4444-4444-444444444444";

    let callIndex = 0;
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        callIndex += 1;
        const enc = new TextEncoder();
        if (callIndex === 1) {
          return new Response(
            new ReadableStream({
              start(controller) {
                controller.enqueue(
                  enc.encode(
                    `event: retrieval\ndata: ${JSON.stringify({
                      repository_id: repoId,
                      snapshot_id: snapId,
                      commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
                      mode: "hybrid",
                      retrieval_ms: 5.0,
                      chunks: [
                        {
                          evidence_id: "E99",
                          chunk_id: chunkId,
                          file_path: "src/app.py",
                          language: "python",
                          chunk_type: "function",
                          qualified_name: "run",
                          start_line: 1,
                          end_line: 5,
                          dense_rank: 1,
                          dense_score: 0.9,
                          lexical_rank: null,
                          lexical_score: null,
                          rrf_score: 0.016,
                          fused_rank: 1,
                          retrieval_sources: ["dense"],
                          github_url: "https://github.com/o/r/blob/abc/src/app.py#L1-L5",
                        },
                      ],
                    })}\n\n`,
                  ),
                );
                controller.enqueue(
                  enc.encode(`event: delta\ndata: ${JSON.stringify({ text: "Unverified draft [E99]." })}\n\n`),
                );
                controller.enqueue(
                  enc.encode(
                    `event: error\ndata: ${JSON.stringify({ code: "citation_verification_failed", message: "Citation integrity check failed." })}\n\n`,
                  ),
                );
                controller.close();
              },
            }),
            { status: 200, headers: { "Content-Type": "text/event-stream" } },
          );
        }

        return new Response(
          new ReadableStream({
            start(controller) {
              controller.enqueue(
                enc.encode(`event: delta\ndata: ${JSON.stringify({ text: "Verified claim without [E99] link." })}\n\n`),
              );
              controller.enqueue(
                enc.encode(
                  `event: citations\ndata: ${JSON.stringify({
                    citations: [],
                    insufficient_evidence: false,
                    grounding_status: "verified",
                    repair_applied: false,
                  })}\n\n`,
                ),
              );
              controller.enqueue(
                enc.encode(
                  `event: done\ndata: ${JSON.stringify({
                    answer: "Verified claim without [E99] link.",
                    insufficient_evidence: false,
                    grounding_status: "verified",
                    repair_applied: false,
                    model_name: "gemini-helium",
                    usage: { input_tokens: 10, output_tokens: 5, total_tokens: 15, reported_by_provider: true },
                    latency_ms: { retrieval_ms: 5, generation_ms: 10, total_ms: 15 },
                  })}\n\n`,
                ),
              );
              controller.close();
            },
          }),
          { status: 200, headers: { "Content-Type": "text/event-stream" } },
        );
      }),
    );

    render(
      <AskCodebasePanel
        repoId={repoId}
        repoOwner="o"
        repoName="r"
        languages={[]}
        files={[]}
        symbols={[]}
        embeddingStatus={{
          repository_id: repoId,
          indexing_ready: true,
          latest_snapshot_id: snapId,
          snapshot_id: snapId,
          commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
          embedding_ready: true,
          embedding_status: "ready",
          provider_name: "gemini",
          model_name: "gemini-embedding-001",
          dimensions: 1536,
          config_version: "emb-v1",
          total_chunks: 1,
          embedded_chunks: 1,
          last_error_code: null,
          last_error_message: null,
          ready_at: "2026-12-30T00:00:00Z",
          latest_job: null,
        }}
      />,
    );

    const input = screen.getByLabelText(/Ask a Question About/i);
    fireEvent.change(input, { target: { value: "Question 1?" } });
    fireEvent.click(screen.getByRole("button", { name: /Ask Codebase/i }));

    await waitFor(() => {
      expect(screen.getByText(/Citation integrity check failed/i)).toBeInTheDocument();
    });
    expect(screen.queryByText(/Unverified draft/i)).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "Question 2?" } });
    fireEvent.click(screen.getByRole("button", { name: /Ask Codebase/i }));

    await waitFor(() => {
      expect(screen.getByText(/Verified claim without/i)).toBeInTheDocument();
    });
    expect(screen.queryByRole("button", { name: "[E99]" })).not.toBeInTheDocument();
  });

  it("renders DependencyGraphPanel with bounded neighborhood, impact mode, and cycle views", async () => {
    const repoId = "44444444-4444-4444-4444-444444444444";
    const snapId = "55555555-5555-5555-5555-555555555555";
    const nodeCore = "66666666-6666-6666-6666-666666666661";
    const nodeSvc = "66666666-6666-6666-6666-666666666662";

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/graph/summary")) {
          return new Response(
            JSON.stringify({
              repository_id: repoId,
              snapshot_id: snapId,
              commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
              total_nodes: 4,
              total_edges: 3,
              node_counts_by_type: { file: 2, symbol: 1, external_module: 1 },
              edge_counts_by_type: { imports: 2, calls: 1 },
              edge_counts_by_target_kind: { internal: 2, external: 1 },
              resolution_counts: { resolved_internal: 2, resolved_external: 1 },
              cycle_count: 1,
              cyclic_node_count: 2,
              top_depended_files: [
                {
                  id: nodeCore,
                  node_key: "file:app/core.py",
                  node_type: "file",
                  label: "app/core.py",
                  qualified_name: "app/core.py",
                  language: "python",
                  file_id: "f1",
                  symbol_id: null,
                  file_path: "app/core.py",
                  start_line: 1,
                  end_line: 20,
                  is_external: false,
                  is_unresolved: false,
                  in_degree: 3,
                  out_degree: 0,
                  in_cycle: true,
                  depth: 0,
                  github_url: "https://github.com/o/r/blob/abc/app/core.py#L1-L20",
                  metadata_json: {},
                },
              ],
              top_depended_symbols: [],
              languages: { python: 3 },
            }),
            { status: 200 },
          );
        }
        if (url.includes("/graph/neighborhood")) {
          return new Response(
            JSON.stringify({
              repository_id: repoId,
              snapshot_id: snapId,
              commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
              root_node: {
                id: nodeCore,
                node_key: "file:app/core.py",
                node_type: "file",
                label: "app/core.py",
                qualified_name: "app/core.py",
                language: "python",
                file_id: "f1",
                symbol_id: null,
                file_path: "app/core.py",
                start_line: 1,
                end_line: 20,
                is_external: false,
                is_unresolved: false,
                in_degree: 3,
                out_degree: 0,
                in_cycle: true,
                depth: 0,
                github_url: "https://github.com/o/r/blob/abc/app/core.py#L1-L20",
                metadata_json: {},
              },
              nodes: [
                {
                  id: nodeCore,
                  node_key: "file:app/core.py",
                  node_type: "file",
                  label: "app/core.py",
                  qualified_name: "app/core.py",
                  language: "python",
                  file_id: "f1",
                  symbol_id: null,
                  file_path: "app/core.py",
                  start_line: 1,
                  end_line: 20,
                  is_external: false,
                  is_unresolved: false,
                  in_degree: 3,
                  out_degree: 0,
                  in_cycle: true,
                  depth: 0,
                  github_url: "https://github.com/o/r/blob/abc/app/core.py#L1-L20",
                  metadata_json: {},
                },
                {
                  id: nodeSvc,
                  node_key: "file:app/service.py",
                  node_type: "file",
                  label: "app/service.py",
                  qualified_name: "app/service.py",
                  language: "python",
                  file_id: "f2",
                  symbol_id: null,
                  file_path: "app/service.py",
                  start_line: 1,
                  end_line: 30,
                  is_external: false,
                  is_unresolved: false,
                  in_degree: 0,
                  out_degree: 1,
                  in_cycle: false,
                  depth: 1,
                  github_url: "https://github.com/o/r/blob/abc/app/service.py#L1-L30",
                  metadata_json: {},
                },
              ],
              edges: [
                {
                  id: "e1",
                  edge_uid: "uid-1",
                  source_node_id: nodeSvc,
                  target_node_id: nodeCore,
                  source_label: "app/service.py",
                  target_label: "app/core.py",
                  source_file_path: "app/service.py",
                  target_file_path: "app/core.py",
                  source_symbol_id: null,
                  target_symbol_id: null,
                  edge_type: "imports",
                  target_kind: "internal",
                  resolution_status: "resolved_internal",
                  confidence: 1.0,
                  target_identifier: ".core",
                  source_start_line: 1,
                  source_end_line: 1,
                  evidence_excerpt: "from .core import hash_value",
                  in_cycle: false,
                  source_github_url: "https://github.com/o/r/blob/abc/app/service.py#L1-L1",
                  metadata_json: {},
                },
              ],
              depth: 2,
              direction: "both",
              truncated: true,
              truncation_reason: "Node limit reached.",
            }),
            { status: 200 },
          );
        }
        if (url.includes("/graph/impact")) {
          return new Response(
            JSON.stringify({
              repository_id: repoId,
              snapshot_id: snapId,
              commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
              target_node: {
                id: nodeCore,
                node_key: "file:app/core.py",
                node_type: "file",
                label: "app/core.py",
                qualified_name: "app/core.py",
                language: "python",
                file_id: "f1",
                symbol_id: null,
                file_path: "app/core.py",
                start_line: 1,
                end_line: 20,
                is_external: false,
                is_unresolved: false,
                in_degree: 3,
                out_degree: 0,
                in_cycle: true,
                depth: 0,
                github_url: null,
                metadata_json: {},
              },
              max_depth: 3,
              direct_dependents_count: 1,
              transitive_dependents_count: 0,
              affected_file_count: 1,
              total_internal_files: 2,
              blast_radius_ratio: 1.0,
              truncated: false,
              direct_dependents: [
                {
                  id: nodeSvc,
                  node_key: "file:app/service.py",
                  node_type: "file",
                  label: "app/service.py",
                  qualified_name: "app/service.py",
                  language: "python",
                  file_id: "f2",
                  symbol_id: null,
                  file_path: "app/service.py",
                  start_line: 1,
                  end_line: 30,
                  is_external: false,
                  is_unresolved: false,
                  in_degree: 0,
                  out_degree: 1,
                  in_cycle: false,
                  depth: 1,
                  github_url: null,
                  metadata_json: {},
                },
              ],
              transitive_dependents: [],
              edges: [],
              disclaimer: "Potential impact inferred from static AST dependencies.",
            }),
            { status: 200 },
          );
        }
        return new Response("{}", { status: 404 });
      }),
    );

    render(
      <DependencyGraphPanel
        repoId={repoId}
        snapshotId={snapId}
        languages={[{ language: "python", file_count: 2, line_count: 50, total_bytes: 500 }]}
        refreshToken={0}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText(/Focus: app\/core\.py/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/Bounded View:/i)).toBeInTheDocument();
    expect(screen.getByRole("img", { name: /Interactive dependency graph/i })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Impact Mode" }));
    await waitFor(() => {
      expect(screen.getByText(/Static Blast Radius for/i)).toBeInTheDocument();
    });
    expect(
      screen.getByText(/Potential impact inferred from static AST dependencies/i),
    ).toBeInTheDocument();
  });

  it("renders Unknown when legacy cycle summary scan is truncated", async () => {
    const repoId = "44444444-4444-4444-4444-444444444444";
    const snapId = "55555555-5555-5555-5555-555555555555";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.includes("/graph/summary")) {
          return new Response(
            JSON.stringify({
              repository_id: repoId,
              snapshot_id: snapId,
              commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
              total_nodes: 100,
              total_edges: 200,
              node_counts_by_type: { file: 100 },
              edge_counts_by_type: { imports: 200 },
              edge_counts_by_target_kind: { internal: 200 },
              resolution_counts: { resolved_internal: 200 },
              cycle_count: null,
              cyclic_node_count: null,
              file_cycle_count: null,
              symbol_cycle_count: 0,
              cycle_summary_precomputed: false,
              cycle_summary_truncated: true,
              cycle_summary_truncation_reason: "Cycle scan reached internal edge limit.",
              top_depended_files: [],
              top_depended_symbols: [],
              languages: { python: 100 },
            }),
            { status: 200 },
          );
        }
        return new Response(
          JSON.stringify({
            repository_id: repoId,
            snapshot_id: snapId,
            commit_sha: "abcdef1234567890abcdef1234567890abcdef12",
            root_node: null,
            nodes: [],
            edges: [],
            depth: 2,
            direction: "both",
            truncated: false,
            truncation_reason: null,
          }),
          { status: 200 },
        );
      }),
    );

    render(
      <DependencyGraphPanel
        repoId={repoId}
        snapshotId={snapId}
        languages={[{ language: "python", file_count: 100, line_count: 500, total_bytes: 5000 }]}
        refreshToken={0}
      />,
    );

    await waitFor(() => {
      expect(screen.getByText("Unknown")).toBeInTheDocument();
    });
    expect(screen.getByText(/Legacy scan truncated/i)).toBeInTheDocument();
  });

  it("renders Phase 5 incremental diff summary, snapshot history, and webhook deliveries", async () => {
    const repoId = "77777777-7777-7777-7777-777777777777";
    const snap1Id = "88888888-8888-8888-8888-888888888881";
    const snap2Id = "88888888-8888-8888-8888-888888888882";

    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/health")) {
          return new Response(
            JSON.stringify({
              status: "ok",
              service: "RepoLens",
              version: "1.0.0",
              phase: "phase-5-incremental-indexing",
              timestamp: new Date().toISOString(),
            }),
            { status: 200 },
          );
        }
        if (url.endsWith("/ready")) {
          return new Response(
            JSON.stringify({
              status: "ready",
              service: "RepoLens",
              version: "1.0.0",
              timestamp: new Date().toISOString(),
              checks: {},
            }),
            { status: 200 },
          );
        }
        if (url.endsWith("/api/v1/system/info")) {
          return new Response(
            JSON.stringify({
              service: "RepoLens",
              version: "1.0.0",
              phase: "phase-5-incremental-indexing",
              environment: "test",
              targets: { postgres: "localhost:5432/repolens", redis: "localhost:6379/0" },
              integrations: {
                gemini_api_key_configured: false,
                github_token_configured: false,
                github_webhook_secret_configured: true,
              },
              capabilities: [],
            }),
            { status: 200 },
          );
        }
        if (url.includes("/api/v1/repositories?")) {
          return new Response(
            JSON.stringify({
              items: [
                {
                  id: repoId,
                  canonical_url: "https://github.com/octo/inc-demo",
                  owner: "octo",
                  name: "inc-demo",
                  default_branch: "main",
                  latest_snapshot_id: snap2Id,
                  latest_snapshot: {
                    id: snap2Id,
                    repository_id: repoId,
                    parent_snapshot_id: snap1Id,
                    commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    branch_or_ref: "main",
                    status: "completed",
                    indexing_mode: "incremental",
                    diff_summary_json: {
                      added_files: 1,
                      modified_files: 1,
                      deleted_files: 0,
                      renamed_files: 0,
                      unchanged_files: 4,
                      reused_files: 4,
                      reparsed_files: 2,
                      reused_chunks: 10,
                      recomputed_chunks: 3,
                      added_paths: ["src/new_mod.py"],
                      modified_paths: ["src/app.py"],
                    },
                    parser_config_version: "ts-0.24-v1",
                    chunk_config: {},
                    file_count: 6,
                    skipped_file_count: 0,
                    failed_file_count: 0,
                    chunk_count: 13,
                    symbol_count: 9,
                    graph_node_count: 12,
                    graph_edge_count: 15,
                    total_source_bytes: 2048,
                    clone_duration_ms: 120,
                    parse_duration_ms: 45,
                    graph_recompute_duration_ms: 12.5,
                    persist_duration_ms: 30,
                    retention_protected: false,
                    started_at: new Date().toISOString(),
                    completed_at: new Date().toISOString(),
                    created_at: new Date().toISOString(),
                  },
                  latest_job: {
                    id: "99999999-9999-9999-9999-999999999999",
                    repository_id: repoId,
                    snapshot_id: snap2Id,
                    requested_ref: "main",
                    resolved_commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                    indexing_mode: "incremental",
                    trigger_source: "webhook",
                    coalesced_count: 1,
                    status: "completed",
                    current_stage: "completed",
                    attempt_count: 1,
                    max_attempts: 3,
                    cancel_requested: false,
                    discovered_files: 6,
                    processed_files: 6,
                    produced_chunks: 13,
                    extracted_symbols: 9,
                    reused_files: 4,
                    reparsed_files: 2,
                    reused_chunks: 10,
                    recomputed_chunks: 3,
                    reused_embeddings: 10,
                    elapsed_seconds: 0.4,
                    error_code: null,
                    error_message: null,
                    retryable: false,
                    worker_id: null,
                    heartbeat_at: null,
                    next_retry_at: null,
                    started_at: new Date().toISOString(),
                    completed_at: new Date().toISOString(),
                    created_at: new Date().toISOString(),
                    updated_at: new Date().toISOString(),
                  },
                  created_at: new Date().toISOString(),
                  updated_at: new Date().toISOString(),
                },
              ],
              total: 1,
              limit: 50,
              offset: 0,
            }),
            { status: 200 },
          );
        }
        if (url.endsWith(`/api/v1/repositories/${repoId}`)) {
          return new Response(
            JSON.stringify({
              repository: {
                id: repoId,
                canonical_url: "https://github.com/octo/inc-demo",
                owner: "octo",
                name: "inc-demo",
                default_branch: "main",
                latest_snapshot_id: snap2Id,
                latest_snapshot: {
                  id: snap2Id,
                  repository_id: repoId,
                  parent_snapshot_id: snap1Id,
                  commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                  branch_or_ref: "main",
                  status: "completed",
                  indexing_mode: "incremental",
                  diff_summary_json: {
                    added_files: 1,
                    modified_files: 1,
                    deleted_files: 0,
                    renamed_files: 0,
                    unchanged_files: 4,
                    reused_files: 4,
                    reparsed_files: 2,
                    reused_chunks: 10,
                    recomputed_chunks: 3,
                    added_paths: ["src/new_mod.py"],
                    modified_paths: ["src/app.py"],
                  },
                  parser_config_version: "ts-0.24-v1",
                  chunk_config: {},
                  file_count: 6,
                  skipped_file_count: 0,
                  failed_file_count: 0,
                  chunk_count: 13,
                  symbol_count: 9,
                  graph_node_count: 12,
                  graph_edge_count: 15,
                  total_source_bytes: 2048,
                  clone_duration_ms: 120,
                  parse_duration_ms: 45,
                  graph_recompute_duration_ms: 12.5,
                  persist_duration_ms: 30,
                  retention_protected: false,
                  started_at: new Date().toISOString(),
                  completed_at: new Date().toISOString(),
                  created_at: new Date().toISOString(),
                },
                latest_job: {
                  id: "99999999-9999-9999-9999-999999999999",
                  repository_id: repoId,
                  snapshot_id: snap2Id,
                  requested_ref: "main",
                  resolved_commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                  indexing_mode: "incremental",
                  trigger_source: "webhook",
                  coalesced_count: 1,
                  status: "completed",
                  current_stage: "completed",
                  attempt_count: 1,
                  max_attempts: 3,
                  cancel_requested: false,
                  discovered_files: 6,
                  processed_files: 6,
                  produced_chunks: 13,
                  extracted_symbols: 9,
                  reused_files: 4,
                  reparsed_files: 2,
                  reused_chunks: 10,
                  recomputed_chunks: 3,
                  reused_embeddings: 10,
                  elapsed_seconds: 0.4,
                  error_code: null,
                  error_message: null,
                  retryable: false,
                  worker_id: null,
                  heartbeat_at: null,
                  next_retry_at: null,
                  started_at: new Date().toISOString(),
                  completed_at: new Date().toISOString(),
                  created_at: new Date().toISOString(),
                  updated_at: new Date().toISOString(),
                },
                created_at: new Date().toISOString(),
                updated_at: new Date().toISOString(),
              },
              language_distribution: [
                { language: "python", file_count: 6, line_count: 100, total_bytes: 2048 },
              ],
            }),
            { status: 200 },
          );
        }
        if (url.includes(`/api/v1/repositories/${repoId}/snapshots`)) {
          const page = {
              repository_id: repoId,
              latest_snapshot_id: snap2Id,
              items: [
                {
                  id: snap2Id,
                  repository_id: repoId,
                  commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                  branch_or_ref: "main",
                  status: "completed",
                  indexing_mode: "incremental",
                  diff_summary_json: {},
                  parser_config_version: "ts-0.24-v1",
                  chunk_config: {},
                  file_count: 6,
                  skipped_file_count: 0,
                  failed_file_count: 0,
                  chunk_count: 13,
                  symbol_count: 9,
                  graph_node_count: 12,
                  graph_edge_count: 15,
                  total_source_bytes: 2048,
                  clone_duration_ms: 120,
                  parse_duration_ms: 45,
                  persist_duration_ms: 30,
                  retention_protected: false,
                  started_at: new Date().toISOString(),
                  completed_at: new Date().toISOString(),
                  created_at: new Date().toISOString(),
                },
                {
                  id: snap1Id,
                  repository_id: repoId,
                  commit_sha: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                  branch_or_ref: "main",
                  status: "completed",
                  indexing_mode: "full",
                  diff_summary_json: {},
                  parser_config_version: "ts-0.24-v1",
                  chunk_config: {},
                  file_count: 5,
                  skipped_file_count: 0,
                  failed_file_count: 0,
                  chunk_count: 10,
                  symbol_count: 7,
                  graph_node_count: 10,
                  graph_edge_count: 11,
                  total_source_bytes: 1600,
                  clone_duration_ms: 200,
                  parse_duration_ms: 90,
                  persist_duration_ms: 40,
                  retention_protected: true,
                  started_at: new Date().toISOString(),
                  completed_at: new Date().toISOString(),
                  created_at: new Date().toISOString(),
                },
              ],
              total: 26,
              limit: 25,
              offset: url.includes("offset=25") ? 25 : 0,
          };
          const [latest, older] = page.items;
          page.items = page.offset === 25 ? [older] : [latest, ...Array.from({ length: 24 }, (_, i) => ({ ...older, id: `fixture-${i}`, commit_sha: `${i}`.padStart(40, "0") }))];
          return jsonResponse(page);
        }
        if (url.includes(`/api/v1/repositories/${repoId}/webhooks`)) {
          const page = {
              repository_id: repoId,
              items: [
                {
                  id: "w1",
                  delivery_id: "deliv-12345678",
                  event_type: "push",
                  repository_id: repoId,
                  repository_full_name: "octo/inc-demo",
                  branch_ref: "main",
                  before_sha: "a".repeat(40),
                  after_sha: "b".repeat(40),
                  commit_timestamp: null,
                  signature_verified: true,
                  status: "coalesced",
                  status_reason: "coalesced_into_queued_job",
                  indexing_job_id: "99999999-9999-9999-9999-999999999999",
                  payload_json: {},
                  received_at: new Date().toISOString(),
                  processed_at: new Date().toISOString(),
                },
              ],
              total: 26,
              limit: 25,
              offset: url.includes("offset=25") ? 25 : 0,
          };
          const first = page.items[0];
          page.items = page.offset === 25 ? [{ ...first, id: "w26", delivery_id: "older-delivery" }] : [first, ...Array.from({ length: 24 }, (_, i) => ({ ...first, id: `webhook-${i}`, delivery_id: `delivery-${i}` }))];
          return jsonResponse(page);
        }
        if (url.includes("/embedding-status")) {
          return new Response(
            JSON.stringify({
              repository_id: repoId,
              indexing_ready: true,
              latest_snapshot_id: snap2Id,
              snapshot_id: snap2Id,
              commit_sha: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
              embedding_ready: true,
              embedding_status: "ready",
              provider_name: "deterministic_test",
              model_name: "gemini-embedding-001",
              dimensions: 1536,
              config_version: "emb-v1",
              total_chunks: 13,
              embedded_chunks: 13,
            }),
            { status: 200 },
          );
        }
        if (url.includes("/files")) {
          return new Response(
            JSON.stringify({ snapshot_id: snap2Id, items: [], total: 0, limit: 25, offset: 0 }),
            { status: 200 },
          );
        }
        if (url.includes("/symbols")) {
          return new Response(
            JSON.stringify({ snapshot_id: snap2Id, items: [], total: 0, limit: 25, offset: 0 }),
            { status: 200 },
          );
        }
        return new Response("{}", { status: 404 });
      }),
    );

    render(<App />);
    await waitFor(() => {
      expect(screen.getByText(/Incremental Diff & Reuse Summary/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/Files reused: 4/i)).toBeInTheDocument();
    expect(screen.getByText(/Embeddings cached: 10/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /History & Webhooks \(26\)/i }));
    await waitFor(() => {
      expect(screen.getByText(/deliv-12345678/i)).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: /Run Retention Cleanup/i })).toBeInTheDocument();
    const snapshotPager = within(screen.getByRole("navigation", { name: "Snapshot history pagination" }));
    const webhookPager = within(screen.getByRole("navigation", { name: "Webhook deliveries pagination" }));
    fireEvent.click(snapshotPager.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "aaaaaaa" })).toBeInTheDocument());
    expect(snapshotPager.getByRole("button", { name: "Next" })).toBeDisabled();
    fireEvent.click(webhookPager.getByRole("button", { name: "Next" }));
    await waitFor(() => expect(screen.getByText("older-delivery")).toBeInTheDocument());
    fireEvent.click(snapshotPager.getByRole("button", { name: "Previous" }));
    await waitFor(() => expect(screen.getByRole("button", { name: "bbbbbbb" })).toBeInTheDocument());
    expect(screen.getByText("older-delivery")).toBeInTheDocument();
  });
});
