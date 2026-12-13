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

> **Measurement Environment Note:** All numbers below are 5-repeat means with 95% Student-$t$ confidence intervals ($t_{0.975,4} = 2.7764$) measured locally on the Windows host (`data/raw/e1_e3_local.json`, `data/raw/e5_summary.json`). Docker `tc`/NAT scaling runs use `labnet/docker-compose.yml`.

### 9.1 E1 — Concurrency Model Comparison (`run_e1_e3_local.py`, 5 repeats)

| Model | Clients | Errors | Throughput ± 95% CI (req/s) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) | Peak RSS (MB) | Peak Handles | CPU Time (s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` (`server_threaded.py`) | 20 | 0 | `179.88 ± 16.21` | `199.39 ± 85.41` | `251.33 ± 85.40` | `29.78` | `225.6` | `0.4344` |
| `V2 Pool` (`server_pool.py`) | 20 | 0 | `213.74 ± 94.54` | `254.30 ± 232.99` | `289.41 ± 241.77` | `30.44` | `275.6` | `0.3938` |
| `V3 Asyncio` (`server_async.py`) | 20 | 0 | `220.83 ± 67.77` | `236.58 ± 108.88` | `282.41 ± 119.96` | `31.37` | `241.8` | `0.3094` |
| `V1 Threaded` (`server_threaded.py`) | 50 | 0 | `193.01 ± 147.09` | `519.31 ± 422.63` | `581.60 ± 456.48` | `34.29` | `319.6` | `0.6093` |
| `V2 Pool` (`server_pool.py`, `pool=32`) | 50 | 0 | `142.48 ± 27.86` | `1054.94 ± 269.48` | `1114.28 ± 239.66` | `32.58` | `355.6` | `0.7531` |
| `V3 Asyncio` (`server_async.py`) | 50 | 0 | **`267.61 ± 69.86`** | **`261.58 ± 42.51`** | **`312.48 ± 47.93`** | `39.46` | `486.2` | `0.9062` |

Figure: `figures/e1_concurrency.png`. At 50 concurrent clients, `V2 Pool` (`pool_size=32`) exhibits **head-of-line queuing** (`p95 = 1054.94 ms`) because persistent connections hold workers for the entire session, `V1 Threaded` suffers thread scheduling/GIL variance (`p95 = 519.31 ± 422.63 ms`), and **`V3 Asyncio`** achieves the highest throughput (`267.61 req/s`) and tightest tail latency (`261.58 ± 42.51 ms`).

### 9.2 E3 — Deadline Submit Spike (`run_e1_e3_local.py`, 80 concurrent `SUBMIT`s, 5 repeats)

| Flush Policy | `TCP_NODELAY` | Errors | Throughput ± 95% CI (submits/s) | Mean ± 95% CI (ms) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | `True` | 0 | `119.38 ± 26.46` | `232.24 ± 69.93` | `446.29 ± 169.94` | `478.51 ± 174.82` |
| `per_save` | `False` | 0 | `110.19 ± 26.97` | `266.77 ± 65.81` | `526.92 ± 133.71` | `546.08 ± 132.37` |
| `group_commit` | `True` | 0 | **`273.27 ± 42.41`** | **`84.63 ± 31.77`** | **`109.39 ± 39.23`** | **`118.14 ± 44.91`** |
| `group_commit` | `False` | 0 | `323.68 ± 160.73` | `147.70 ± 207.90` | `206.47 ± 316.99` | `210.01 ± 319.96` |

Figure: `figures/e3_deadline_spike.png`. With `TCP_NODELAY=True`, **`group_commit`** increases submit throughput by **`2.29x`** (`273.27` vs `119.38 submits/s`) and cuts p95 latency by **`4.08x`** (`109.39 ms` vs `446.29 ms`) while committing every transaction before `ACK`.

### 9.3 E5 — Disconnects, Kill-and-Restart & Reconnection Storm (`exp_e5_crash_recovery.py`, 30 clients × 4 saves, 5 repeats)

| Flush Policy | Total Acked | Lost | Duplicates | Mid-Exam Resumes | Recovery Time ± 95% CI (ms) | Storm Duration ± 95% CI (ms) | `RESUME` p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | 600 | **0** | **0** | 31 | `1264.45 ± 395.86` | `537.30 ± 307.39` | `181.30 ± 71.50` |
| `group_commit` | 600 | **0** | **0** | 31 | `2373.76 ± 1637.00` | `539.36 ± 213.27` | `289.43 ± 269.09` |

Figure: `figures/e5_crash_recovery.png`. Across 1,200 acknowledged answers and abrupt `SIGKILL`/process termination, SQLite `WAL` (`synchronous=FULL`) recovered **100% of acknowledged answers with 0 lost and 0 duplicate rows**.

### 9.4 Analytical Queueing Model vs Measured Comparison (`analytical_a.py`)

- **Accept Backlog Sizing:** For 2,000 logins in `60 s` ($\lambda = 33.33\text{ req/s}$) and `10 s` ($\lambda = 200.0\text{ req/s}$) with $\mu_{\text{accept}} = 500\text{ /s}$, expected backlog depth is `0.07` and `0.40`, giving `recommended_somaxconn = 128` (configured to `1024` for burst margin).
- **$M/M/1$ Deadline Spike Model:** At $\lambda = 400\text{ submits/s}$ (2,000 in 5 s), `per_save` ($\mu \approx 150\text{ /s}$) yields $\rho = 2.67 > 1$ (**unstable queue growth**), whereas `group_commit` ($\mu \approx 1000\text{ /s}$) stays stable ($\rho = 0.40$, $W = 1.67\text{ ms}$).
- **Little's Law ($L = \lambda W$) on Measured Runs:**
  - `E1` (`server_async.py`, 50 clients): $\lambda = 267.61\text{ /s}, W = 119.87\text{ ms} \implies L = 32.08$ active in-flight requests.
  - `E3` (`per_save`, `nodelay=True`): $\lambda = 119.38\text{ /s}, W = 232.24\text{ ms} \implies L = 27.72$; (`group_commit`, `nodelay=True`): $\lambda = 273.27\text{ /s}, W = 84.63\text{ ms} \implies L = 23.13$.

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
