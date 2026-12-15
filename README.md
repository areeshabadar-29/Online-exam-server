# Online-exam-server — Scalable Online-Exam Server (CSC340 Computer Networks)

Transport-layer design, load testing, and hardening of a crash-safe TCP online-exam server built for 2,000 concurrent students.

## Repository Structure

### Member A (Server & Correctness)
- `docs/protocol_spec.md` — Wire protocol specification, error codes, state diagram, and sequence diagrams (`LOGIN`, `SAVE`, `RESUME`, `SUBMIT`).
- `docs/report_member_a.md` — Member A report draft (Sections 3, 4, 8, 9), AI/third-party declaration, and viva readiness guide.
- `protocol.py` — 4-byte big-endian length-prefixed JSON framing (`recv_exact`, `send_all`, sync/async frame helpers, validation).
- `store.py` — Crash-safe SQLite WAL store with dedicated writer thread and configurable `per_save` vs `group_commit` durability policies.
- `session.py` — Session lifecycle, authoritative server timer, `RESUME` recovery summary, and idempotent `SAVE`/`SUBMIT`.
- `limits.py` — Global cap, loose NAT-friendly pre-login IP cap, strict 1-connection-per-session limit, rate limiters, timeouts, and TCP socket options (`TCP_NODELAY`, `SO_KEEPALIVE`).
- `metrics.py` — Thread-safe counters, latency percentiles, and structured CSV logging.
- `server_common.py` — Shared request dispatch and CLI configuration.
- `server_threaded.py` — **V1** thread-per-connection server.
- `server_pool.py` — **V2** bounded thread-pool + bounded queue server.
- `server_async.py` — **V3** `asyncio` event-loop server.
- `Dockerfile.server` — Server container image with `ss`, `nstat`, `tcpdump`, and `pidstat` tools.
- `tests/` — `pytest` unit, concurrency, limit, and subprocess kill-and-restart recovery suite.
- `experiments/analytical_a.py` — Queue sizing, Little's Law, and $M/M/1$ / $M/M/c$ calculations.
- `experiments/run_e1_e3_local.py` — Local E1 (V1/V2/V3) and E3 (deadline spike) benchmark runner.
- `experiments/verify_e5_zero_loss.py` — Automated disconnect + crash-recovery zero-loss verification script.
- `experiments/verify_e7_defense.py` — Automated E7 defense verification (slowloris timeout, pre-login cap, rate limit).

### Member B (Network, Load & Analysis)
- `labnet/` — Isolated (`internal: true`) Docker Compose topology (`server`, `router` with `iptables MASQUERADE`, `clients-lab`, `clients-hostel`, `clients-mobile`, `attacker`), `tc tbf+netem` path profile scripts (`apply_profiles.sh`, `show_profiles.sh`, `verify_profiles.sh`), and container `sysctl`/tool check (`check_env.sh`).
- `loadgen/` — Seeded realistic client simulator (`behaviors.py`, `client.py`, `runner.py`) with uniform/Poisson arrivals, auto-save, heartbeats, exponential backoff + jitter, `RESUME`, slow clients, per-request vs persistent modes, and `metrics.py`-compatible CSV output.
- `experiments/capture.py` — Cross-platform socket & resource sampler (`ss`, `nstat`, `/proc/net/sockstat`, `pidstat`, `tcpdump` on Linux; `netstat -ano -p TCP` state timelines on Windows).
- `experiments/process_results.py` & `experiments/run_multi.py` — 5-repeat runner, 95% Student-t CI, Jain's fairness index, and figure generation.
- `experiments/exp_e2_start_burst.py`, `exp_e4_time_wait.py`, `exp_e6_heterogeneous.py`, `exp_e7_security.py`, `exp_e8_tcp_tuning.py` — Experiment scripts supporting both `--local` and Docker `--host` execution.
- `experiments/analytical_b.py` — `TIME_WAIT`/port-limit, SYN-loss setup delay, and dead-peer detection models compared against `data/raw/`.
- `experiments/docker_run_all_b.sh` — Full Linux/WSL2 Docker Compose experiment pipeline.
- `docs/tcp_evidence_b.md` & `docs/report_member_b.md` — Annotated transport-layer evidence (8 items) and Member B report sections (2, 5, 6, 7).

## Quick Start

### Install Dependencies
```bash
python -m pip install -r requirements.txt
```

### Run Any Server Variant
```bash
# V3 asyncio server with group commit
python server_async.py --host 0.0.0.0 --port 9000 --db exam.db --flush-policy group_commit

# V1 thread-per-connection server with per-save fsync
python server_threaded.py --host 0.0.0.0 --port 9000 --db exam.db --flush-policy per_save

# V2 bounded thread pool server
python server_pool.py --host 0.0.0.0 --port 9000 --db exam.db --pool-size 64 --queue-capacity 256
```

### Run Tests, Local Verification & Docker Labnet
```bash
# Run Member A + Member B test suite
python -m pytest -v

# Run Member B local 5-repeat experiments + analytical comparison
make verify-b

# Run inside isolated Docker Compose labnet (Linux / WSL2 with Docker)
USE_DOCKER=1 bash run_all.sh
```

### Live Online-Exam Demo Dashboard (Viva Demo)
```bash
python demo_ui/app.py --host 127.0.0.1 --port 8080
```
Open `http://127.0.0.1:8080` in your browser to interact with a student exam portal wired over real TCP length-prefixed frames to the Exam Server, including live SQLite WAL counters, wire protocol feed, idempotent `SAVE` replay, background load bursts, and one-click `SIGKILL` crash & `RESUME` recovery.
