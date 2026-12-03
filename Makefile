# Bellhaven reconciliation - dev workflow. `make demo` runs everything against the local fake.
PY          ?= python
PORT        ?= 5055
DEV_URL     := http://127.0.0.1:$(PORT)
DEV_TOKEN   ?= dev-token
DEMO_DB     ?= data/demo_state.db
DEV_ENV     := BH_BASE_URL=$(DEV_URL) BH_TOKEN=$(DEV_TOKEN) BH_STATE_DB=$(DEMO_DB) BH_CRM_ACCOUNT_URL=$(DEV_URL)/api/v1/accounts/{account_id}

.PHONY: install test check dry-run run review devserver demo demo-apply verify clean

install:
	$(PY) -m pip install -r requirements.txt

test:
	$(PY) -m pytest -q

# Live targets use BH_BASE_URL / BH_TOKEN / BH_STATE_DB from your environment.
check:
	$(PY) pipeline.py --check

dry-run:
	$(PY) pipeline.py --dry-run

run:
	$(PY) pipeline.py

review:
	$(PY) -m app.server

devserver:
	DEVSERVER_PORT=$(PORT) DEVSERVER_TOKEN=$(DEV_TOKEN) $(PY) -m devserver

# Full local demo: fresh devserver + fresh demo DB -> pipeline -> review app on :5050.
# Ctrl-C stops the review app and the devserver.
demo:
	rm -f $(DEMO_DB)
	@DEVSERVER_PORT=$(PORT) DEVSERVER_TOKEN=$(DEV_TOKEN) $(PY) -m devserver > data/devserver.log 2>&1 & \
	DS=$$!; trap "kill $$DS 2>/dev/null" EXIT INT TERM; \
	for i in $$(seq 50); do curl -sf $(DEV_URL)/communities >/dev/null && break; sleep 0.2; done; \
	curl -sf -X POST $(DEV_URL)/__reset >/dev/null; \
	$(DEV_ENV) $(PY) pipeline.py --check && \
	$(DEV_ENV) $(PY) pipeline.py --dry-run && \
	$(DEV_ENV) $(PY) pipeline.py && \
	echo "Review app: http://127.0.0.1:5050  (devserver on $(DEV_URL); Ctrl-C to stop)" && \
	( (sleep 1.5; $(PY) -m webbrowser -t http://127.0.0.1:5050 >/dev/null 2>&1) & \
	  $(DEV_ENV) $(PY) -m app.server )

# Against an already-running `make devserver`: apply pending proposals / print end state.
demo-apply:
	$(DEV_ENV) $(PY) scripts/demo_apply.py

verify:
	$(DEV_ENV) $(PY) scripts/verify_crm.py

clean:
	rm -rf .pytest_cache data/demo_state.db data/devserver.log data/snapshots
	find . -name __pycache__ -type d -prune -exec rm -rf {} +
