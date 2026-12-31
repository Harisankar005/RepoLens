import { afterEach, describe, expect, it, vi } from "vitest";
import { streamAskRepository } from "../api/retrieval";

afterEach(() => vi.unstubAllGlobals());

describe("answer stream terminal events", () => {
  function mockStream(body: string) {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(body)));
  }

  it("rejects EOF after a partial answer", async () => {
    mockStream('event: delta\ndata: {"text":"partial"}\n\n');
    const onDelta = vi.fn();
    await expect(streamAskRepository("repo", { question: "why", mode: "lexical" }, { onDelta }))
      .rejects.toThrow("before completion");
    expect(onDelta).toHaveBeenCalledWith("partial");
  });

  it("accepts CRLF frames and ignores data after completion", async () => {
    mockStream('event: done\r\ndata: {"answer":"complete"}\r\n\r\nevent: delta\r\ndata: {"text":"late"}\r\n\r\n');
    const onDone = vi.fn();
    const onDelta = vi.fn();
    await streamAskRepository("repo", { question: "why", mode: "lexical" }, { onDone, onDelta });
    expect(onDone).toHaveBeenCalledOnce();
    expect(onDelta).not.toHaveBeenCalled();
  });

  it("handles an explicit error event", async () => {
    mockStream('event: error\ndata: {"code":"failed","message":"failed"}\n\n');
    const onError = vi.fn();
    await streamAskRepository("repo", { question: "why", mode: "lexical" }, { onError });
    expect(onError).toHaveBeenCalledWith({ code: "failed", message: "failed" });
  });
});
