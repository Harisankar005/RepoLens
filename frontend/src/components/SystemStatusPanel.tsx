import { AlertTriangle, CheckCircle2, RefreshCw, XCircle } from "lucide-react";

import type { DependencyCheckResult, SystemSnapshot } from "../api/system";

interface SystemStatusPanelProps {
  snapshot: SystemSnapshot | null;
  loading: boolean;
  onRefresh: () => void;
}

function DependencyRow({ check }: { check: DependencyCheckResult }) {
  const isOk = check.status === "ok";
  return (
    <div className="surface-muted flex flex-col gap-1 rounded-lg p-4 sm:flex-row sm:items-center sm:justify-between">
      <div className="flex items-start gap-3">
        {isOk ? (
          <CheckCircle2 className="mt-0.5 h-5 w-5 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
        ) : (
          <XCircle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600 dark:text-rose-400" aria-hidden="true" />
        )}
        <div>
          <p className="font-mono text-sm font-semibold">{check.name}</p>
          <p className="text-secondary text-xs">{check.detail ?? "No diagnostic detail"}</p>
        </div>
      </div>
      <div className="flex items-center gap-3 text-xs font-medium">
        <span className="rounded-md px-2 py-1 ring-1 ring-current/25">
          {isOk ? "Healthy" : "Unavailable"}
        </span>
        <span className="text-secondary font-mono">{check.latency_ms.toFixed(2)} ms</span>
      </div>
    </div>
  );
}

export function SystemStatusPanel({ snapshot, loading, onRefresh }: SystemStatusPanelProps) {
  const livenessOk = snapshot?.liveness?.status === "ok";
  const readinessOk = snapshot?.readiness?.status === "ready";

  return (
    <section id="diagnostics" aria-labelledby="diagnostics-heading" className="surface-card rounded-xl p-6">
      <div className="flex flex-wrap items-center justify-between gap-4 border-b border-current/10 pb-4">
        <div>
          <h2 id="diagnostics-heading" className="text-lg font-semibold">
            Live Control-Plane Diagnostics
          </h2>
          <p className="text-secondary text-sm">
            Direct responses from <code className="font-mono">/health</code>,{" "}
            <code className="font-mono">/ready</code>, and{" "}
            <code className="font-mono">/api/v1/system/info</code>
            {snapshot ? ` (${snapshot.apiBaseUrl})` : ""}.
          </p>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          disabled={loading}
          className="inline-flex min-h-10 items-center gap-2 rounded-lg bg-sky-700 px-4 py-2 text-sm font-medium text-white hover:bg-sky-800 disabled:opacity-60"
        >
          <RefreshCw className={`h-4 w-4 ${loading ? "animate-spin" : ""}`} aria-hidden="true" />
          <span>{loading ? "Checking…" : "Refresh Probes"}</span>
        </button>
      </div>

      {snapshot?.error && (
        <div
          role="alert"
          className="mt-4 flex items-start gap-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-4 text-sm"
        >
          <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-rose-600 dark:text-rose-400" aria-hidden="true" />
          <div>
            <p className="font-semibold">Backend Connection Failed</p>
            <p className="text-secondary mt-0.5">{snapshot.error}</p>
          </div>
        </div>
      )}

      <div className="mt-5 grid gap-4 sm:grid-cols-2">
        <div className="surface-muted rounded-lg p-4">
          <div className="flex items-center justify-between">
            <span className="text-secondary text-xs font-medium uppercase tracking-wider">
              API Liveness (/health)
            </span>
            {livenessOk ? (
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-700 dark:text-emerald-400">
                <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                Online
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-rose-700 dark:text-rose-400">
                <XCircle className="h-4 w-4" aria-hidden="true" />
                Offline
              </span>
            )}
          </div>
          <p className="mt-2 font-mono text-sm">
            {snapshot?.liveness
              ? `${snapshot.liveness.service} v${snapshot.liveness.version} (${snapshot.liveness.phase})`
              : "Waiting for API response"}
          </p>
        </div>

        <div className="surface-muted rounded-lg p-4">
          <div className="flex items-center justify-between">
            <span className="text-secondary text-xs font-medium uppercase tracking-wider">
              Dependency Readiness (/ready)
            </span>
            {readinessOk ? (
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-700 dark:text-emerald-400">
                <CheckCircle2 className="h-4 w-4" aria-hidden="true" />
                Ready (HTTP {snapshot?.readinessHttpStatus})
              </span>
            ) : (
              <span className="inline-flex items-center gap-1.5 text-xs font-semibold text-amber-700 dark:text-amber-400">
                <AlertTriangle className="h-4 w-4" aria-hidden="true" />
                {snapshot?.readiness
                  ? `Not Ready (HTTP ${snapshot.readinessHttpStatus})`
                  : "Unreachable"}
              </span>
            )}
          </div>
          <p className="mt-2 font-mono text-sm">
            {snapshot?.systemInfo
              ? `PG: ${snapshot.systemInfo.targets.postgres} · Redis: ${snapshot.systemInfo.targets.redis}`
              : "Dependency targets unavailable"}
          </p>
        </div>
      </div>

      {snapshot?.readiness && (
        <div className="mt-5 space-y-3">
          <h3 className="text-sm font-semibold">Dependency Probes</h3>
          {Object.values(snapshot.readiness.checks).map((check) => (
            <DependencyRow key={check.name} check={check} />
          ))}
        </div>
      )}

      {snapshot?.systemInfo && (snapshot.systemInfo.schema_info || snapshot.systemInfo.worker_info) && (
        <div className="mt-5 grid gap-4 sm:grid-cols-2">
          {snapshot.systemInfo.schema_info && (
            <div className="surface-muted rounded-lg p-4">
              <span className="text-secondary text-xs font-medium uppercase tracking-wider">
                Schema Migration
              </span>
              <p className="mt-1.5 font-mono text-xs">
                {snapshot.systemInfo.schema_info.alembic_revision
                  ? `Revision: ${snapshot.systemInfo.schema_info.alembic_revision}`
                  : "Not migrated"}
              </p>
            </div>
          )}
          {snapshot.systemInfo.worker_info && (
            <div className="surface-muted rounded-lg p-4">
              <span className="text-secondary text-xs font-medium uppercase tracking-wider">
                Indexing Workers
              </span>
              <p className="mt-1.5 font-mono text-xs">
                {snapshot.systemInfo.worker_info.active_workers} active ·{" "}
                {snapshot.systemInfo.worker_info.total_concurrency} concurrency slots
              </p>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
