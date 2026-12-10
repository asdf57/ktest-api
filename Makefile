# ktest-api: `make test` runs ty (types), pylint and yapf (lint and format), and the unit tests.
PYTHON := uv run --python 3.12 python
TY := uv run --python 3.12 ty
PY_SRC := src tests
PY_PATH := src:tests

.PHONY: test typecheck lint fmt

test: typecheck lint
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m unittest discover -s tests

typecheck:
	$(TY) check

# pylint, and yapf in check mode: `make fmt` formats.
lint:
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m yapf --diff --recursive $(PY_SRC)

fmt:
	$(PYTHON) -m yapf --in-place --recursive $(PY_SRC)
