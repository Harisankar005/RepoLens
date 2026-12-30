import { expect, test } from "@playwright/test";

test.describe("Phase 2 Repository Ingestion & AST Indexing", () => {
  test("rejects unsafe repository URLs with accessible validation alert", async ({ page }) => {
    await page.goto("/");

    const urlInput = page.getByLabel(/GitHub Repository URL/i);
    await urlInput.fill("file:///etc/passwd");
    await page.getByRole("button", { name: /Index Repository/i }).click();

    const alert = page.getByRole("alert").filter({ hasText: /https:\/\/github\.com/i });
    await expect(alert).toBeVisible();
  });

  test("submits a repository, progresses through async indexing, and explores files and symbols", async ({
    page,
  }) => {
    await page.goto("/");

    const urlInput = page.getByLabel(/GitHub Repository URL/i);
    await urlInput.fill("https://github.com/repolens-e2e/sample-polyglot");
    const refInput = page.getByLabel(/Branch or Tag/i);
    await refInput.fill("main");

    const submitPromise = page.waitForResponse(
      (res) => res.url().endsWith("/api/v1/repositories") && res.request().method() === "POST",
    );
    await page.getByRole("button", { name: /Index Repository/i }).click();
    const submitRes = await submitPromise;
    expect(submitRes.status()).toBe(202);
    const submitBody = (await submitRes.json()) as {
      repository: { id: string };
      job: { id: string };
    };

    // Wait until the React UI receives the repository detail for this exact completed indexing job.
    await page.waitForResponse(
      async (res) => {
        if (
          !res.url().endsWith(`/api/v1/repositories/${submitBody.repository.id}`) ||
          res.request().method() !== "GET" ||
          res.status() !== 200
        ) {
          return false;
        }
        try {
          const data = (await res.json()) as {
            repository?: { latest_job?: { id?: string; status?: string } };
          };
          return (
            data.repository?.latest_job?.id === submitBody.job.id &&
            data.repository?.latest_job?.status === "completed"
          );
        } catch {
          return false;
        }
      },
      { timeout: 25_000 },
    );

    // Wait for the selected repository detail panel to finish indexing and show Completed.
    const detailSection = page.locator("#repository-detail");
    await expect(detailSection).toBeVisible({ timeout: 15_000 });
    await expect(detailSection.getByRole("heading", { name: "repolens-e2e/sample-polyglot" })).toBeVisible({
      timeout: 15_000,
    });
    await expect(detailSection.getByText("Completed", { exact: true }).first()).toBeVisible({
      timeout: 25_000,
    });

    // Verify detail panel shows real indexed files, symbols, and language distribution.
    const filesPanel = detailSection.getByRole("tabpanel", { name: /Files/i });
    await expect(filesPanel.getByText("src/engine.py")).toBeVisible();
    await expect(filesPanel.getByText("src/client.ts")).toBeVisible();
    await expect(detailSection.getByText("Language Distribution")).toBeVisible();

    // Switch to Symbols explorer and verify AST-extracted symbols.
    await detailSection.getByRole("tab", { name: /Symbols/i }).click();
    const symbolsPanel = detailSection.getByRole("tabpanel", { name: /Symbols/i });
    await expect(symbolsPanel.getByRole("cell", { name: "IndexEngine.run", exact: true })).toBeVisible();
    await expect(symbolsPanel.getByRole("cell", { name: "checkStatus", exact: true })).toBeVisible();

    // Wait for Embedding Readiness panel to load, then trigger embeddings if not already ready.
    await expect(detailSection.getByRole("heading", { name: "Embedding Readiness" })).toBeVisible({
      timeout: 15_000,
    });
    const embedBtn = detailSection.getByRole("button", {
      name: /Generate Embeddings|Resume Embeddings|Embeddings Up to Date/i,
    });
    await expect(embedBtn).toBeVisible({ timeout: 10_000 });
    if (await embedBtn.isEnabled()) {
      const embedPromise = page.waitForResponse(
        (res) => res.url().includes("/embed") && res.request().method() === "POST",
      );
      await embedBtn.click();
      const embedRes = await embedPromise;
      expect([202, 409]).toContain(embedRes.status());
    }
    await expect(detailSection.getByText("Embeddings Ready")).toBeVisible({ timeout: 25_000 });

    // Search source code via Hybrid Retrieval.
    await detailSection.getByRole("tab", { name: /Code Search/i }).click();
    const searchPanel = detailSection.getByRole("tabpanel", { name: /Code Search/i });
    await searchPanel.getByLabel(/Search Query/i).fill("IndexEngine.run");
    await searchPanel.getByRole("button", { name: /Search Code/i }).click();
    await expect(searchPanel.getByText(/src\/engine\.py/i).first()).toBeVisible({ timeout: 15_000 });

    // Ask a question via Streaming Q&A and inspect clicked inline citation.
    await detailSection.getByRole("tab", { name: /Ask Codebase/i }).click();
    const askPanel = detailSection.getByRole("tabpanel", { name: /Ask Codebase/i });
    await askPanel.getByLabel(/Ask a Question About/i).fill("How does IndexEngine.run work?");
    await askPanel.getByRole("button", { name: /Ask Codebase/i }).click();

    await expect(askPanel.getByText("Verified Citations")).toBeVisible({ timeout: 15_000 });
    await askPanel.getByRole("button", { name: "[E1]" }).click();
    const viewer = askPanel.getByLabel("Cited source code viewer");
    await expect(viewer).toBeVisible({ timeout: 10_000 });
    await expect(viewer.getByText("src/engine.py")).toBeVisible();

    // Ask an out-of-scope question and verify insufficient-evidence handling.
    await askPanel
      .getByLabel(/Ask a Question About/i)
      .fill("How does Kubernetes ingress TLS termination work?");
    await askPanel.getByRole("button", { name: /Ask Codebase/i }).click();
    await expect(askPanel.getByText(/Insufficient Evidence/i).first()).toBeVisible({
      timeout: 15_000,
    });

    // Explore Phase 4 Dependency Graph tab, switch to Impact Mode, and search nodes.
    await detailSection.getByRole("tab", { name: /Dependency Graph/i }).click();
    const graphPanel = detailSection.getByRole("tabpanel", { name: /Dependency Graph/i });
    await expect(graphPanel.getByText("Graph Nodes")).toBeVisible({ timeout: 15_000 });
    await expect(graphPanel.getByRole("img", { name: /Interactive dependency graph/i })).toBeVisible({
      timeout: 15_000,
    });

    await graphPanel.getByLabel(/Search File or Symbol Node/i).fill("helper.py");
    await graphPanel.getByRole("button", { name: /Find Node/i }).click();
    await expect(graphPanel.getByText(/Matching Nodes/i)).toBeVisible({ timeout: 10_000 });
    await graphPanel.getByRole("button", { name: /src\/helper\.py/i }).first().click();

    await graphPanel.getByRole("button", { name: "Impact Mode" }).click();
    await expect(graphPanel.getByText(/Static Blast Radius for/i)).toBeVisible({ timeout: 15_000 });
    await expect(graphPanel.getByText(/Potential impact inferred from static AST/i)).toBeVisible();

    // Explore Phase 5 History & Webhooks tab: inspect snapshots, toggle retention pin, and trigger retention cleanup.
    await detailSection.getByRole("tab", { name: /History & Webhooks/i }).click();
    const historyPanel = detailSection.getByRole("tabpanel", { name: /History & Webhooks/i });
    await expect(historyPanel.getByText(/Snapshot History & Retention/i)).toBeVisible({
      timeout: 15_000,
    });
    await expect(historyPanel.getByText(/GitHub Webhook Deliveries/i).first()).toBeVisible({
      timeout: 15_000,
    });

    const pinButton = historyPanel.getByRole("button", { name: /^(Pin|Pinned)$/i }).first();
    await expect(pinButton).toBeVisible({ timeout: 10_000 });
    const initialPinLabel = (await pinButton.textContent())?.trim();
    await pinButton.click();
    await expect(
      historyPanel
        .getByRole("button", { name: initialPinLabel === "Pin" ? /^Pinned$/i : /^Pin$/i })
        .first(),
    ).toBeVisible({ timeout: 10_000 });

    await historyPanel.getByRole("button", { name: /Run Retention Cleanup/i }).click();
    await expect(historyPanel.getByText(/Retention cleanup completed:/i)).toBeVisible({
      timeout: 10_000,
    });
  });
});
