PYTHON ?= python

.PHONY: help install test demo-ui e1-e3 e5 e5-ci e7 analytical verify-a e2-local e4-local e6-local e7-local e8-local analytical-b verify-b docker-up docker-verify docker-b docker-down

help:
	@echo "Targets:"
	@echo "  install       Install Python dependencies"
	@echo "  test          Run pytest suite (Member A + Member B)"
	@echo "  demo-ui       Launch live Online-Exam Demo Dashboard (http://127.0.0.1:8080)"
	@echo "  e1-e3         Run local E1 (V1/V2/V3) & E3 (deadline spike) benchmarks"
	@echo "  e5            Run E5 zero-loss disconnect + crash-recovery verification"
	@echo "  e7            Run E7 defense verification (slowloris, pre-login caps, rate limit)"
	@echo "  analytical    Print Member A analytical queue sizing & M/M/1/M/M/c report"
	@echo "  verify-a      Run all Member A tests and verifications end-to-end"
	@echo "  e2-local      Run Member B E2 start-burst local 5-repeat benchmark"
	@echo "  e4-local      Run Member B E4 TIME_WAIT local 5-repeat benchmark"
	@echo "  e6-local      Run Member B E6 heterogeneous & dead-peer local benchmark"
	@echo "  e7-local      Run Member B E7 attack-side / NAT-lockout local benchmark"
	@echo "  e8-local      Run Member B E8 TCP tuning local 5-repeat benchmark"
	@echo "  analytical-b  Print Member B analytical models vs measured comparisons"
	@echo "  verify-b      Run all Member B local benchmarks and analytical comparisons"
	@echo "  docker-up     Build & start isolated Docker labnet (Linux/WSL2)"
	@echo "  docker-verify Verify tc profiles & sysctls inside Docker labnet"
	@echo "  docker-b      Run full Member B Docker/tc/NAT/hping3 suite"
	@echo "  docker-down   Tear down Docker labnet"

install:
	$(PYTHON) -m pip install -r requirements.txt

test:
	$(PYTHON) -m pytest -v

demo-ui:
	$(PYTHON) demo_ui/app.py --host 127.0.0.1 --port 8080

e1-e3:
	$(PYTHON) experiments/run_e1_e3_local.py

e5:
	$(PYTHON) experiments/verify_e5_zero_loss.py --server server_async.py --flush-policy group_commit

e5-ci:
	$(PYTHON) experiments/exp_e5_crash_recovery.py

e7:
	$(PYTHON) experiments/verify_e7_defense.py

analytical:
	$(PYTHON) experiments/analytical_a.py --compare-json data/raw/e1_e3_local.json

verify-a: test e5 e7 analytical e1-e3

e2-local:
	$(PYTHON) experiments/exp_e2_start_burst.py --local --clients 80 --repeats 5 --windows 1.0,3.0 --backlogs 8,64

e4-local:
	$(PYTHON) experiments/exp_e4_time_wait.py --local --clients 30 --requests 8 --repeats 5

e6-local:
	$(PYTHON) experiments/exp_e6_heterogeneous.py --local --clients 60 --repeats 5 --saves 3

e7-local:
	$(PYTHON) experiments/exp_e7_security.py --local --legit-clients 30 --slow-clients 12 --repeats 5

e8-local:
	$(PYTHON) experiments/exp_e8_tcp_tuning.py --local --clients 40 --saves 4 --repeats 5

analytical-b:
	$(PYTHON) experiments/analytical_b.py --compare-dir data/raw

verify-b: test e2-local e4-local e6-local e7-local e8-local analytical-b

docker-up:
	docker compose -f labnet/docker-compose.yml up -d --build

docker-verify:
	bash labnet/check_env.sh
	bash labnet/verify_profiles.sh

docker-b:
	bash experiments/docker_run_all_b.sh

docker-down:
	docker compose -f labnet/docker-compose.yml down --remove-orphans
