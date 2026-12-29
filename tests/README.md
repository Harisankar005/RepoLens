# Cross-Stack & E2E Tests

End-to-end browser tests using **Playwright** live in `tests/e2e/`.

- **Unit & API tests** for the Python backend live in `backend/tests/unit/`.
- **Service integration tests** (requiring live PostgreSQL + Redis) live in `backend/tests/integration/`.
- **Frontend component tests** (Vitest + Testing Library) live in `frontend/src/test/`.
- **Browser E2E tests** (`tests/e2e/`) validate the full user-visible behavior between the React frontend and FastAPI backend.
