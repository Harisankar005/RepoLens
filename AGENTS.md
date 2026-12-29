# AGENTS.md — RepoLens Engineering & Agent Guidelines

This file defines repository conventions for human contributors and AI coding agents working on RepoLens.

## 1. Core Engineering Standards

1. **Respect Phase Boundaries:** Implement only the active phase. Do not build speculative Phase 2–5 endpoints, fake ingestion handlers, or mock RAG responses presented as working features.
2. **No Fabricated Telemetry or Benchmarks:** Never invent performance metrics, accuracy numbers, or mock health statuses. Readiness probes (`/ready`) must inspect real PostgreSQL (`pgvector`) and Redis connections and fail with `503` when unreachable.
3. **Secret Hygiene:** Never commit `.env`, API keys, tokens, or private certificates. Use `SecretStr` in Pydantic settings and keep `.env.example` free of real secrets.
4. **Local-First Open Source:** Every core capability must be runnable locally via Docker Compose + standard Python/Node tooling without proprietary lock-in.

## 2. Monorepo Boundaries

- `backend/`: Python 3.12+, FastAPI, Pydantic v2, `psycopg` (v3 async), `redis.asyncio`, `ruff`, `mypy`, `pytest`.
- `frontend/`: React 19, TypeScript (strict), Vite, Tailwind CSS, ESLint, Vitest, Testing Library.
- `infrastructure/`: Dockerfiles, `docker-compose.yml`, `docker-compose.dev.yml`, and PostgreSQL init SQL.
- `tests/`: Cross-stack Playwright E2E tests verifying real browser <-> frontend <-> backend behavior.
- `benchmarks/`: Evaluation harnesses and reference fixtures (results must be reproducible and measured, never fabricated).

## 3. Verification Requirements

Before marking any change complete, run and verify:

- **Backend:**
  - `ruff check .`
  - `ruff format --check .`
  - `mypy src tests`
  - `pytest tests/unit`
- **Frontend:**
  - `npm run lint`
  - `npm run typecheck`
  - `npm test`
  - `npm run build`
- **Cross-stack (when backend & frontend servers are running):**
  - `npx playwright test` in `tests/e2e`

## 4. Browser Support & Frontend Accessibility Policy

- Support modern evergreen browsers (`Baseline Widely Available`).
- Declare `<meta name="color-scheme" content="light dark">` and `:root { color-scheme: light dark; }`.
- Maintain semantic HTML landmarks (`<header>`, `<nav>`, `<main>`, `<footer>`), one `<h1>` per view, keyboard focus visibility (`:focus-visible`), and non-color-only status indicators (icons + text labels alongside status colors).
