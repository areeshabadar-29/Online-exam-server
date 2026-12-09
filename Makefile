PYTHON ?= python

.PHONY: help install test e1-e3 e5 e7 analytical verify-a

help:
	@echo "Targets:"
	@echo "  install     Install Python dependencies"
	@echo "  test        Run pytest suite (framing, WAL, idempotency, V1/V2/V3, crash recovery)"
	@echo "  e1-e3       Run local E1 (V1/V2/V3) & E3 (deadline spike) benchmarks"
	@echo "  e5          Run E5 zero-loss disconnect + crash-recovery verification"
	@echo "  e7          Run E7 defense verification (slowloris, pre-login caps, rate limit)"
	@echo "  analytical  Print Member A analytical queue sizing & M/M/1/M/M/c report"
	@echo "  verify-a    Run all Member A tests and verifications end-to-end"

install:
	$(PYTHON) -m pip install -r requirements.txt

test:
	$(PYTHON) -m pytest -v

e1-e3:
	$(PYTHON) experiments/run_e1_e3_local.py

e5:
	$(PYTHON) experiments/verify_e5_zero_loss.py --server server_async.py --flush-policy group_commit

e7:
	$(PYTHON) experiments/verify_e7_defense.py

analytical:
	$(PYTHON) experiments/analytical_a.py --compare-json data/raw/e1_e3_local.json

verify-a: test e5 e7 analytical e1-e3
