.DEFAULT_GOAL := help

# Keep uv's cache writable and local to this checkout in constrained environments.
UV_CACHE_DIR ?= $(CURDIR)/.cache/uv
export UV_CACHE_DIR

.PHONY: help setup infra-up infra-down backend-run backend-dev demo-media demo-seed demo-seed-reset temporal-worker transcription-worker vision-worker outbox-dispatcher backend-test backend-lint backend-format backend-typecheck check

help:
	@printf '%s\n' 'Targets: setup infra-up infra-down backend-run backend-dev dev-tunnel demo-media demo-seed demo-seed-reset temporal-worker transcription-worker vision-worker outbox-dispatcher backend-test backend-lint backend-format backend-typecheck check'

setup:
	cd backend && uv sync --all-groups

infra-up:
	docker compose up -d

infra-down:
	docker compose down

backend-run:
	cd backend && uv run uvicorn app.main:app --app-dir src --host 127.0.0.1 --port 8000 --no-proxy-headers

backend-dev:
	cd backend && uv run uvicorn app.main:app --app-dir src --reload --host 127.0.0.1 --port 8000 --no-proxy-headers

demo-media:
	cd backend && PYTHONPATH=src uv run python -m app.dev.demo_media

demo-seed: demo-media
	cd backend && APP_MEDIA_ANALYSIS_LOCAL_ROOT="$(CURDIR)/backend/.demo-media" PYTHONPATH=src uv run python -m app.dev.seed_demo

demo-seed-reset: demo-media
	cd backend && APP_MEDIA_ANALYSIS_LOCAL_ROOT="$(CURDIR)/backend/.demo-media" PYTHONPATH=src uv run python -m app.dev.seed_demo --reset

temporal-worker:
	cd backend && PYTHONPATH=src uv run python -m app.workflows.worker

transcription-worker:
	cd backend && PYTHONPATH=src uv run python -m app.workflows.transcription_worker

vision-worker:
	cd backend && PYTHONPATH=src uv run python -m app.workflows.vision_worker

outbox-dispatcher:
	cd backend && PYTHONPATH=src uv run python -m app.workflows.outbox_dispatcher

backend-test:
	cd backend && uv run pytest

backend-lint:
	cd backend && uv run ruff check .

backend-format:
	cd backend && uv run ruff format .

backend-typecheck:
	cd backend && uv run pyright

check: backend-lint backend-typecheck backend-test

.PHONY: dev-tunnel dev-tunnel-probe
dev-tunnel:
	cd backend && PYTHONPATH=src uv run python -m app.dev.tunnel $(DEV_TUNNEL_ARGS)

dev-tunnel-probe:
	$(MAKE) dev-tunnel DEV_TUNNEL_ARGS="--instagram-contract-probe $(DEV_TUNNEL_ARGS)"
