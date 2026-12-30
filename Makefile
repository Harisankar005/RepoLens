.PHONY: infra-up infra-down stack-up stack-down db-migrate worker backend-test frontend-test lint

infra-up:
	docker compose --env-file .env -f infrastructure/docker-compose.dev.yml up -d

infra-down:
	docker compose -f infrastructure/docker-compose.dev.yml down

stack-up:
	docker compose --env-file .env -f infrastructure/docker-compose.yml up --build

stack-down:
	docker compose -f infrastructure/docker-compose.yml down

db-migrate:
	cd backend && alembic upgrade head

worker:
	cd backend && python -m repolens_api.worker.main

backend-test:
	cd backend && pytest tests/unit

frontend-test:
	cd frontend && npm test

lint:
	cd backend && ruff check . && ruff format --check . && mypy src tests
	cd frontend && npm run lint && npm run typecheck
