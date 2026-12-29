# RepoLens

> **Open-source AI codebase intelligence engine** for AST-aware indexing, hybrid semantic + keyword retrieval, citation-backed RAG answers, dependency visualization, and incremental repository synchronization.

[![CI](https://github.com/Harisankar005/RepoLens/actions/workflows/ci.yml/badge.svg)](https://github.com/Harisankar005/RepoLens/actions/workflows/ci.yml)

**Current Status:** **Phase 1 — Project Foundation (Verified)** (monorepo structure, FastAPI liveness/readiness API, React + TypeScript + Tailwind shell, live Dockerized PostgreSQL/`pgvector` + Redis verification, cross-stack Playwright E2E, CI, and test scaffolding).

---

## Core Capabilities (Planned Across Phases)

- **Repository Ingestion & Incremental Sync:** Shallow git cloning, SHA-256 content-addressable blob hashing, and commit-diff delta re-indexing.
- **AST-Aware Code Indexing:** Language-accurate structural chunking via **Tree-sitter** (preserving functions, classes, methods, docstrings, and import scopes).
- **Hybrid Retrieval:** Dense vector similarity (**pgvector** HNSW) fused with PostgreSQL full-text / trigram lexical search (`tsvector` + `pg_trgm`) via Reciprocal Rank Fusion (RRF).
- **Citation-Backed RAG:** **Gemini**-powered synthesis constrained to verified symbol and line-range spans.
- **Dependency Graph Visualization:** Extracted import/call graphs rendered interactively in the web UI.

See [ROADMAP.md](./ROADMAP.md) for phase breakdown and [ARCHITECTURE.md](./ARCHITECTURE.md) for system design and trade-offs.

---

## Repository Layout

```text
repolens/
├── backend/          # FastAPI API service, config, logging, Postgres/Redis probes, Pytest suite
├── frontend/         # React + TypeScript + Tailwind CSS UI shell, Vitest unit tests
├── infrastructure/   # Docker Compose stacks (full & infra-only) and PostgreSQL init SQL
├── tests/            # Cross-stack Playwright E2E test suite
├── benchmarks/       # Evaluation methodology & fixture placeholders (no fabricated results)
├── .github/          # GitHub Actions CI pipeline
├── ARCHITECTURE.md   # System architecture, data flow, and ADRs
├── ROADMAP.md        # Phased delivery plan (Phase 1 complete, Phase 2+ planned)
└── AGENTS.md         # Engineering & AI agent collaboration conventions
```

---

## Quick Start

### Prerequisites

- **Python** 3.12+ (recommended package manager: [`uv`](https://docs.astral.sh/uv/))
- **Node.js** 22+ and `npm`
- **Docker** and **Docker Compose** (for PostgreSQL with `pgvector` and Redis)

### 1. Configure Environment

```bash
cp .env.example .env
```

Review `.env` and adjust credentials if needed. Never commit `.env` or API keys.

### 2. Start Infrastructure (PostgreSQL + pgvector & Redis)

```bash
docker compose -f infrastructure/docker-compose.dev.yml up -d
```

Or bring up the entire containerized stack (Postgres, Redis, Backend, Frontend):

```bash
docker compose -f infrastructure/docker-compose.yml up --build
```

### 3. Run the Backend Locally

```bash
cd backend
uv venv
# Windows PowerShell: .venv\Scripts\Activate.ps1
# macOS/Linux: source .venv/bin/activate
uv pip install -e ".[dev]"
uvicorn repolens_api.main:app --reload --host 0.0.0.0 --port 8000
```

Verify endpoints:
- `GET http://localhost:8000/health` — Process liveness probe (`200 OK`)
- `GET http://localhost:8000/ready` — Dependency readiness probe (`200 OK` when Postgres + `pgvector` and Redis respond, `503 Service Unavailable` otherwise)
- `GET http://localhost:8000/api/v1/system/info` — Runtime metadata & phase status

### 4. Run the Frontend Locally

```bash
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173`. In the UI, the **System Status** panel queries `/health`, `/ready`, and `/api/v1/system/info` live—no mocked status values.

---

## Running Checks & Tests

### Backend

```bash
cd backend
ruff check .
ruff format --check .
mypy src tests
pytest tests/unit
```

To run integration tests against live Postgres + Redis:

```bash
# Linux/macOS:
RUN_INTEGRATION_TESTS=1 pytest tests/integration
# Windows PowerShell:
$env:RUN_INTEGRATION_TESTS = "1"; .venv\Scripts\python.exe -m pytest tests/integration -v
```

> **Verification Note (Phase 1):** Live infrastructure checks (`docker compose -f infrastructure/docker-compose.dev.yml up -d`, `GET /ready` returning `HTTP 200` with `pgvector` `1.0.0` + `pg_trgm` + Redis `PING`, `pytest tests/integration`, and cross-stack Playwright E2E with `EXPECT_SERVICES_READY=1`) have been verified locally.

### Frontend

```bash
cd frontend
npm run lint
npm run typecheck
npm test
npm run build
```

### Cross-Stack E2E (Playwright)

```bash
cd tests/e2e
npm install
npx playwright install chromium
npx playwright test
```

---

## Technology Stack

- **Backend:** Python 3.12+, FastAPI, Pydantic v2 (`pydantic-settings`), `psycopg` (v3), `redis.asyncio`, `ruff`, `mypy`, `pytest`
- **Frontend:** React 19, TypeScript (strict), Vite, Tailwind CSS v4, ESLint, Vitest, Testing Library
- **Data & Messaging:** PostgreSQL 16 (`pgvector`, `pg_trgm`), Redis 7
- **Planned AI / Parsing Engines (Phase 2+):** Tree-sitter, Google Gemini API
- **Infrastructure & QA:** Docker Compose, Playwright, GitHub Actions

---

## Current Limitations (Phase 1)

- **Foundation Scope Only:** Repository cloning, Tree-sitter AST parsing, embedding generation, hybrid search, citation-backed RAG, and dependency graph endpoints are intentionally deferred to Phases 2–4 and are reported as `planned` by `/api/v1/system/info`.
- **No Benchmark Numbers Yet:** `benchmarks/` contains the evaluation framework plan only; no performance or retrieval metrics are measured or reported in Phase 1.
- **Database Schema Deferred:** PostgreSQL initializes the `vector` and `pg_trgm` extensions; application tables and Alembic migrations begin in Phase 2.

---

## License

Open-source (MIT License planned prior to first public release).
