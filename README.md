# Online-exam-server — Scalable Online-Exam Server (CSC340 Computer Networks)

Transport-layer design, load testing, and hardening of a crash-safe TCP online-exam server built for 2,000 concurrent students.

## Repository Structure

### Member A (Server & Correctness)
- `docs/protocol_spec.md` — Wire protocol specification, error codes, state diagram, and sequence diagrams (`LOGIN`, `SAVE`, `RESUME`, `SUBMIT`).
- `protocol.py` — 4-byte big-endian length-prefixed JSON framing (`recv_exact`, `send_all`, sync/async frame helpers, validation).
- `store.py` — Crash-safe SQLite WAL store with dedicated writer thread and configurable `per_save` vs `group_commit` durability policies.
- `session.py` — Session lifecycle, authoritative server timer, `RESUME` recovery summary, and idempotent `SAVE`/`SUBMIT`.
- `limits.py` — Global cap, loose NAT-friendly pre-login IP cap, strict 1-connection-per-session limit, rate limiters, timeouts, and TCP socket options (`TCP_NODELAY`, `SO_KEEPALIVE`).
- `metrics.py` — Thread-safe counters, latency percentiles, and structured CSV logging.
- `server_common.py` — Shared request dispatch and CLI configuration.
- `server_threaded.py` — **V1** thread-per-connection server.
- `server_pool.py` — **V2** bounded thread-pool + bounded queue server.
- `server_async.py` — **V3** `asyncio` event-loop server.
- `tests/` — `pytest` unit, concurrency, limit, and subprocess kill-and-restart recovery suite.
- `experiments/analytical_a.py` — Queue sizing, Little's Law, and $M/M/1$ / $M/M/c$ calculations.
- `experiments/verify_e5_zero_loss.py` — Automated crash-recovery zero-loss verification script.

### Member B (Network, Load & Analysis — Upcoming)
- `loadgen/` — Realistic 2,000-client load generator & behavior models.
- `labnet/` — Docker Compose, `tc netem`/`tbf` profiles, and `iptables` NAT router.
- `experiments/` — Experiment runners E1–E8 and result processing.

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

### Run Tests & Verification
```bash
python -m pytest -v
python experiments/verify_e5_zero_loss.py --server server_async.py --flush-policy group_commit
python experiments/analytical_a.py
```
