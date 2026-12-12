COMPOSE ?= docker compose

.PHONY: up seed

up:
	npm ci --prefix frontend
	npm run build --prefix frontend
	docker compose up -d --build

seed:
	$(COMPOSE) run --rm --no-deps -T \
		-v "$(CURDIR)/backend/scripts:/app/scripts:ro" \
		backend /app/.venv/bin/python /app/scripts/seed_demo.py
