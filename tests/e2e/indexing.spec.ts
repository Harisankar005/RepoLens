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
  });
});
