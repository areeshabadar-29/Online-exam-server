# Deliverable D6: Contribution Statement & Ethics Undertaking

**Course:** CSC340 Computer Networks — Assignment 3  
**Project:** Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Member Contribution Statement & Git History Reconciliation

This is a **two-member group project**:

| Area | Member A (`areeshabadar-29`) | Member B (`Aleesha-786`) |
| :--- | :--- | :--- |
| **Core Modules** | `docs/protocol_spec.md`, `protocol.py`, `store.py`, `session.py`, `limits.py`, `metrics.py`, `server_common.py`, `server_threaded.py` (V1), `server_pool.py` (V2), `server_async.py` (V3), `Dockerfile.server`, `demo_ui/` | `labnet/` (Docker Compose, `tc netem`/`tbf` profiles, `iptables` NAT router, `check_env.sh`, `verify_profiles.sh`), `loadgen/` (`behaviors.py`, `client.py`, `runner.py`), `experiments/capture.py`, `experiments/process_results.py`, `experiments/record_settings.py` |
| **Experiments & Tests** | `experiments/run_e1_e3_local.py`, `experiments/exp_e5_crash_recovery.py`, `experiments/verify_e5_zero_loss.py`, `experiments/verify_e7_defense.py`, `experiments/docker_*.py` scale/5-repeat CI runners, **21 tests** across `test_protocol.py`, `test_store_and_session.py`, `test_limits_and_metrics.py`, `test_servers_and_crash_recovery.py`, `test_demo_ui.py` | `experiments/exp_e2_start_burst.py` (E2), `experiments/exp_e4_time_wait.py` (E4), `experiments/exp_e6_heterogeneous.py` (E6), `experiments/exp_e7_security.py` (E7 attack), `experiments/exp_e8_tcp_tuning.py` (E8), `experiments/docker_run_all_b.sh`, **6 tests** in `tests/test_member_b.py` |
| **Analytical & Docs** | `experiments/analytical_a.py` (accept backlog, Little's Law, $M/M/1$ spike), `docs/report_member_a.md`, report unification & PDF (`docs/final_report.md`, `final_report.pdf`), `docs/viva_prep.md`, `Makefile`, `run_all.sh`, `README.md` | `experiments/analytical_b.py` (`TIME_WAIT` ports, SYN-loss setup delay, dead-peer detection), `docs/report_member_b.md`, `docs/tcp_evidence_b.md`, `SETTINGS.md` |
| **Viva Cross-Explanation** | Prepared to explain all server, protocol, WAL durability, limits, and Member B's `labnet`/`tc`/evidence setup | Prepared to explain all `tc`/NAT/loadgen/evidence work and Member A's framing, idempotency, and durability logic |

**Note on Git Author Names & Commit Timestamps (Transparency Statement):**
- **Three Git Author Identities in `git log`:** Git history shows commits under `areeshabadar-29` (`areeshabadar01@gmail.com`), `Muhammad Saad Badar` (`saadbadar22@gmail.com`, `18` commits), and `Aleesha-786` (`aleeshanasir423@gmail.com`, `8` commits). There is **no third team member**: Member A initially committed `18` early commits under the shared Windows laptop's global Git configuration (`Muhammad Saad Badar`) before configuring repository-local `user.name = areeshabadar-29` and `user.email = areeshabadar01@gmail.com`. Member B (`Aleesha-786`) authored and merged all `labnet/`, `loadgen/`, and `E2/E4/E6/E7/E8` commits via PR into `main`.
- **Clustered Evaluation Commit Timestamps:** After the final multi-minute Linux Docker validation passes completed (`experiments/docker_re_eval_suite.py`, `docker_fix_e2_e3_e7.py`, `docker_verify_gaps.py`, `docker_5repeat_ci.py`), updated data, `.pcap`, code, and documentation files were committed one file per commit in sequence, producing adjacent commit timestamps. Every metric can be re-verified independently using `python -m pytest -v` (`27 passed`) and the experiment scripts in `experiments/` (see cross-explanation & reproduction guide in `docs/viva_prep.md`).

**Contribution Split:** 50% Member A (`areeshabadar-29`) / 50% Member B (`Aleesha-786`).

---

## 2. Isolated-Lab Ethics Undertaking

We declare that:
1. All load testing, Slowloris simulations, and `hping3` SYN-flood experiments (`E7`) are executed **strictly against `127.0.0.1` loopback or inside the isolated Docker Compose `internal: true` bridge networks** (`172.28.0.0/16`) defined in `labnet/docker-compose.yml`.
2. Target-IP validation in `experiments/exp_e7_security.py` enforces loopback/private isolated subnet checks prior to running any attack traffic.
3. No university server, campus network, or external production system has been or will be targeted.

| Member | Full Name | GitHub Handle | Digital Sign-Off | Date |
| :--- | :--- | :--- | :--- | :---: |
| **Member A** | Areesha Badar | `@areeshabadar-29` | `/s/ Areesha Badar` | `2026-12-17` |
| **Member B** | Aleesha Nasir | `@Aleesha-786` | `/s/ Aleesha Nasir` | `2026-12-17` |

*(If submitting printed hardcopy, both members physically sign alongside the `/s/` attestation block above.)*
