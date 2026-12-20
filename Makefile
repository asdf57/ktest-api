# ktest-api: `make test` runs ty (types), pylint (lint), ruff format (format), and the unit tests with
# coverage. pytest runs the tests in parallel (pytest-xdist): a test must not depend on another.
PYTHON := uv run --python 3.12 python
TY := uv run --python 3.12 ty
PY_SRC := src tests demos
PY_PATH := src:tests:demos

.PHONY: test typecheck lint fmt

test: typecheck lint
	$(PYTHON) -m coverage erase
	$(PYTHON) -m coverage run -m pytest -q -n auto
	$(PYTHON) -m coverage combine -q
	$(PYTHON) -m coverage report

typecheck:
	$(TY) check

# pylint, and ruff format in check mode. `make fmt` formats the code.
lint:
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m ruff format --check $(PY_SRC)

fmt:
	$(PYTHON) -m ruff format $(PY_SRC)
