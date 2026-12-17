PY ?= .venv/bin/python
export DL_SHARE_ROOT := $(CURDIR)/demo_share
export PYTHONPATH := $(CURDIR)
export DL_HOSTNAME := demo-host

.venv:
	python3 -m venv .venv && .venv/bin/pip install -q -e '.[dashboard,dev]'

test: .venv
	$(PY) -m pytest -q

demo-data: .venv
	$(PY) -m dl.migrate seed --universe demo
	$(PY) -m dl.migrate meta
	$(PY) bloomberg_loader.py --universe demo --demo --start-date 2022-01-03

demo: demo-data
	$(PY) -m uvicorn dashboard.app:app --host 127.0.0.1 --port 7016

clean:
	rm -rf demo_share

.PHONY: test demo demo-data clean
