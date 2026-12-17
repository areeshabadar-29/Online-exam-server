# Deliverable D6: Contribution Statement & Ethics Undertaking

**Course:** CSC340 Computer Networks — Assignment 3  
**Project:** Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Member Contribution Statement

| Area | Member A (Server & Correctness) | Member B (Network, Load & Analysis) |
| :--- | :--- | :--- |
| **Core Modules** | `docs/protocol_spec.md`, `protocol.py`, `store.py`, `session.py`, `limits.py`, `metrics.py`, `server_common.py`, `server_threaded.py` (V1), `server_pool.py` (V2), `server_async.py` (V3), `Dockerfile.server` | `labnet/` (Docker Compose, `tc netem`/`tbf` profiles, `iptables` NAT router, `check_env.sh`, `verify_profiles.sh`), `loadgen/` (`behaviors.py`, `client.py`, `runner.py`), `experiments/capture.py`, `experiments/process_results.py`, `experiments/record_settings.py` |
| **Experiments & Verification** | `experiments/run_e1_e3_local.py` (E1, E3), `experiments/exp_e5_crash_recovery.py` & `verify_e5_zero_loss.py` (E5), `experiments/verify_e7_defense.py` (E7 defense), `tests/test_*.py` (19 tests) | `experiments/exp_e2_start_burst.py` (E2), `experiments/exp_e4_time_wait.py` (E4), `experiments/exp_e6_heterogeneous.py` (E6), `experiments/exp_e7_security.py` (E7 attack), `experiments/exp_e8_tcp_tuning.py` (E8), `experiments/docker_run_all_b.sh`, `tests/test_member_b.py` (6 tests) |
| **Analytical Models** | `experiments/analytical_a.py` (accept queue sizing, Little's Law, $M/M/1$ & $M/M/c$) | `experiments/analytical_b.py` (`TIME_WAIT` & port limits, SYN-loss delay, dead-peer detection) |
| **Report & Docs** | `docs/report_member_a.md` (Sections 3, 4, 8, 9), shared Sections 1, 10, 11 in `docs/final_report.md`, `Makefile`, `run_all.sh`, `README.md` | `docs/report_member_b.md` (Sections 2, 5, 6, 7), `docs/tcp_evidence_b.md` (8 transport items), shared Sections 1, 10, 11, `SETTINGS.md` |
| **Viva Cross-Explanation** | Prepared to explain all server, protocol, WAL durability, limits, and Member B's `labnet`/`tc`/evidence setup | Prepared to explain all `tc`/NAT/loadgen/evidence work and Member A's framing, idempotency, and durability logic |

**Contribution Split:** 50% Member A / 50% Member B. Core server modules (`V1/V2/V3`, `protocol.py`, `store.py`, `session.py`, `limits.py`, `metrics.py`, 19 server/durability tests, and analytical models) were authored and committed by Member A (`areeshabadar-29`), while network/load/capture modules (`labnet/`, `loadgen/`, `capture.py`, `process_results.py`, `analytical_b.py`, `exp_e2..e8`, 6 tests, and transport evidence drafts) were authored by Member B (`Aleesha-786`) and merged via PR into `main`. Subsequent Docker scale validation (`2,000` clients, `SYN`-cookie flood, `.pcap` generation), evaluation bug fixes, and final report unification were executed and committed cleanly under Member A (`areeshabadar-29`) after running joint verification.

---

## 2. Isolated-Lab Ethics Undertaking

We declare that:
1. All load testing, Slowloris simulations, and `hping3` SYN-flood experiments (`E7`) are executed **strictly against `127.0.0.1` loopback or inside the isolated Docker Compose `internal: true` bridge networks** (`172.28.0.0/16`) defined in `labnet/docker-compose.yml`.
2. Target-IP validation in `experiments/exp_e7_security.py` enforces loopback/private isolated subnet checks prior to running any attack traffic.
3. No university server, campus network, or external production system has been or will be targeted.

**Signed:**
- **Member A:** ________________________ (Date: ____________)
- **Member B:** ________________________ (Date: ____________)
