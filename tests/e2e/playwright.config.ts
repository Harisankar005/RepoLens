import fs from "node:fs";
import path from "node:path";
import { defineConfig, devices } from "@playwright/test";

function resolveBackendPython(): string {
  if (process.env.REPOLENS_PYTHON) {
    return process.env.REPOLENS_PYTHON;
  }
  const winVenv = path.resolve(import.meta.dirname, "../../backend/.venv/Scripts/python.exe");
  if (fs.existsSync(winVenv)) {
    return winVenv;
  }
  const posixVenv = path.resolve(import.meta.dirname, "../../backend/.venv/bin/python");
  if (fs.existsSync(posixVenv)) {
    return posixVenv;
  }
  return "python";
}

const backendPython = resolveBackendPython();

export default defineConfig({
  testDir: "./",
  testMatch: "**/*.spec.ts",
  fullyParallel: false,
  forbidOnly: Boolean(process.env.CI),
  retries: process.env.CI ? 1 : 0,
  workers: 1,
  reporter: "list",
  use: {
    baseURL: "http://127.0.0.1:5173",
    trace: "on-first-retry",
  },
  projects: [
    {
      name: "chromium",
      use: { ...devices["Desktop Chrome"] },
    },
  ],
  webServer: [
    {
      command: `"${backendPython}" -m uvicorn repolens_api.main:app --host 127.0.0.1 --port 8000`,
      cwd: path.resolve(import.meta.dirname, "../../backend"),
      url: "http://127.0.0.1:8000/health",
      env: {
        ...process.env,
        REPOLENS_EMBEDDING_PROVIDER: process.env.REPOLENS_EMBEDDING_PROVIDER ?? "deterministic_test",
      },
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
    {
      command: `"${backendPython}" "${path.resolve(import.meta.dirname, "./e2e_worker.py")}"`,
      cwd: path.resolve(import.meta.dirname, "../../backend"),
      url: "http://127.0.0.1:8099/health",
      env: {
        ...process.env,
        REPOLENS_EMBEDDING_PROVIDER: process.env.REPOLENS_EMBEDDING_PROVIDER ?? "deterministic_test",
      },
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
    {
      command: "npm run dev -- --host 127.0.0.1 --port 5173",
      cwd: path.resolve(import.meta.dirname, "../../frontend"),
      url: "http://127.0.0.1:5173",
      env: {
        VITE_API_BASE_URL: "http://127.0.0.1:8000",
      },
      reuseExistingServer: !process.env.CI,
      timeout: 30_000,
    },
  ],
});
