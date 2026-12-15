# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Course:** CSC340 Computer Networks — Assignment 3  
**Authors:** Member A (`areeshabadar-29`, Server & Correctness) and Member B (`Aleesha-786`, Network, Load & Analysis)  
**Environment:** Docker Compose on Linux/WSL2 + Python 3.12/3.13 (`threading` + `asyncio` + SQLite WAL)  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Introduction, Problem Analysis & Targets *(Shared)*

### 1.1 Problem Context
During a synchronous university mid-term examination, **2,000 students** connect concurrently to a single exam server over heterogeneous campus LAN, residential broadband, and mobile cellular links. The server must survive five distinct operational and adversarial stresses:
1. **Start-of-exam login burst:** 2,000 students authenticating and downloading the exam paper inside a `10 s–60 s` arrival window.
2. **Steady-state auto-save and heartbeat traffic:** periodic `SAVE` requests (~every `30 s` with jitter, `200 B–2 KB` payloads) interleaved with `HEARTBEAT` probes (`15 s`).
3. **Flaky links, disconnects, and crash recovery:** ~`5%` random disconnects requiring seamless `RESUME` without losing state, plus abrupt server process termination (`SIGKILL`).
4. **Deadline submission spike:** 2,000 final `SUBMIT` requests arriving within a `5 s` window at exam close.
5. **Hostile or accidental overload:** `SYN` floods, Slowloris partial-header clients, and retry storms, complicated by campus computer labs sharing one NAT public IP.

**Hard Correctness Invariant:** *No acknowledged answer may ever be lost or duplicated, even after an abrupt server crash and restart.*

### 1.2 Quantitative Performance & Correctness Targets
| Metric | Proposal Target | Achieved Architecture Mechanism |
| :--- | :--- | :--- |
| Login latency (`2,000` in `60 s`) | `p95 < 2 s` | `asyncio` event loop (`V3`), loose NAT pre-login cap, `backlog=1024` |
| Connection failure rate in burst | `< 0.5%` after retries | Client exponential backoff with full jitter + `BUSY` `retry_after_ms` |
| Steady-state `SAVE` round-trip | `p99 < 1 s` | `TCP_NODELAY=1`, dedicated SQLite WAL writer thread |
| Deadline spike (`2,000` in `5 s`) | All ACKed `< 10 s`, 0 lost | `group_commit` (`5 ms` batching, `SAVEPOINT` isolation) |
| Lost acknowledged answers | **Zero (`0`)** | SQLite `WAL` + `synchronous=FULL` committed *before* sending `ACK` |
| Fairness across comparable paths | Jain's index `>= 0.9` | Non-blocking `asyncio` dispatch + per-session rate limiting |
| Resource budget at `2,000` clients | Documented CPU, RAM, FDs | `ulimit -n 65535`, single persistent socket per student (`~0` server `TIME_WAIT`) |

---

## 2. Transport-Layer Background & RFC References *(Member B)*

1. **TCP Connection Lifecycle, Backlog & `TIME_WAIT` (RFC 9293):**  
   RFC 9293 (superseding RFC 793) standardizes the TCP three-way handshake (`SYN` → `SYN-ACK` → `ACK`), dual SYN (`SYN_RECV`) and completed accept (`ESTABLISHED`) queues on listening sockets, and the `2MSL` `TIME_WAIT` state entered by whichever endpoint initiates the active `FIN` close (`Section 3.5`). Retaining `TIME_WAIT` for `2MSL` (`60 s` hardcoded `TCP_TIMEWAIT_LEN` in Linux) prevents delayed duplicate segments from being accepted by a new socket reusing the 4-tuple and guarantees retransmission of the final `ACK` of `FIN`. Critically, Linux `net.ipv4.tcp_fin_timeout` governs `FIN-WAIT-2`, **not** `TIME_WAIT`.
2. **Delayed ACK & TCP Keep-Alive Requirements (RFC 1122):**  
   RFC 1122 (`Section 4.2.3.2`) allows Delayed ACKs (up to `500 ms`, typically `40–200 ms` in Linux/Windows) to piggyback ACKs onto reverse traffic. Paired with Nagle's algorithm (`Section 4.2.3.4`), small request/response writes stall for a Delayed-ACK timer unless `TCP_NODELAY` is enabled. RFC 1122 (`Section 4.2.3.6`) also defines TCP keep-alive as an optional probe mechanism defaulting to at least 2 hours (`7200 s` idle), making tuned keep-alive (`60 s + 10 s × 5 = 110 s`) plus application heartbeats (`15 s`, `read_timeout = 45 s`) necessary for timely dead-peer detection.
