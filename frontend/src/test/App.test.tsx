import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";

describe("RepoLens App", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("renders live liveness and dependency readiness statuses from the API", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return new Response(
          JSON.stringify({
            status: "ok",
            service: "RepoLens",
            version: "0.1.0",
            phase: "phase-1-foundation",
            timestamp: "2026-12-27T00:00:00Z",
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.endsWith("/ready")) {
        return new Response(
          JSON.stringify({
            status: "ready",
            service: "RepoLens",
            version: "0.1.0",
            timestamp: "2026-12-27T00:00:00Z",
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
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(
        JSON.stringify({
          service: "RepoLens",
          version: "0.1.0",
          phase: "phase-1-foundation",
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
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    });

    vi.stubGlobal("fetch", fetchMock);

    render(<App />);

    expect(screen.getByRole("heading", { level: 1, name: /RepoLens Control Plane/i })).toBeInTheDocument();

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
      expect(screen.getByRole("alert")).toHaveTextContent(/Backend Connection Failed/i);
    });
  });
});
