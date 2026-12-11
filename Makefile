# Recipes are single commands so they work in both sh (Linux/macOS/CI) and cmd.exe (Windows).
UV ?= uv
PY = $(UV) run python

.PHONY: help setup up down test test-integration test-contract lint format typecheck security \
        evals evals-baseline results loadtest demo docs-check openapi sdk-wheel destroy clean

help:
	@echo "setup up down test test-integration test-contract lint typecheck security evals loadtest demo destroy"

setup:
	$(UV) sync
	$(PY) scripts/init_env.py

up:
	docker compose up -d --build
	$(PY) scripts/wait_for_gateway.py

down:
	docker compose down

test:
	$(UV) run pytest -m "not integration and not contract" --cov --cov-report=term --cov-report=xml

test-integration:
	$(PY) scripts/run_integration_tests.py

test-contract:
	$(UV) run pytest tests/contract -m contract -q

lint:
	$(UV) run ruff check .
	$(UV) run ruff format --check .

format:
	$(UV) run ruff format .
	$(UV) run ruff check --fix .

typecheck:
	$(UV) run mypy

security:
	$(UV) run bandit -c pyproject.toml -r src sdk/llm_gateway_client -q -ll
	$(UV) run pip-audit --skip-editable --progress-spinner off

evals:
	$(PY) scripts/run_offline_evals.py

evals-baseline:
	$(PY) scripts/run_offline_evals.py --record

results:
	$(PY) scripts/build_results.py

loadtest:
	$(PY) loadtests/run_scenarios.py

demo:
	$(PY) scripts/demo.py

docs-check:
	$(PY) scripts/check_docs_coverage.py

openapi:
	$(PY) scripts/export_openapi.py

sdk-wheel:
	$(UV) build sdk --wheel --out-dir dist

destroy:
	$(PY) scripts/destroy.py

clean:
	$(PY) -c "import shutil;[shutil.rmtree(p, ignore_errors=True) for p in ['.pytest_cache','.mypy_cache','.ruff_cache','htmlcov','dist']]"
