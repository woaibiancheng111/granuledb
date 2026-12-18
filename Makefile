.PHONY: help install dev test cov lint fmt floor type check bench demo clean build release

PY ?= python
PYTEST ?= $(PY) -m pytest
SRC = src/granuledb

help: ## show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-12s\033[0m %s\n", $$1, $$2}'

install: ## install the package
	$(PY) -m pip install -e .

dev: ## install with development extras
	$(PY) -m pip install -e ".[dev]"

test: ## run the test suite
	$(PYTEST) -q

cov: ## run the test suite with coverage
	$(PYTEST) -q --cov=granuledb --cov-report=term-missing --cov-report=html

lint: ## lint with ruff
	$(PY) -m ruff check src tests benchmarks examples scripts

fmt: ## format with ruff
	$(PY) -m ruff format src tests benchmarks examples scripts
	$(PY) -m ruff check --fix src tests benchmarks examples scripts

type: ## strict type check
	$(PY) -m mypy --strict src/granuledb

floor: ## check the package uses no syntax newer than Python 3.9
	$(PY) scripts/check_floor.py

check: lint floor test ## the fast gates CI runs on one interpreter

bench: ## run the benchmark suite
	$(PY) benchmarks/bench.py

demo: ## create a demo store and print a summary
	$(PY) benchmarks/demo_store.py --path demo-store/demo.granule

clean: ## remove caches and build output
	rm -rf build dist *.egg-info .pytest_cache .ruff_cache .mypy_cache .coverage htmlcov coverage.xml
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +

build: clean ## build sdist + wheel
	$(PY) -m build

release: build ## upload to PyPI (needs TWINE_* env)
	$(PY) -m twine upload dist/*
