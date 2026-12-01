.PHONY: test up down migrate

test:
	poetry run pytest

up:
	docker compose up --build

down:
	docker compose down

migrate:
	poetry run alembic upgrade head