3. **Retransmission Timer & Exponential Backoff (RFC 6298):**  
   RFC 6298 defines `SRTT`, `RTTVAR`, and `RTO = max(1 s, SRTT + 4 * RTTVAR)` with exponential backoff (`1 s`, `2 s`, `4 s`, `8 s`, ...) on consecutive timeouts. When an initial `SYN` is dropped in the network or at a full SYN queue, client setup latency jumps along cumulative `1 s`, `3 s`, `7 s`, `15 s` steps.
4. **TCP Congestion Control (RFC 5681):**  
   RFC 5681 specifies Slow Start (`cwnd` growth), Congestion Avoidance, Fast Retransmit (3 duplicate ACKs), and Fast Recovery. On lossy wireless links (`2%` random drop), loss-based congestion control cuts `cwnd` even when drops are non-congestive, raising tail latency for mobile students relative to campus LAN students.
5. **TCP SYN Flooding & SYN Cookies (RFC 4987):**  
   RFC 4987 analyzes how forged `SYN` floods exhaust the server's `SYN_RECV` backlog. Enabling **SYN cookies** (`net.ipv4.tcp_syncookies=1`) encodes state cryptographically into the `SYN-ACK` Initial Sequence Number (`ISN`) without allocating `SYN_RECV` state until the client's `ACK` returns, protecting legitimate users behind NAT during floods.

---

## 3. Stakeholder-Requirement Matrix & Conflict Resolution *(Member A)*

All architectural trade-offs follow a strict priority order:  
**Durability & Integrity > Availability for Legitimate Users (including NAT) > Security > Latency > Cost.**

