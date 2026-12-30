import {
  AlertTriangle,
  Ban,
  CheckCircle2,
  Clock,
  Loader2,
  XCircle,
} from "lucide-react";

interface StatusBadgeProps {
  status: string;
}

const STATUS_CONFIG: Record<
  string,
  { label: string; toneClass: string; icon: "check" | "spin" | "clock" | "error" | "warn" | "ban" }
> = {
  completed: {
    label: "Completed",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  parsed_ast: {
    label: "AST Parsed",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  parsed_fallback: {
    label: "Text Chunked",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "check",
  },
  partial_ast: {
    label: "Partial AST",
    toneClass: "text-amber-700 dark:text-amber-400 border-amber-500/40 bg-amber-500/10",
    icon: "warn",
  },
  running: {
    label: "Running",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "spin",
  },
  queued: {
    label: "Queued",
    toneClass: "text-amber-700 dark:text-amber-400 border-amber-500/40 bg-amber-500/10",
    icon: "clock",
  },
  failed: {
    label: "Failed",
    toneClass: "text-rose-700 dark:text-rose-400 border-rose-500/40 bg-rose-500/10",
    icon: "error",
  },
  cancelled: {
    label: "Cancelled",
    toneClass: "text-slate-700 dark:text-slate-300 border-slate-500/40 bg-slate-500/10",
    icon: "ban",
  },
  skipped: {
    label: "Skipped",
    toneClass: "text-slate-700 dark:text-slate-300 border-slate-500/40 bg-slate-500/10",
    icon: "ban",
  },
  ready: {
    label: "Embeddings Ready",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  in_progress: {
    label: "Embedding",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "spin",
  },
  not_started: {
    label: "Not Embedded",
    toneClass: "text-slate-700 dark:text-slate-300 border-slate-500/40 bg-slate-500/10",
    icon: "clock",
  },
  partial: {
    label: "Partial Embeddings",
    toneClass: "text-amber-700 dark:text-amber-400 border-amber-500/40 bg-amber-500/10",
    icon: "warn",
  },
  verified: {
    label: "Verified Citations",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  repaired_verified: {
    label: "Repaired & Verified",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "check",
  },
  insufficient_evidence: {
    label: "Insufficient Evidence",
    toneClass: "text-amber-700 dark:text-amber-400 border-amber-500/40 bg-amber-500/10",
    icon: "warn",
  },
  incremental: {
    label: "Incremental",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "check",
  },
  full: {
    label: "Full Rebuild",
    toneClass: "text-indigo-700 dark:text-indigo-400 border-indigo-500/40 bg-indigo-500/10",
    icon: "check",
  },
  no_change: {
    label: "No Changes",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  completed_no_change: {
    label: "Up to Date",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  accepted: {
    label: "Accepted",
    toneClass: "text-emerald-700 dark:text-emerald-400 border-emerald-500/40 bg-emerald-500/10",
    icon: "check",
  },
  coalesced: {
    label: "Coalesced",
    toneClass: "text-sky-700 dark:text-sky-400 border-sky-500/40 bg-sky-500/10",
    icon: "check",
  },
  out_of_order: {
    label: "Out of Order",
    toneClass: "text-amber-700 dark:text-amber-400 border-amber-500/40 bg-amber-500/10",
    icon: "warn",
  },
  duplicate: {
    label: "Duplicate",
    toneClass: "text-slate-700 dark:text-slate-300 border-slate-500/40 bg-slate-500/10",
    icon: "ban",
  },
  ignored: {
    label: "Ignored",
    toneClass: "text-slate-700 dark:text-slate-300 border-slate-500/40 bg-slate-500/10",
    icon: "ban",
  },
};

export function StatusBadge({ status }: StatusBadgeProps) {
  const cfg = STATUS_CONFIG[status] ?? {
    label: status,
    toneClass: "border-current/25",
    icon: "clock",
  };

  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-0.5 text-xs font-semibold ${cfg.toneClass}`}
    >
      {cfg.icon === "check" && <CheckCircle2 className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
      {cfg.icon === "spin" && (
        <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin" aria-hidden="true" />
      )}
      {cfg.icon === "clock" && <Clock className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
      {cfg.icon === "warn" && (
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      )}
      {cfg.icon === "error" && <XCircle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
      {cfg.icon === "ban" && <Ban className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />}
      <span>{cfg.label}</span>
    </span>
  );
}
