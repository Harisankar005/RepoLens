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

    await page.getByRole("button", { name: /Index Repository/i }).click();

    // Wait for the repository to appear and reach Completed state via live worker polling.
    await expect(page.getByText("repolens-e2e/sample-polyglot").first()).toBeVisible({
      timeout: 15_000,
    });
    await expect(
      page.locator("#repositories").getByText("Completed", { exact: true }).first(),
    ).toBeVisible({ timeout: 25_000 });

    // Verify detail panel shows real indexed files, symbols, and language distribution.
    const detailSection = page.locator("#repository-detail");
    await expect(detailSection).toBeVisible();
    const filesPanel = detailSection.getByRole("tabpanel", { name: /Files/i });
    await expect(filesPanel.getByText("src/engine.py")).toBeVisible();
    await expect(filesPanel.getByText("src/client.ts")).toBeVisible();
    await expect(detailSection.getByText("Language Distribution")).toBeVisible();

    // Switch to Symbols explorer and verify AST-extracted symbols.
    await detailSection.getByRole("tab", { name: /Symbols/i }).click();
    const symbolsPanel = detailSection.getByRole("tabpanel", { name: /Symbols/i });
    await expect(symbolsPanel.getByRole("cell", { name: "IndexEngine.run", exact: true })).toBeVisible();
    await expect(symbolsPanel.getByRole("cell", { name: "checkStatus", exact: true })).toBeVisible();

    // Generate embeddings for the indexed repository using deterministic CI provider.
    const embedBtn = detailSection.getByRole("button", { name: /Generate Embeddings|Resume Embeddings/i });
    if (await embedBtn.isVisible() && await embedBtn.isEnabled()) {
      await embedBtn.click();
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
  });
});