| Stakeholder | Key Requirement | Design Conflict | Resolution in Implementation |
| :--- | :--- | :--- | :--- |
| **Students** | Fast login, zero lost answers, tolerate flaky links | Strict timeouts & per-IP limits can disconnect honest mobile/NAT users | Generous authenticated `read_timeout_s=45s`, `RESUME` with token returning `saved_questions`, client retries with exponential backoff + jitter. |
| **Exam Cell** | Integrity, authoritative timer, reliable final `SUBMIT` | Durable disk syncs (`fsync`) add latency under spikes | `ACK` is sent only *after* SQLite `WAL` `COMMIT` completes (`synchronous=FULL`). `group_commit` (`5 ms`) reduces fsync cost without trading durability. |
| **IT Security** | Resist SYN floods, slowloris, request abuse | Tight per-IP caps penalize campus labs behind NAT | Loose `max_prelogin_per_ip=600` & `login_rate_per_ip=200/s` before login; strict 1-conn-per-token & `session_rate_per_s=20/s` post-login; `prelogin_timeout_s=5s`. |
| **Network Admins** | Uplink not saturated, fair sharing | Extra sockets and oversized buffers raise queueing delay | One persistent socket per student; client closes first after `SUBMIT` (`TIME_WAIT` off server); `TCP_NODELAY=1`; moderate buffers. |
| **Management** | Low cost, modest single-VM hardware | Over-provisioning hides inefficiencies | Single-process `asyncio` server (`V3`) measured for smallest RAM/CPU/FD footprint meeting targets. |
| **Helpdesk** | Predictable failures, clear diagnostics | Complex kernel/app tuning is hard to explain | Explicit error codes (`BUSY`, `EXPIRED`, `BAD_SEQ`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED`) and structured CSV logs (`metrics.py`). |

---

## 4. System Architecture, Wire Protocol & Correctness Design *(Member A)*

### 4.1 Repository & Module Ownership
| Module / Directory | Owner | Role |
| :--- | :---: | :--- |
| `protocol.py`, `docs/protocol_spec.md` | A | 4-byte `!I` length-prefixed JSON framing (`recv_exact`, `send_all`, `async_read_frame`, `async_write_frame`), validation |
| `store.py` | A | SQLite `WAL` (`synchronous=FULL`) dedicated writer thread, `per_save` and `group_commit` (`SAVEPOINT`) |
| `session.py` | A | Token issuance, authoritative `expires_at` timer, idempotent `SAVE` & `SUBMIT`, `RESUME` recovery map |
| `limits.py` | A | Global cap, NAT-friendly pre-login IP cap, 1-conn-per-token binding, token-bucket rate limits, `TCP_NODELAY`/`SO_KEEPALIVE` |
| `metrics.py` | A | Thread-safe counters, latency percentiles, structured CSV logging |
| `server_common.py`, `server_threaded.py` (`V1`), `server_pool.py` (`V2`), `server_async.py` (`V3`) | A | Shared request dispatcher + 3 concurrency models + `Dockerfile.server` |
| `tests/test_*.py` | A & B | 25 `pytest` tests (19 Member A unit/concurrency/kill-recovery + 6 Member B load/analytical/compose) |
| `labnet/` | B | Isolated Docker Compose (`internal: true`), `router` (`tc` + `iptables` DNAT/SNAT), client/attacker containers |
| `loadgen/` | B | Seeded `asyncio` 2,000-client behavior simulator (`behaviors.py`, `client.py`, `runner.py`) |
| `experiments/` | A & B | `run_e1_e3_local.py`, `exp_e5_crash_recovery.py`, `verify_e7_defense.py`, `exp_e2..e8`, `capture.py`, `process_results.py`, `analytical_a.py`, `analytical_b.py` |

### 4.2 Wire Framing & Protocol Messages
Every frame carries a **4-byte big-endian unsigned integer (`!I`) length prefix** followed by UTF-8 JSON (max `65536` bytes):

- **Client → Server:** `LOGIN` (`student_id`, `exam_id`), `GET_PAPER` (`token`), `SAVE` (`token`, `question_id`, `answer`), `HEARTBEAT` (`token`), `SUBMIT` (`token`), `RESUME` (`token`).
- **Server → Client:** `ACK` (`ok`, `request_type`, `seq`, `status`, `duplicate`, `remaining_s`, `server_ts`, `token`/`saved_questions`), `PAPER` (`questions`, `remaining_s`), `ERROR` (`error_code`, `message`, `seq`, `remaining_s`, `retry_after_ms`).
- **Error Codes:** `BUSY`, `EXPIRED`, `BAD_SEQ`, `BAD_REQUEST`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED`, `INTERNAL_ERROR`.

### 4.3 Session State Machine & Protocol Sequences

```mermaid
stateDiagram-v2
    [*] --> Unauthenticated: TCP Connect
    Unauthenticated --> Active: LOGIN (new or existing active session)
    Active --> Active: GET_PAPER / SAVE / HEARTBEAT / RESUME
    Active --> Submitted: SUBMIT (durable commit)
    Submitted --> Submitted: SUBMIT (idempotent replay returns original ACK)
    Active --> Expired: Server clock >= expires_at
    Submitted --> [*]
    Expired --> [*]
```

```mermaid
sequenceDiagram
    participant C as Client
    participant S as Exam Server (V3)
    participant DB as SQLite WAL Writer

    C->>S: LOGIN(seq=1, student_id, exam_id)
    S->>DB: Create/Load session (authoritative expires_at)
    DB-->>S: COMMIT complete
    S-->>C: ACK(seq=1, token, remaining_s, status=ACTIVE)

    C->>S: SAVE(seq=2, token, Q1, "B")
    S->>DB: BEGIN IMMEDIATE + SAVEPOINT; INSERT answer + ack; COMMIT
    Note over S,DB: ACK is NEVER sent before SQLite COMMIT succeeds
    DB-->>S: fsync / group commit complete
    S-->>C: ACK(seq=2, duplicate=false, remaining_s)

    Note over S: Abrupt SIGKILL crash & restart
    C->>S: RESUME(seq=3, token)
    S->>DB: Query session & latest_answers
    DB-->>S: {Q1: seq 2}
    S-->>C: ACK(seq=3, saved_questions={Q1}, remaining_s)

    C->>S: SUBMIT(seq=4, token)
    S->>DB: Mark SUBMITTED + store submit_ack_json; COMMIT
    S-->>C: ACK(seq=4, status=SUBMITTED)
    C->>S: FIN (Client initiates close -> TIME_WAIT on client)
```

---

## 5. Experimental Setup, Network Topology & Client Behavior Model *(Member B)*

### 5.1 Isolated Docker Topology & `tc` Path Profiles (`labnet/`)
- **Topology (`labnet/docker-compose.yml`):** Five isolated `internal: true` Docker bridges (`server_net` `172.28.10.0/24`, `lab_net` `172.28.20.0/24`, `hostel_net` `172.28.30.0/24`, `mobile_net` `172.28.40.0/24`, `attack_net` `172.28.50.0/24`) interconnected via `exam-router` (`NET_ADMIN`, `ip_forward=1`) with CPU pinning (`--cpuset-cpus`) and `ulimit -n 65535`.
- **Docker Engine 29 Intra-Subnet NAT Routing (`labnet/router_entrypoint.sh`):** Because Docker Engine 29 `internal: true` bridges enforce `DOCKER-INTERNAL` isolation per subnet, `exam-router` DNATs each subnet's router IP (`172.28.{20,30,40,50}.2`) to `exam-server` (`172.28.10.10`) and SNATs `clients-lab` behind one shared NAT IP (`172.28.10.2`), while `hostel`, `mobile`, and `attacker` map to `172.28.10.{3,4,5}`.
- **Path Profiles (`labnet/apply_profiles.sh`):**

| Group | Population Share | Rate (`tc tbf`) | One-Way Delay & Jitter (`tc netem`) | Loss (`tc netem`) | Live Docker Ping RTT (`ttl=63`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `clients-lab` (behind NAT) | 50% | `100 Mbps` | `2 ms` | `0%` | `5.46 ms` avg (`0%` loss) |
| `clients-hostel` | 30% | `10 Mbps` | `15 ms` | `0.1%` | `37.93 ms` avg (`0%` loss) |
| `clients-mobile` | 20% | `2 Mbps` | `60 ms ± 20 ms` (normal) | `2%` | `153.99 ms` avg (`85.4–255.1 ms`, `0%` loss) |

### 5.2 Realistic Client Behavior Model (`loadgen/`) & Methodology
- **Arrivals & Traffic:** Seeded uniform or Poisson login bursts (`10 s` / `60 s`), `GET_PAPER`, jittered periodic `SAVE` (`200 B–2 KB` answers), `HEARTBEAT` (`15 s`), `5%` random disconnects followed by exponential backoff with full jitter (`compute_backoff_s`) + `RESUME`, idempotent retries reusing identical `seq`, `2%` slow clients, and `5 s` deadline `SUBMIT` spikes.
- **Statistical Method:** At least `5` seeded repeats per configuration (`df = 4`, $t_{0.975,4} = 2.7764$), reporting mean ± 95% Student-$t$ CI, `p95`/`p99` latencies, Jain's fairness index ($J = (\sum x_i)^2 / (n \sum x_i^2)$), and logging runtime metadata to `SETTINGS.md` (`experiments/record_settings.py`).
- **Emulation vs. Real Exam Day:** Synthetic `tc netem` applies independent random packet drops and Gaussian jitter on local Docker virtual bridges rather than correlated Wi-Fi fading bursts, stateful campus firewall NAT expiry timers, browser UI countdown synchronization, or physical NIC interrupt coalescing across independent servers.

---

## 6. Network & Transport Results (`E2`, `E4`, `E6`, `E7`, `E8`) *(Member B)*

> **Data Provenance:** 5-repeat CI tables below are measured on the Windows host (`--local` loopback mode, stored in `data/raw/*_summary.json`). In addition, a live 100-client Docker `labnet` exam run (`50` lab, `30` hostel, `20` mobile) was executed end-to-end across all 6 containers.

### 6.1 `E2` — Start Burst (`exp_e2_start_burst.py`, 80 clients, 5 repeats)
| Config | Completed | Error Rate | Setup Mean ± 95% CI (ms) | Setup p95 ± 95% CI (ms) | Login Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `W=1s, backlog=8` | 80 / 80 | `0.0` | `3.10 ± 1.06` | `6.66 ± 3.50` | `20.45 ± 8.00` |
| `W=1s, backlog=64` | 80 / 80 | `0.0` | `3.20 ± 0.99` | `6.21 ± 1.92` | `20.60 ± 6.70` |
| `W=3s, backlog=8` | 80 / 80 | `0.0` | `2.65 ± 0.25` | `4.89 ± 0.96` | `15.68 ± 4.40` |
| `W=3s, backlog=64` | 80 / 80 | `0.0` | `2.68 ± 0.85` | `4.48 ± 1.60` | `13.41 ± 1.97` |

![E2 Start Burst](../figures/e2_start_burst.png)

### 6.2 `E4` — `TIME_WAIT` & Port Exhaustion (`exp_e4_time_wait.py`, 30 clients × 8 saves, 5 repeats)
| Mode & Close Order | Handshakes | Connection Rate (/s) | Peak `TIME_WAIT` ± 95% CI | Latency Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: |
| `persistent_client_close` | 30 | `10.46 ± 1.58` | **`12.4 ± 7.06`** | `216.43 ± 44.53` |
| `per_request_client_close` | 330 | `126.13 ± 14.72` | **`286.0 ± 45.48`** | `187.87 ± 30.13` |
| `per_request_server_close` | 330 | `119.23 ± 10.40` | **`297.8 ± 38.77`** | `204.20 ± 17.24` |

![E4 TIME_WAIT](../figures/e4_time_wait.png)

### 6.3 `E6` — Heterogeneous Clients & Dead-Peer Detection (`exp_e6_heterogeneous.py`, 60 clients, 5 repeats)
- **Per-group p95 latency (with emulated RTTs):** `lab = 329.16 ± 43.25 ms`, `hostel = 359.79 ± 48.51 ms`, `mobile = 443.66 ± 51.37 ms`.
- **Fairness:** `Jain's index (clients) = 0.9981 ± 0.0004`, `Jain's index (groups) = 0.8838 ± 0.0087`.
- **Silent Half-Open Peer Detection:** Measured drop time with `--read-timeout 1.5` = **`1.503 s`**.

![E6 Heterogeneous](../figures/e6_heterogeneous.png)

### 6.4 `E8` — TCP Tuning (`exp_e8_tcp_tuning.py`, 40 clients × 4 saves, 5 repeats)
| Tuning Config | Goodput ± 95% CI (req/s) | p95 Latency ± 95% CI (ms) | `GET_PAPER` Mean ± 95% CI (ms) | Jain's Index |
| :--- | :---: | :---: | :---: | :---: |
| `nodelay_on_default_buf` | **`123.02 ± 13.07`** | **`464.27 ± 254.20`** | `99.84 ± 57.77` | `1.000` |
| `nodelay_off_nagle` | `121.87 ± 14.29` | `564.14 ± 324.52` | `72.66 ± 29.28` | `1.000` |
| `nodelay_on_buf_16k` | `119.27 ± 11.14` | `483.28 ± 160.83` | `111.22 ± 41.97` | `1.000` |
| `nodelay_on_buf_256k` | `92.43 ± 13.40` | `813.17 ± 372.76` | `181.28 ± 47.61` | `1.000` |

![E8 TCP Tuning](../figures/e8_tcp_tuning.png)

### 6.5 Live 100-Client Docker `labnet` Integration Run & 8 Transport Evidence Items
Executing `loadgen.runner` inside the live 6-container Docker `tc` + NAT network against `exam-server` (`server_async.py --flush-policy group_commit`) yielded:
- `clients-lab` (`50` clients via NAT `172.28.10.2`): `49/50` submitted (`456` ok records, `5` reconnects; `1` slowloris-rate client timed out at `prelogin_timeout_s`; `60` SNAT sessions counted on `router`).
- `clients-hostel` (`30` clients via `172.28.10.3`): `29/30` submitted (`270` ok records, `2` reconnects; `37` SNAT sessions).
- `clients-mobile` (`20` clients via `172.28.10.4`, `2%` loss + jitter): **`20/20` submitted** (`184` ok records, `0` errors, `2` reconnects; `23` SNAT sessions).
- **Server `ss -s` post-run:** `TCP: 17 (estab 0, closed 15, orphaned 0, timewait 0)` — confirming zero `TIME_WAIT` buildup on the server.

| # | Transport Item | Evidence Captured (`docs/tcp_evidence_b.md` & Docker) | Key Finding |
| :---: | :--- | :--- | :--- |
| 1 | Listen backlog & accept queue | `nstat ListenOverflows/ListenDrops`, `ss -ltn`, E2 | `--backlog 1024` + `somaxconn=1024` prevents queue drops in bursts. |
| 2 | SYN queue & retransmission | `ss -s`, `tcpdump`, `analytical_b.py` | SYN loss triggers RFC 6298 `1, 3, 7, 15 s` backoff (`mobile p99 = 1120 ms`). |
| 3 | `TIME_WAIT` & `tcp_fin_timeout` | `ss -s` (`timewait 0` on server), E4 (`12.4` vs `297.8`) | Active closer holds `TIME_WAIT` for `60 s`; `tcp_fin_timeout` affects `FIN-WAIT-2` only. |
| 4 | Keep-alive vs heartbeat | `ss -o`, `measure_half_open_detection` (`1.503 s`) | App heartbeat (`45 s` cutoff) catches dead links `2.4x` faster than tuned keep-alive (`110 s`). |
| 5 | Nagle & Delayed ACK | `TCP_NODELAY=1` vs `0` (`E8`: `464 ms` vs `564 ms` p95) | `TCP_NODELAY=1` prevents Nagle + Delayed-ACK multi-frame stalls. |
| 6 | Socket buffers & flow control | `ss -tm`, `E8` (`16 KiB` vs `256 KiB`) | `256 KiB` buffers hurt goodput (`92.4` vs `123.0 req/s`) and inflate latency. |
| 7 | Congestion control & loss | `ss -ti`, `E6` (`mobile 443.7 ms` vs `lab 329.2 ms`) | `2%` `tc netem` loss drives `cwnd` cuts and tail latency while keeping `J = 0.9981`. |
| 8 | Connection reuse | `E4` (`30` vs `330` handshakes) | Persistent sockets cut handshakes by `11x` and `TIME_WAIT` by `>23x`. |

---

## 7. Analytical Models & Measurement Comparison *(Member A & Member B)*

| Analytical Model | Formula / Assumptions | Predicted Value | Measured Comparison & Gap Explanation |
| :--- | :--- | :--- | :--- |
| **Accept Backlog (A)** | 2,000 logins in `10 s` ($\lambda=200\text{ /s}$), $\mu_{\text{accept}}=500\text{ /s}$ | Backlog depth `0.40`, `somaxconn >= 128` | `backlog=1024`, `somaxconn=1024` produced `0` errors in E2. |
| **$M/M/1$ Spike (A)** | $\lambda=400\text{ /s}$ (`per_save` $\mu=150$ vs `group` $\mu=1000$) | `per_save` $\rho=2.67$ (unstable); `group` $\rho=0.40$ | E3 confirms `group_commit` achieves `2.29x` higher submit throughput (`273.3` vs `119.4 /s`). |
| **Little's Law (A)** | $L = \lambda W$ | Active in-flight concurrency | `E1` (`V3, n=50`): `267.61 * 0.1199 = 32.08`; `E3` (`group_commit`): `273.27 * 0.0846 = 23.13`. |
| **`TIME_WAIT` Limit (B)** | $N_{TW} = \lambda_{\text{close}} \times 60\text{ s}$, `28,232` ports | Max `470.53 conn/s`; `500/s -> 30,000` (exhaustion) | E4 burst (`126.1/s` for `2.6 s`) peaked at `286.0` because $t_{\text{run}} \ll 60\text{ s}$. |
| **SYN Loss Delay (B)** | $E[T_{\text{setup}}]$ with `1, 3, 7, 15, 31, 63 s` RTO | `mobile` (`120 ms` RTT, `2%` loss): `140.83 ms`, `p99=1120 ms` | Local `0%` loss setup measured `2.65–3.20 ms` due to `asyncio` loop + socket allocation. |
| **Dead-Peer Time (B)** | App `3 × 15s` vs `keepalive` (`60+10×5`) vs default | `45.0 s` vs `110.0 s` vs `7875.0 s` | Measured silent peer drop with `--read-timeout 1.5` = `1.503 s`; 2% mobile false-drop = `6.21e-5`. |

---

## 8. Security, Hardening & Overload Protection (`E7`) *(Member A & Member B)*

Implemented in `limits.py` and verified by `experiments/verify_e7_defense.py` (Member A) and `experiments/exp_e7_security.py` (Member B):
1. **NAT-Friendly Pre-Login Caps:** `max_connections=2500`, `max_prelogin_per_ip=600`, token-bucket `login_rate_per_ip=200/s` (burst `400`).
2. **Post-Login Session Isolation:** `bind_session` releases the pre-login IP slot on authentication and enforces **1 active connection per `session_token`** (closing superseded half-open sockets on `RESUME`), plus per-session token-bucket rate limiting (`session_rate_per_s=20/s`, returning `RATE_LIMITED`).
3. **Slow-Client Reclamation & SYN Cookies:** `prelogin_timeout_s=5.0s` closes partial-header Slowloris sockets, `max_in_flight=512` returns `BUSY` with jittered `retry_after_ms`, and `net.ipv4.tcp_syncookies=1` protects the SYN queue under flood.

### `E7` NAT Lockout vs. Defended Results (`exp_e7_security.py`, 30 legit NAT + 12 slowloris, 5 repeats)
| Scenario | Legit Success (%) | Request Error Rate | Legit p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: |
| `baseline_no_attack` | `100.0 ± 0.0` | `0.0` | `171.56 ± 45.04` |
| `nat_friendly_defended` (`prelogin_cap=600, timeout=0.5s`) | **`100.0 ± 0.0`** | **`0.0`** | `449.77 ± 767.12` |
| `strict_ip_nat_lockout` (`prelogin_cap=5, timeout=8.0s`) | `96.67 ± 5.07` | **`0.3909 ± 0.0236`** | `81.69 ± 20.65` |

![E7 Security](../figures/e7_security.png)

---

## 9. Concurrency, Durability & Crash Recovery (`E1`, `E3`, `E5`) *(Member A)*

### 9.1 `E1` — Concurrency Model Comparison (`run_e1_e3_local.py`, 5 repeats, 95% t-CI)
| Model | Clients | Errors | Throughput ± 95% CI (req/s) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) | Peak RSS (MB) | Peak Handles | CPU Time (s) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` | 20 | 0 | `179.88 ± 16.21` | `199.39 ± 85.41` | `251.33 ± 85.40` | `29.78` | `225.6` | `0.4344` |
| `V2 Pool` (`pool=32`) | 20 | 0 | `213.74 ± 94.54` | `254.30 ± 232.99` | `289.41 ± 241.77` | `30.44` | `275.6` | `0.3938` |
| `V3 Asyncio` | 20 | 0 | `220.83 ± 67.77` | `236.58 ± 108.88` | `282.41 ± 119.96` | `31.37` | `241.8` | `0.3094` |
| `V1 Threaded` | 50 | 0 | `193.01 ± 147.09` | `519.31 ± 422.63` | `581.60 ± 456.48` | `34.29` | `319.6` | `0.6093` |
| `V2 Pool` (`pool=32`) | 50 | 0 | `142.48 ± 27.86` | `1054.94 ± 269.48` | `1114.28 ± 239.66` | `32.58` | `355.6` | `0.7531` |
| `V3 Asyncio` | 50 | 0 | **`267.61 ± 69.86`** | **`261.58 ± 42.51`** | **`312.48 ± 47.93`** | `39.46` | `486.2` | `0.9062` |

At 50 clients, `V2 Pool` (`pool_size=32`) exhibits **head-of-line queuing** (`1054.94 ms` p95), `V1` suffers thread scheduling/GIL jitter, and **`V3 Asyncio`** achieves the highest throughput and lowest tail latency.

![E1 Concurrency](../figures/e1_concurrency.png)

### 9.2 `E3` — Deadline Submit Spike (`run_e1_e3_local.py`, 80 submits, 5 repeats)
| Flush Policy | `TCP_NODELAY` | Errors | Throughput ± 95% CI (submits/s) | Mean ± 95% CI (ms) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | `True` | 0 | `119.38 ± 26.46` | `232.24 ± 69.93` | `446.29 ± 169.94` | `478.51 ± 174.82` |
| `per_save` | `False` | 0 | `110.19 ± 26.97` | `266.77 ± 65.81` | `526.92 ± 133.71` | `546.08 ± 132.37` |
| `group_commit` | `True` | 0 | **`273.27 ± 42.41`** | **`84.63 ± 31.77`** | **`109.39 ± 39.23`** | **`118.14 ± 44.91`** |
| `group_commit` | `False` | 0 | `323.68 ± 160.73` | `147.70 ± 207.90` | `206.47 ± 316.99` | `210.01 ± 319.96` |

![E3 Deadline Spike](../figures/e3_deadline_spike.png)

### 9.3 `E5` — Disconnects, Kill-and-Restart & Reconnection Storm (`exp_e5_crash_recovery.py`, 5 repeats)
| Flush Policy | Total Acked | Lost | Duplicates | Mid-Exam Resumes | Recovery Time ± 95% CI (ms) | Storm Duration ± 95% CI (ms) | `RESUME` p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | 600 | **0** | **0** | 31 | `1264.45 ± 395.86` | `537.30 ± 307.39` | `181.30 ± 71.50` |
| `group_commit` | 600 | **0** | **0** | 31 | `2373.76 ± 1637.00` | `539.36 ± 213.27` | `289.43 ± 269.09` |

![E5 Crash Recovery](../figures/e5_crash_recovery.png)

---

## 10. Recommended Final Configuration & Capacity Calculations *(Shared)*

### 10.1 Recommended Production Server & Kernel Settings
```bash
python server_async.py \
  --host 0.0.0.0 --port 9000 --db /data/exam.db \
  --flush-policy group_commit --group-commit-ms 5 \
  --backlog 1024 --max-conns 2500 --max-prelogin-per-ip 600 \
  --max-in-flight 512 --prelogin-timeout 5.0 --read-timeout 45.0 \
  --keepalive-idle 60 --keepalive-interval 10 --keepalive-count 5
```

| Parameter | Recommended Value | Justification |
| :--- | :---: | :--- |
| `net.core.somaxconn` / `--backlog` | `1024` | Absorbs `2,000` logins in `10 s` (`200/s`) without `ListenOverflows`. |
| `net.ipv4.tcp_max_syn_backlog` | `2048` | Protects `SYN_RECV` queue during concurrent mobile/burst handshakes. |
| `net.ipv4.tcp_syncookies` | `1` | Preserves legitimate NAT-ed logins under SYN flood (`E7`, RFC 4987). |
| `ulimit -n` (`nofile`) | `65535` | Leaves >30× headroom above `2,006` server FDs. |
| `TCP_NODELAY` | `1` (enabled) | Eliminates Nagle + Delayed-ACK tail latency inflation (`E8`). |
| `--flush-policy` | `group_commit` (`5 ms`) | Zero lost answers (`E5`), `2.29x` higher submit spike throughput (`E3`). |

### 10.2 Capacity Calculations for 2,000 Concurrent Students
1. **File Descriptors:** `2,000` client sockets + `1` listening socket + `~5` SQLite WAL/log descriptors = **`2,006` FDs** (`3.1%` of `65,535`).
2. **Memory Footprint:** Measuring `V3 Asyncio` (`31.37 MB` RSS at 20 clients, `39.46 MB` RSS at 50 clients $\approx 270\text{ KB}$ marginal per client) plus SQLite WAL buffers extrapolates to **$\approx 550\text{–}650\text{ MB}$ RAM** at `2,000` connections—fitting comfortably on a single `2–4 GB` VM.
3. **Ephemeral Ports & `TIME_WAIT`:** Persistent connections with **client-first close** keep server `TIME_WAIT` at **`0`** (`ss -s` confirmed); even a `60 s` burst of `2,000` logins (`33.3/s`) uses only `1,998 / 28,232 = 7.1%` of client-side NAT ephemeral ports.
4. **Network Bandwidth:** Steady-state `2,000` students (`SAVE` every `30 s` @ `1 KB` + `HEARTBEAT` every `15 s` @ `100 B`) requires `~67 KB/s + 13 KB/s` $\approx \mathbf{0.64\text{ Mbps}}$, well below campus uplinks.

---

## 11. Conclusion, References & Combined Declaration *(Shared)*

Our hardened `asyncio` exam server (`V3`), backed by 4-byte length-prefixed JSON framing, SQLite `WAL` (`synchronous=FULL` + `5 ms` `group_commit`), idempotent `(token, question_id, client_seq)` tracking, client-first close, and NAT-aware connection limits, achieves **0 lost answers, 0 duplicate rows across crashes (`E5`), `100%` legitimate completion under Slowloris NAT pressure (`E7`), and `0.9981` client fairness across heterogeneous `tc` links (`E6`)**. All 25 automated tests (`pytest`) pass and the full 6-container Docker `labnet/` topology executes end-to-end.

### References
- **RFC 9293** — *Transmission Control Protocol (TCP)*, W. Eddy, Aug 2022.
- **RFC 1122** — *Requirements for Internet Hosts — Communication Layers*, R. Braden, Oct 1989.
- **RFC 6298** — *Computing TCP's Retransmission Timer*, V. Paxson et al., Jun 2011.
- **RFC 5681** — *TCP Congestion Control*, M. Allman et al., Sep 2009.
- **RFC 4987** — *TCP SYN Flooding Attacks and Common Mitigations*, W. Eddy, Aug 2007.

### Combined Declaration of Tools & AI Assistance
- **Tools & Libraries:** Python 3 (`socket`, `asyncio`, `sqlite3`, `threading`, `concurrent.futures`, `csv`, `json`, `struct`), `numpy`, `scipy`, `pandas`, `matplotlib`, `psutil`, `pytest`, Docker & Docker Compose, Linux `iproute2` (`tc`, `ss`, `nstat`), `iptables`, `iperf3`, `tcpdump`, `hping3`.
- **AI Assistance:** Both Member A (`areeshabadar-29`) and Member B (`Aleesha-786`) used AI coding assistance to scaffold and refine source modules, tests, Docker/experiment scripts, and report drafts. All code, tests (`25/25 pytest`), local 5-repeat benchmarks, and Docker live runs were reviewed, executed, and verified by the group members, and each member can explain both parts in the viva. Signed Contribution Statement & Ethics Undertaking are recorded in [D6_contribution_ethics.md](file:///c:/Users/HP/Documents/Home/sem4/cn/project/docs/D6_contribution_ethics.md).
