PY ?= python
DOMAIN ?= logistics
.PHONY: install test eval eval-all data deck contracts run-api run-ui demo-ui eval-compare scan docker
install: ; pip install -r requirements-dev.txt
test: ; $(PY) -m pytest -q
test-domain: ; TEST_DOMAIN=$(DOMAIN) $(PY) -m pytest -q
data: ; $(PY) scripts/gen_data.py
eval: ; $(PY) -m engine.evalharness --domain $(DOMAIN) --out reports
eval-all: ; for d in $$(ls domains); do $(PY) -m engine.evalharness --domain $$d --out reports || exit 1; done
deck: eval ; $(PY) scripts/make_deck.py --domain $(DOMAIN) --pdf
contracts: ; for d in $$(ls domains); do $(PY) scripts/export_contracts.py $$d; done
eval-compare: ; $(PY) scripts/eval_compare.py v1 v2 $(DOMAIN)
run-api: ; APP_DOMAIN=$(DOMAIN) uvicorn engine.api:app_factory --factory --port 8000
run-ui: ; APP_DOMAIN=$(DOMAIN) APP_USE_EXTERNAL_API=1 APP_API_URL=http://localhost:8000 streamlit run ui/app.py
demo-ui: ; APP_DOMAIN=$(DOMAIN) APP_UI_INPROC=1 streamlit run ui/app.py   # single process, mock model
scan: ; bandit -q -r engine -ll && pip-audit -r requirements.txt
docker: ; docker compose up --build
