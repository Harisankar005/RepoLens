import { Activity } from "lucide-react";

export function Header() {
  return (
    <header className="surface-card border-x-0 border-t-0">
      <a href="#main-content" className="skip-link visually-hidden">
        Skip to main content
      </a>
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-4 px-6 py-4">
        <div className="flex items-center gap-3">
          <span
            className="inline-flex h-9 w-9 items-center justify-center rounded-lg bg-sky-600 text-white"
            aria-hidden="true"
          >
            <Activity className="h-5 w-5" />
          </span>
          <div>
            <span className="text-lg font-semibold tracking-tight">RepoLens</span>
            <p className="text-secondary text-xs">
              AI Codebase Intelligence Engine · Incremental Sync, Graph &amp; Citation-Backed RAG
            </p>
          </div>
        </div>
        <nav aria-label="Primary">
          <ul className="flex items-center gap-5 text-sm font-medium">
            <li>
              <a href="#repositories" className="hover:underline">
                Repositories
              </a>
            </li>
            <li>
              <a href="#diagnostics" className="hover:underline">
                System Diagnostics
              </a>
            </li>
            <li>
              <a href="#roadmap" className="hover:underline">
                Phase Roadmap
              </a>
            </li>
          </ul>
        </nav>
      </div>
    </header>
  );
}
