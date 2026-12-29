import { expect, test } from "@playwright/test";

test.describe("Phase 1 Foundation Control Plane", () => {
  test("loads UI and verifies live backend liveness and readiness probes", async ({ page }) => {
    await page.goto("/");

    await expect(page).toHaveTitle(/RepoLens/i);
    await expect(
      page.getByRole("heading", { level: 1, name: "RepoLens Control Plane" }),
    ).toBeVisible();

    await expect(page.getByText("Online")).toBeVisible();

    // /ready returns either Ready (HTTP 200) when Postgres/Redis are running
    // or Not Ready (HTTP 503) when backing services are stopped.
    await expect(page.getByText(/^(Ready \(HTTP 200\)|Not Ready \(HTTP 503\))$/)).toBeVisible();
    await expect(page.getByText("postgres", { exact: true })).toBeVisible();
    await expect(page.getByText("redis", { exact: true })).toBeVisible();

    if (process.env.EXPECT_SERVICES_READY === "1") {
      await expect(page.getByText("Ready (HTTP 200)")).toBeVisible();
    }

    const readyResponsePromise = page.waitForResponse((res) => res.url().endsWith("/ready"));
    await page.getByRole("button", { name: /Refresh Probes/i }).click();
    const readyResponse = await readyResponsePromise;
    expect([200, 503]).toContain(readyResponse.status());
  });
});
