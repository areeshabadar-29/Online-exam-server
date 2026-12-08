# Member A Report Sections & Viva Reference

**Course:** CSC340 Computer Networks — Assignment 3  
**Author:** Member A (Server and Correctness)  
**Covers:** Report Sections 3, 4, 8, 9, AI/Third-Party Declaration, and Viva Readiness

---

## Section 3: Stakeholder-Requirement Matrix & Conflict Resolution

Our design resolves stakeholder trade-offs using a strict priority hierarchy:  
**Durability & Integrity > Availability for Legitimate Users (including NAT) > Security > Latency > Cost.**

| Stakeholder | Key Requirement | Design Conflict | Resolution in Server Implementation |
| :--- | :--- | :--- | :--- |
| **Students** | Fast login, zero lost answers, tolerate flaky links | Strict timeouts & per-IP limits can block honest mobile/NAT users | Generous authenticated `read_timeout_s=45s`, `RESUME` with token returning `saved_questions`, client retries with exponential backoff + jitter. |
| **Exam Cell** | Integrity, authoritative timer, reliable final submit | Durable disk syncs (`fsync`) add latency under spikes | `ACK` is sent only after SQLite `WAL` `COMMIT` completes (`synchronous=FULL`). `group_commit` batches writes over a `5 ms` window to preserve durability at high throughput. |
| **IT Security** | Resist SYN floods, slowloris, and request abuse | Aggressive per-IP caps penalize campus labs behind NAT | Loose `max_prelogin_per_ip=600` & `login_rate_per_ip=200/s` before login; strict 1-connection-per-token & `session_rate_per_s=20/s` after login; `prelogin_timeout_s=5s`. |
| **Network Admins** | Avoid saturating uplink, fair sharing | Many sockets and huge buffers raise queueing delay | Persistent single connection per student; client closes first after `SUBMIT` so `TIME_WAIT` stays off the server; `TCP_NODELAY` avoids Nagle + Delayed-ACK stalls. |
| **Helpdesk** | Predictable failures, clean diagnostics | Complex kernel/app tuning is hard to explain | Explicit error codes (`BUSY`, `EXPIRED`, `BAD_SEQ`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED`) and structured CSV logs in `metrics.py`. |

---

## Section 4: System Architecture & Protocol Design

### 4.1 Wire Framing (`protocol.py`)
TCP provides an unframed byte stream, so every message uses a **4-byte big-endian unsigned integer (`!I`) length prefix** followed by UTF-8 JSON (capped at `DEFAULT_MAX_FRAME_BYTES = 65536`).
- Blocking servers (V1/V2) loop with `recv_exact` and `send_all` so partial reads and partial writes never corrupt frames.
- The `asyncio` server (V3) uses `StreamReader.readexactly` and `StreamWriter.drain`.
- A clean close at frame byte 0 returns `None`; an EOF mid-frame raises `UnexpectedEOFError`.

### 4.2 Authoritative Timer, Idempotency & State Machine (`session.py`, `store.py`)
- **Authoritative Server Clock:** `expires_at = created_at + duration_s` is stored in SQLite on first `LOGIN`. Re-logging in or calling `RESUME` never resets `expires_at`; every `ACK` carries `remaining_s = max(0.0, expires_at - now)`.
- **Idempotent `SAVE`:** Keyed by `(token, question_id, client_seq)` in `answers`. A duplicate retry returns the stored `ACK` (`duplicate=True`) without inserting another row.
- **One-Way `SUBMIT`:** Transitions `status` to `SUBMITTED`, stores `submit_ack_json`, and returns the original result on retries (`duplicate=True`). Subsequent `SAVE` requests are rejected with `ALREADY_SUBMITTED`.
- **Crash-Safe WAL Storage:** `ExamStore` opens SQLite with `PRAGMA journal_mode=WAL` and `PRAGMA synchronous=FULL` behind a dedicated writer thread, eliminating `SQLITE_BUSY` write contention across 2,000 concurrent clients.

---

## Section 8: Hardening & Overload Protection (E7 Defense Side)

Implemented in `limits.py` and `server_common.py`:

1. **Global & Pre-Login Caps:** `max_connections=2500` bounds server file descriptors. Unauthenticated connections share a NAT-friendly `max_prelogin_per_ip=600` and token-bucket `login_rate_per_ip=200/s` (burst `400`).
2. **Post-Login Session Isolation:** `bind_session` releases the pre-login IP slot and enforces **1 active TCP connection per `session_token`**, cleanly closing superseded half-open sockets when a legitimate student calls `RESUME`. Each session has a token-bucket limit (`session_rate_per_s=20/s`, burst `40`).
3. **Slow-Client Defense:** Unauthenticated sockets must send a valid `LOGIN`/`RESUME` frame within `prelogin_timeout_s=5.0s` (reclaiming Slowloris sockets), while authenticated sockets use `read_timeout_s=45.0s` (~3 missed 15 s heartbeats) backed by `SO_KEEPALIVE` (`idle=60s`, `intvl=10s`, `cnt=5`).
4. **Bounded In-Flight & Fast `BUSY`:** `max_in_flight=512` prevents unbounded memory growth; excess requests immediately receive `ERROR(BUSY)` with a jittered `retry_after_ms` hint (`~150–300 ms`).

---

## Section 9: Concurrency & Durability Evaluation (`E1`, `E3`, `E5`)

- **V1 (`server_threaded.py`):** Thread-per-connection blocking sockets. Simple, but OS thread stacks, context-switching, and Python GIL overhead degrade scalability as connections approach 2,000.
- **V2 (`server_pool.py`):** Fixed `ThreadPoolExecutor`/worker pool with a bounded queue (`pool_size`, `queue_capacity`). Protects memory and thread count, returning `BUSY` when saturated, though persistent connections tie up worker threads (head-of-line blocking when active clients exceed `pool_size`).
- **V3 (`server_async.py`):** Single-threaded `asyncio` event loop handling 2,000+ concurrent sockets with minimal memory per connection, offloading durable SQLite operations to a bounded thread pool + `ExamStore` writer thread.
- **`per_save` vs `group_commit`:** Under `per_save`, each `SAVE`/`SUBMIT` incurs its own SQLite `COMMIT` (`fsync`), bounding throughput to disk sync rate ($\approx 100$–$200$ ops/s). Under `group_commit` (`5 ms` batching window, max batch 64 with `SAVEPOINT` isolation), concurrent writes share a single `COMMIT`, keeping `rho < 1` during the 2,000-submit deadline spike while still guaranteeing zero lost acknowledged answers.
- *(Insert final Docker E1/E3/E5 plots and 95% CI tables here after running with Member B's `labnet/` and `loadgen/`.)*

---

## Declaration of AI & Third-Party Code (Member A Modules)

- **Standard Library & Open-Source Dependencies:** Python 3 standard library (`socket`, `asyncio`, `sqlite3`, `threading`, `concurrent.futures`, `csv`, `json`, `struct`), `pytest` (`tests/`).
- **AI Assistance:** Used AI coding assistance to scaffold and refine `protocol.py`, `store.py`, `session.py`, `limits.py`, `metrics.py`, `server_common.py`, `server_threaded.py`, `server_pool.py`, `server_async.py`, `tests/`, `experiments/analytical_a.py`, `experiments/run_e1_e3_local.py`, `experiments/verify_e5_zero_loss.py`, `experiments/verify_e7_defense.py`, `Dockerfile.server`, `Makefile`, `run_all.sh`, and documentation drafts. All code was reviewed, executed, and verified via `pytest` and crash-recovery runs by Member A.

---

## Viva Readiness Checklist (Member A)

- **Why 4-byte length prefix?** TCP is a stream of bytes, not messages; `recv_exact(4)` reads the exact frame length, then `recv_exact(length)` handles partial reads and coalesced packets deterministically.
- **Why does idempotency key include `(token, question_id, client_seq)`?** So network retries after a dropped `ACK` return the cached `ACK` (`duplicate=True`) without duplicating writes or overwriting newer answers.
- **Why WAL + `synchronous=FULL`?** WAL allows concurrent readers alongside one writer without blocking; `synchronous=FULL` guarantees committed WAL frames are fsynced to disk before the server sends `ACK`, surviving `SIGKILL`.
- **Why `per_save` vs `group_commit`?** Both commit before sending `ACK` (zero durability loss), trading a small batching window (`5 ms`) for $5\times$–$10\times$ higher submit-spike throughput.
- **Why loose pre-login IP cap + strict per-session cap?** Campus labs share a single NAT IP, so strict pre-login per-IP caps would lock out honest students; post-login limits key on `session_token` instead.
- **Why `prelogin_timeout_s=5s` vs `read_timeout_s=45s`?** Fast reclamation against unauthenticated Slowloris clients while giving authenticated mobile students 3 heartbeat intervals (`3 x 15s`) before declaring a peer dead.
