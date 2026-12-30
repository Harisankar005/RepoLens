import { type FormEvent, useId, useRef, useState } from "react";
import { AlertTriangle, GitBranch, Plus } from "lucide-react";

interface RepoSubmissionFormProps {
  submitting: boolean;
  error: string | null;
  onSubmit: (url: string, branchOrRef?: string) => Promise<void>;
}

export function RepoSubmissionForm({ submitting, error, onSubmit }: RepoSubmissionFormProps) {
  const headingId = useId();
  const urlId = useId();
  const urlHelpId = useId();
  const urlErrId = useId();
  const refId = useId();
  const refHelpId = useId();

  const [url, setUrl] = useState("");
  const [branchOrRef, setBranchOrRef] = useState("");
  const [fieldError, setFieldError] = useState<string | null>(null);
  const urlInputRef = useRef<HTMLInputElement>(null);

  function validateClientUrl(raw: string): string | null {
    const trimmed = raw.trim();
    if (!trimmed) {
      return "Enter a public GitHub repository URL (for example https://github.com/pallets/flask).";
    }
    if (!trimmed.toLowerCase().startsWith("https://github.com/") && !trimmed.toLowerCase().startsWith("https://www.github.com/")) {
      return "Only public https://github.com/<owner>/<repo> URLs are supported.";
    }
    return null;
  }

  async function handleSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const clientErr = validateClientUrl(url);
    if (clientErr) {
      setFieldError(clientErr);
      urlInputRef.current?.focus();
      return;
    }
    setFieldError(null);
    await onSubmit(url, branchOrRef || undefined);
  }

  const displayedError = fieldError ?? error;

  return (
    <section
      id="submit-repository"
      aria-labelledby={headingId}
      className="surface-card rounded-xl p-6"
    >
      <h2 id={headingId} className="text-lg font-semibold">
        Index a Public GitHub Repository
      </h2>
      <p className="text-secondary mt-1 text-sm">
        Submit a public <code className="font-mono">https://github.com/&lt;owner&gt;/&lt;repo&gt;</code>{" "}
        URL for isolated shallow cloning and Tree-sitter AST indexing.
      </p>

      <form
        aria-labelledby={headingId}
        onSubmit={(e) => void handleSubmit(e)}
        noValidate
        className="mt-5 grid gap-4 md:grid-cols-[2fr_1fr_auto] md:items-start"
      >
        <div className="flex flex-col gap-1.5">
          <label htmlFor={urlId} className="text-sm font-medium">
            GitHub Repository URL <span aria-hidden="true">*</span>
          </label>
          <input
            ref={urlInputRef}
            id={urlId}
            name="url"
            type="url"
            required
            value={url}
            onChange={(e) => {
              setUrl(e.target.value);
              if (fieldError) setFieldError(null);
            }}
            onBlur={() => {
              if (url.trim()) {
                setFieldError(validateClientUrl(url));
              }
            }}
            placeholder="https://github.com/owner/repository"
            autoComplete="url"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
            enterKeyHint="next"
            aria-required="true"
            aria-invalid={displayedError ? "true" : undefined}
            aria-describedby={displayedError ? `${urlHelpId} ${urlErrId}` : urlHelpId}
            className="surface-muted min-h-12 rounded-lg px-3.5 py-2.5 text-sm"
          />
          <span id={urlHelpId} className="text-secondary text-xs">
            Public HTTPS GitHub repository root URL only.
          </span>
        </div>

        <div className="flex flex-col gap-1.5">
          <label htmlFor={refId} className="text-sm font-medium">
            Branch or Tag <span className="text-secondary font-normal">(optional)</span>
          </label>
          <div className="relative flex items-center">
            <GitBranch
              className="text-secondary pointer-events-none absolute left-3 h-4 w-4"
              aria-hidden="true"
            />
            <input
              id={refId}
              name="branch_or_ref"
              type="text"
              value={branchOrRef}
              onChange={(e) => setBranchOrRef(e.target.value)}
              placeholder="Default branch"
              autoCorrect="off"
              autoCapitalize="none"
              spellCheck={false}
              enterKeyHint="done"
              aria-describedby={refHelpId}
              className="surface-muted min-h-12 w-full rounded-lg py-2.5 pr-3.5 pl-9 text-sm"
            />
          </div>
          <span id={refHelpId} className="text-secondary text-xs">
            Leave blank to clone the default branch.
          </span>
        </div>

        <div className="md:pt-7">
          <button
            type="submit"
            disabled={submitting}
            className="inline-flex min-h-12 w-full items-center justify-center gap-2 rounded-lg bg-sky-700 px-5 py-2.5 text-sm font-semibold text-white hover:bg-sky-800 disabled:opacity-60 md:w-auto"
          >
            <Plus className="h-4 w-4" aria-hidden="true" />
            <span>{submitting ? "Submitting…" : "Index Repository"}</span>
          </button>
        </div>
      </form>

      {displayedError && (
        <div
          id={urlErrId}
          role="alert"
          aria-live="polite"
          className="mt-4 flex items-start gap-2.5 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3.5 text-sm"
        >
          <AlertTriangle
            className="mt-0.5 h-4 w-4 shrink-0 text-rose-600 dark:text-rose-400"
            aria-hidden="true"
          />
          <span>{displayedError}</span>
        </div>
      )}
    </section>
  );
}
