# ktest-api: `make test` runs ty (types), pylint and yapf (lint and format), and the unit tests with
# coverage.
PYTHON := uv run --python 3.12 python
TY := uv run --python 3.12 ty
PY_SRC := src tests demos
PY_PATH := src:tests:demos

.PHONY: test typecheck lint fmt serve

test: typecheck lint
	$(PYTHON) -m coverage erase
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m coverage run -m unittest discover -s tests
	$(PYTHON) -m coverage combine -q
	$(PYTHON) -m coverage report

typecheck:
	$(TY) check

# pylint, and yapf in check mode. `make fmt` formats the code.
lint:
	PYTHONPATH=$(PY_PATH) $(PYTHON) -m pylint $(PY_SRC)
	$(PYTHON) -m yapf --diff --recursive $(PY_SRC)

fmt:
	$(PYTHON) -m yapf --in-place --recursive $(PY_SRC)

# Run the server with its Swagger page: make serve ARGS="--inventory hosts.yaml --ssh-key ~/.ssh/id".
# Then open http://127.0.0.1:8765/docs. ARGS are the flags of ktest-api serve.
serve:
	uv run --extra server ktest-api serve $(ARGS)
