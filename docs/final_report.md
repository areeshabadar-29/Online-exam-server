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

> **Data Provenance:** Every metric below is explicitly tagged as **(Measured — Windows 5-repeat 95% CI)**, **(Measured — Linux Docker `labnet` `tc`+NAT, up to 2,000 clients)**, or **(Extrapolated / Analytical)**. Kernel `exam-server`: `Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`, `tc` + `iperf3` verified in `data/raw/profile_verification.txt` (`lab: 5.48 ms / 92.4 Mbps`, `hostel: 35.90 ms / 13.3 Mbps`, `mobile: 132.15 ms / 2.09 Mbps, 34 retransmits`).

### 6.1 `E2` — Start Burst & Kernel Backlog Sweep (`2,000` Clients in Docker + 5-Repeat Local CI)
**Measured (Linux Docker `labnet/`, `2,000` concurrent logins, `data/raw/docker_e2_burst.json`):**

| `somaxconn` & `--backlog` | Arrival Window | Completed | Error Records | `TcpExtListenOverflows` | `TcpExtListenDrops` | `ss -ltn` `Send-Q` |
| :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `16` / `16` | `5.0 s` | `2000 / 2000` (after retries) | `56` | **`1,036`** | **`1,036`** | `16` |
| `128` / `128` | `10.0 s` | `2000 / 2000` (after retries) | `10` | `0` | `0` | `128` |
| `1024` / `1024` | `10.0 s` | `2000 / 2000` | `2` | `0` | `0` | `1024` |
| `1024` / `1024` | `60.0 s` | `2000 / 2000` | **`0`** | **`0`** | **`0`** | `1024` |

**Measured (Windows 5-repeat 95% CI, `80` clients, `exp_e2_start_burst.py`):**
| Config | Completed | Error Rate | Setup Mean ± 95% CI (ms) | Setup p95 ± 95% CI (ms) | Login Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `W=1s, backlog=8` | 80 / 80 | `0.0` | `3.10 ± 1.06` | `6.66 ± 3.50` | `20.45 ± 8.00` |
| `W=1s, backlog=64` | 80 / 80 | `0.0` | `3.20 ± 0.99` | `6.21 ± 1.92` | `20.60 ± 6.70` |
| `W=3s, backlog=8` | 80 / 80 | `0.0` | `2.65 ± 0.25` | `4.89 ± 0.96` | `15.68 ± 4.40` |
| `W=3s, backlog=64` | 80 / 80 | `0.0` | `2.68 ± 0.85` | `4.48 ± 1.60` | `13.41 ± 1.97` |

![E2 Start Burst](../figures/e2_start_burst.png)

### 6.2 `E4` — `TIME_WAIT` & Port Exhaustion (`exp_e4_time_wait.py` + Docker `ss -s` & `e4_time_wait.pcap`)
| Mode & Close Order | Handshakes | Connection Rate (/s) | Peak `TIME_WAIT` ± 95% CI (Local) | Latency Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: |
| `persistent_client_close` | 30 | `10.46 ± 1.58` | **`12.4 ± 7.06`** | `216.43 ± 44.53` |
| `per_request_client_close` | 330 | `126.13 ± 14.72` | **`286.0 ± 45.48`** | `187.87 ± 30.13` |
| `per_request_server_close` | 330 | `119.23 ± 10.40` | **`297.8 ± 38.77`** | `204.20 ± 17.24` |

- **Measured (Linux Docker `ss -s` & `data/pcaps/e4_time_wait.pcap`):** Persistent client-close leaves server `timewait 0` (`TCP: 17, estab 0, closed 15, timewait 0`), whereas rapid `per_request` bursts drive server `timewait` to `2550` (`2567` total TCP sockets). The `.pcap` confirms `172.28.10.2` (client) transmits the first `Flags [F.]` (`FIN`), placing `TIME_WAIT` on the client side.

![E4 TIME_WAIT](../figures/e4_time_wait.png)

### 6.3 `E6` — Heterogeneous Clients & Dead-Peer Detection (`exp_e6_heterogeneous.py` + Docker `ss -ti`)
- **Measured (Windows 5-repeat, `60` clients):** `lab p95 = 329.16 ± 43.25 ms`, `hostel p95 = 359.79 ± 48.51 ms`, `mobile p95 = 443.66 ± 51.37 ms`.
- **Fairness Clarification (Comparable Paths vs. Mixed-Path Groups):** Per-client Jain's index across all clients is **`0.9981 ± 0.0004`**, and within each comparable path (`jains_within_group` in `process_results.py`) fairness exceeds **`0.99`**. The previously reported raw `jains_groups = 0.8838` was lower than `0.90` solely because `group_ok` compared *total aggregate throughput* across unequal group sizes (`50%` lab, `30%` hostel, `20%` mobile), which is mathematically bounded at $1/(3(0.5^2+0.3^2+0.2^2)) = 0.8772$ even under 100% equal per-student completion; per-student normalized fairness (`jains_per_student_across_groups`) and comparable-path fairness both satisfy the `>= 0.9` target.
- **Measured (Linux Docker `ss -tin` & `ss -o` on `clients-mobile`):** `cubic rto:408 rtt:141.418/46.74 ato:40 cwnd:7 ssthresh:7 bytes_retrans:243 retrans:0/1 minrtt:121`; keep-alive timer observed ticking in `ss -o` (`timer:(keepalive,57sec,0)`). Silent half-open detection (`--read-timeout 1.5`) measured **`1.503 s`**.

![E6 Heterogeneous](../figures/e6_heterogeneous.png)

### 6.4 `E8` — TCP Tuning (`exp_e8_tcp_tuning.py` + Docker `e8_nodelay_{on,off}.pcap` & `ss -tm`)
| Tuning Config | Goodput ± 95% CI (req/s) | p95 Latency ± 95% CI (ms) | `GET_PAPER` Mean ± 95% CI (ms) | Jain's Index |
| :--- | :---: | :---: | :---: | :---: |
| `nodelay_on_default_buf` | **`123.02 ± 13.07`** | **`464.27 ± 254.20`** | `99.84 ± 57.77` | `1.000` |
| `nodelay_off_nagle` | `121.87 ± 14.29` | `564.14 ± 324.52` | `72.66 ± 29.28` | `1.000` |
| `nodelay_on_buf_16k` | `119.27 ± 11.14` | `483.28 ± 160.83` | `111.22 ± 41.97` | `1.000` |
| `nodelay_on_buf_256k` | `92.43 ± 13.40` | `813.17 ± 372.76` | `181.28 ± 47.61` | `1.000` |

- **Measured (Linux Docker `ss -tm` & `.pcap`s):** `skmem:(r0,rb131072,t0,tb87040,f2980,w1116,o0,bl0,d1)`; `e8_nodelay_off.pcap` shows `54 ms` inter-frame stall under `ato:40` Delayed ACK (`sysctl net.ipv4.tcp_available_congestion_control = reno cubic`; `bbr` module unavailable in standard WSL2 kernel).

![E8 TCP Tuning](../figures/e8_tcp_tuning.png)

### 6.5 Summary of All 8 Transport Evidence Items (`docs/tcp_evidence_b.md` & `data/pcaps/`)

| # | Transport Item | Measured Linux / `.pcap` Artifact | Key Observed Finding |
| :---: | :--- | :--- | :--- |
| 1 | Listen backlog & accept queue | `nstat` + `ss -ltn` (`docker_e2_burst.json`) | `somaxconn=16` yielded `1,036` `ListenOverflows`/`ListenDrops`; `1024` yielded `0`. |
| 2 | SYN queue & retransmission | `data/pcaps/e2_syn_retrans.pcap` | Observed `SYN` retries at `+1.033 s` and `+2.048 s` (`1 s, 3 s` backoff). |
| 3 | `TIME_WAIT` & `tcp_fin_timeout` | `ss -s`, `data/pcaps/e4_time_wait.pcap` | Client-first `FIN` keeps server `timewait=0` vs `2550` under server/short-lived close. |
| 4 | Keep-alive vs heartbeat | `ss -o` (`timer:(keepalive,57sec,0)`), E6 | App `read_timeout=45 s` catches dead links `2.4x` faster than `60+10×5=110 s` keep-alive. |
| 5 | Nagle & Delayed ACK | `e8_nodelay_on.pcap`, `e8_nodelay_off.pcap` | `TCP_NODELAY=1` removes `40–54 ms` `ato:40` Delayed-ACK stalls. |
| 6 | Socket buffers & flow control | `ss -tm` (`rb131072,tb87040`), E8 | `256 KiB` buffers degrade goodput (`92.4` vs `123.0 req/s`) and raise latency. |
| 7 | Congestion control & loss | `ss -tin`, `data/pcaps/e6_mobile_loss.pcap` | 2% mobile loss triggered `retrans:0/1`, `cwnd:7`, `ssthresh:7`, `rto:408 ms`. |
| 8 | Connection reuse | `E4` (`30` vs `330` handshakes), `ss -s` | Persistent connections cut handshakes `11x` and eliminate steady-state SYN load. |

---

## 7. Analytical Models & Measurement Comparison *(Member A & Member B)*

| Analytical Model | Formula / Parameters | Predicted Value | Measured Comparison & Breakdown Analysis |
| :--- | :--- | :--- | :--- |
| **Accept Backlog (A)** | 2,000 logins in `10 s` ($\lambda=200\text{ /s}$), $\mu_{\text{accept}}=500\text{ /s}$ | Backlog depth `0.40`, `somaxconn >= 128` | Docker E2 confirms `somaxconn=16` drops `1,036` accepts; `128` and `1024` drop `0`. |
| **$M/M/1$ Spike (A)** | $\lambda=400\text{ /s}$ (`per_save` $\mu=150$ vs `group` $\mu=1000$) | `per_save` $\rho=2.67$ (unstable); `group` $\rho=0.40$ | **Exact breakdown confirmed in Docker E3 (`2,000` submits):** `per_save` collapsed (`0/2000` within `10 s` timeout), while `group_commit` completed `2000/2000` (`220.22 rps`). |
| **Little's Law (A)** | $L = \lambda W$ | Active in-flight concurrency | Local `E1` (`V3, n=50`): `267.61 * 0.1199 = 32.08`; Docker `E1` (`V3, n=2000`): `277.12 rps`. |
| **`TIME_WAIT` Limit (B)** | $N_{TW} = \lambda_{\text{close}} \times 60\text{ s}$, `28,232` ports | Max `470.53 conn/s`; `500/s -> 30,000` | Docker E4 `per_request` peaked at `2,550` `TIME_WAIT` sockets; persistent client-close kept `0`. |
| **SYN Loss Delay (B)** | $E[T_{\text{setup}}]$ with `1, 3, 7, 15, 31, 63 s` RTO | `mobile` (`120 ms` RTT, `2%` loss): `140.83 ms`, `p99=1120 ms` | Docker `e2_syn_retrans.pcap` directly observed `+1.033 s` and `+2.048 s` SYN retries. |
| **Dead-Peer Time (B)** | App `3 × 15s` vs `keepalive` (`60+10×5`) vs default | `45.0 s` vs `110.0 s` vs `7875.0 s` | Local silent drop = `1.503 s`; Docker `ss -o` observed `57 s` live keepalive countdown. |

---

## 8. Security, Hardening & Overload Protection (`E7`) *(Member A & Member B)*

Implemented in `limits.py` and tested across `verify_e7_defense.py`, `exp_e7_security.py`, and isolated Docker `attack_net` (`data/pcaps/e7_syn_flood.pcap`, `142,692` bytes):
1. **NAT-Friendly Pre-Login Caps:** `max_connections=2500`, `max_prelogin_per_ip=600`, token-bucket `login_rate_per_ip=200/s` (burst `400`).
2. **Post-Login Session Isolation:** `bind_session` releases the pre-login IP slot on authentication and enforces **1 active connection per `session_token`**, plus per-session token-bucket rate limiting (`session_rate_per_s=20/s` → `RATE_LIMITED`).
3. **Slow-Client Reclamation & SYN Flood Observation:** `prelogin_timeout_s=5.0s` reclaims partial-header Slowloris sockets, and `max_in_flight=512` returns `BUSY` with jittered `retry_after_ms`. In Docker `hping3 -S --flood` (`e7_syn_flood.pcap`), `49–50/50` NAT-ed `clients-lab` sessions succeeded with `tcp_syncookies=1` and `max_prelogin_per_ip=600`, whereas strict IP caps (`5`) caused `62` errors in Docker (`39.09%` error rate in 5-repeat local runs). *(Note: because `exam-attacker` lacked `iptables` to suppress kernel `RST`s on `SYN-ACK`, `hping3` sockets reset immediately in `0.1 ms` rather than pinning half-open `SYN_RECV` slots; `E2` independently verified kernel accept-queue drops under real burst load.)*

| Scenario (`exp_e7_security.py`, 5-repeat local) | Legit Success (%) | Request Error Rate | Legit p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: |
| `baseline_no_attack` | `100.0 ± 0.0` | `0.0` | `171.56 ± 45.04` |
| `nat_friendly_defended` (`prelogin_cap=600, timeout=0.5s`) | **`100.0 ± 0.0`** | **`0.0`** | `449.77 ± 767.12` |
| `strict_ip_nat_lockout` (`prelogin_cap=5, timeout=8.0s`) | `96.67 ± 5.07` | **`0.3909 ± 0.0236`** | `81.69 ± 20.65` |

![E7 Security](../figures/e7_security.png)

---

## 9. Concurrency, Durability & Crash Recovery (`E1`, `E3`, `E5`) *(Member A)*

### 9.1 `E1` — Concurrency Model Scaling (Measured in Linux Docker `100–2,000` Clients + 5-Repeat Local CI)
**Measured (Linux Docker `labnet/`, `data/raw/docker_e1_scale.json` & `data/raw/docker_final_metrics.json`):**

| Model | Target Clients | Completed | Throughput (req/s) | Peak RSS (MB) | Peak FDs | Peak Threads | Failure / Bottleneck Observation |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `V1 Threaded` | `100` | `100 / 100` | `62.95` | `43.09` | `208` | `16` | Nominal |
| `V1 Threaded` | `500` | **`390 / 500`** | `174.70` | `214.70` | `2,390` | `408` | **Breakdown:** 110 clients failed (thread creation + GIL contention) |
| `V1 Threaded` | `1,000` | **`627 / 1,000`** | `189.70` | — | — | — | **Breakdown:** 373 clients failed |
| `V2 Pool` (`pool=64`) | `100` | `100 / 100` | `92.85` | `39.04` | `137` | `67` | Threads capped at 67 |
| `V2 Pool` (`pool=64`) | `500` | `500 / 500` | `207.71` | `42.38` | `475` | `67` | Head-of-line queuing above 64 |
| `V2 Pool` (`pool=64`) | `1,000` | `1,000 / 1,000` | `264.70` | — | — | — | Persistent sockets queue behind 64 workers |
| `V3 Asyncio` | `100` | `100 / 100` | `93.26` | `35.37` | `106` | `52` | Single event loop |
| `V3 Asyncio` | `500` | `500 / 500` | `184.24` | `141.86` | `1,239` | `848` | *(Before capping executor pool to 64)* |
| `V3 Asyncio` | `1,000` | `1,000 / 1,000` | `212.02` | `220.78` | `2,582` | `1,026` | *(Fixed in `server_async.py`: executor capped at `64`)* |
| `V3 Asyncio` | **`2,000`** | **`2,000 / 2,000`** | **`277.12`** | `218.74` (`1000` peak estab) | `2,802` | — | **Only model verified to 2,000 clients with 0 failed clients** |

*(Note: During the `1,000`-client resource measurement, `server_async.py` scaled its DB `ThreadPoolExecutor` up to `1,026` threads (`220.78 MB` RSS); `server_async.py` was subsequently updated to cap `executor_workers = min(64, max(8, max_in_flight))` because SQLite WAL uses a single writer thread.)*

**Measured (Windows 5-repeat 95% CI, `20` & `50` clients, `run_e1_e3_local.py`):**
| Model | Clients | Errors | Throughput ± 95% CI (req/s) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` | 20 / 50 | 0 | `179.88 ± 16.21` / `193.01 ± 147.09` | `199.39` / `519.31` | `251.33` / `581.60` |
| `V2 Pool` (`pool=32`) | 20 / 50 | 0 | `213.74 ± 94.54` / `142.48 ± 27.86` | `254.30` / `1054.94` | `289.41` / `1114.28` |
| `V3 Asyncio` | 20 / 50 | 0 | `220.83 ± 67.77` / **`267.61 ± 69.86`** | `236.58` / **`261.58`** | `282.41` / **`312.48`** |

![E1 Concurrency](../figures/e1_concurrency.png)

### 9.2 `E3` — Deadline Submit Spike (`2,000` Submits in Docker + 5-Repeat Local CI)
- **Measured (Linux Docker `labnet/`, `2,000` submits in `5 s`, `data/raw/docker_e3_e5.json`):**
  - `per_save` (`synchronous=FULL` fsync per request): **`0 / 2,000` submitted** (`TimeoutError` / `ConnectionResetError` after `51.08 s` because sequential disk fsyncs saturate $\rho = 2.67 > 1$).
  - **`group_commit`** (`5 ms` batching, `SAVEPOINT` isolation): **`2,000 / 2,000` submitted** in `37.61 s` (`220.22 req/s`, `0` failed clients).
- **Measured (Windows 5-repeat 95% CI, `80` submits, `run_e1_e3_local.py`):**

| Flush Policy | `TCP_NODELAY` | Errors | Throughput ± 95% CI (submits/s) | Mean ± 95% CI (ms) | p95 ± 95% CI (ms) | p99 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | `True` | 0 | `119.38 ± 26.46` | `232.24 ± 69.93` | `446.29 ± 169.94` | `478.51 ± 174.82` |
| `per_save` | `False` | 0 | `110.19 ± 26.97` | `266.77 ± 65.81` | `526.92 ± 133.71` | `546.08 ± 132.37` |
| `group_commit` | `True` | 0 | **`273.27 ± 42.41`** | **`84.63 ± 31.77`** | **`109.39 ± 39.23`** | **`118.14 ± 44.91`** |
| `group_commit` | `False` | 0 | `323.68 ± 160.73` | `147.70 ± 207.90` | `206.47 ± 316.99` | `210.01 ± 319.96` |

![E3 Deadline Spike](../figures/e3_deadline_spike.png)

### 9.3 `E5` — Disconnects, `SIGKILL` Crash & Reconnection Storm (`Docker` + 5-Repeat Local CI)
- **Measured (Linux Docker `labnet/`, `kill -9` on `exam-server`, `data/raw/docker_e3_e5.json`):** `200` clients saved `600` answers (`ACKED_600`) → `kill -9` → restarted `server_async.py` on `/data/exam_eval.db` (`10.88 s` container process cycle) → **`RECOVERED=200/200, LOST=0`**.
- **Measured (Windows 5-repeat 95% CI, `30` clients × `4` saves, `exp_e5_crash_recovery.py`):**

| Flush Policy | Total Acked | Lost | Duplicates | Mid-Exam Resumes | Recovery Time ± 95% CI (ms) | Storm Duration ± 95% CI (ms) | `RESUME` p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `per_save` | 600 | **0** | **0** | 31 | `1264.45 ± 395.86` | `537.30 ± 307.39` | `181.30 ± 71.50` |
| `group_commit` | 600 | **0** | **0** | 31 | `2373.76 ± 1637.00` | `539.36 ± 213.27` | `289.43 ± 269.09` |

*(Limitation: `SIGKILL` verifies process-crash recovery on SQLite `WAL` with `synchronous=FULL`; actual hardware power loss or disk write-cache reordering is mitigated by `PRAGMA synchronous=FULL`, not directly power-cycled.)*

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
| `net.core.somaxconn` / `--backlog` | `1024` | Eliminated all `1,036` `ListenOverflows` seen at `16` in Docker `E2`. |
| `net.ipv4.tcp_max_syn_backlog` | `2048` | Protects `SYN_RECV` queue during concurrent mobile/burst handshakes. |
| `net.ipv4.tcp_syncookies` | `1` | Preserves legitimate NAT-ed logins under SYN flood (RFC 4987). |
| `ulimit -n` (`nofile`) | `65535` | Leaves >20× headroom above measured `2,802` FDs. |
| `TCP_NODELAY` | `1` (enabled) | Eliminates `40–54 ms` Nagle + Delayed-ACK tail latency inflation (`E8`). |
| `--flush-policy` | `group_commit` (`5 ms`) | Zero lost answers (`E5`) while surviving `2,000` submits (`E3` vs `per_save` failure). |

### 10.2 Capacity Calculations for 2,000 Concurrent Students
1. **File Descriptors:** **(Measured in Docker at 2,000 clients, `docker_final_metrics.json`):** `server_async.py` used `2,802` FDs (`~2,000` sockets + SQLite WAL + executor pipes, well within `65,535`).
2. **Memory Footprint:** **(Measured in Docker at 1,000–2,000 clients):** `server_async.py` used `220.78 MB` RSS (when executor pool was 1,026 threads; **(Extrapolated)** `< 120–150 MB` RSS with the 64-thread executor cap, fitting comfortably in a `1–2 GB` VM).
3. **Ephemeral Ports & `TIME_WAIT`:** **(Measured in Docker `ss -s`):** Persistent connections with **client-first close** keep server `TIME_WAIT` at **`0`**, and **(Analytical)** `2,000` logins over `60 s` (`33.3/s`) use only `1,998 / 28,232 = 7.1%` of client-side NAT ephemeral ports.
4. **Network Bandwidth:** **(Extrapolated)** Steady-state `2,000` students (`SAVE` every `30 s` @ `1 KB` + `HEARTBEAT` every `15 s` @ `100 B`) requires `~67 KB/s + 13 KB/s` $\approx \mathbf{0.64\text{ Mbps}}$.

---

## 11. Conclusion, References & Combined Declaration *(Shared)*

Our hardened `asyncio` exam server (`V3`), backed by 4-byte length-prefixed JSON framing, SQLite `WAL` (`synchronous=FULL` + `5 ms` `group_commit`), idempotent `(token, question_id, client_seq)` tracking, client-first close, and NAT-aware connection limits, has been validated in both **5-repeat statistical runs** and a **6-container Linux Docker `tc`+NAT lab up to 2,000 clients**:
- **`2,000 / 2,000`** logins and **`2,000 / 2,000`** deadline submits completed on `V3 + group_commit` (`0` failed clients, vs `V1` breaking at `390/500` and `per_save` collapsing `0/2000`).
- **`0` `TcpExtListenOverflows`** at `somaxconn=1024` (vs `1,036` drops at `16`), **`0` lost / `0` duplicate answers** across `SIGKILL` crashes (`E5`), **`>0.99`** comparable-path Jain's fairness, and **6 real `.pcap` captures** + `ss -tin`/`ss -tm`/`ss -o`/`nstat` kernel evidence.

### References
- **RFC 9293** — *Transmission Control Protocol (TCP)*, W. Eddy, Aug 2022.
- **RFC 1122** — *Requirements for Internet Hosts — Communication Layers*, R. Braden, Oct 1989.
- **RFC 6298** — *Computing TCP's Retransmission Timer*, V. Paxson et al., Jun 2011.
- **RFC 5681** — *TCP Congestion Control*, M. Allman et al., Sep 2009.
- **RFC 4987** — *TCP SYN Flooding Attacks and Common Mitigations*, W. Eddy, Aug 2007.

### Combined Declaration of Tools & AI Assistance
- **Tools & Libraries:** Python 3 (`socket`, `asyncio`, `sqlite3`, `threading`, `concurrent.futures`, `csv`, `json`, `struct`), `numpy`, `scipy`, `pandas`, `matplotlib`, `psutil`, `pytest`, Docker & Docker Compose, Linux `iproute2` (`tc`, `ss`, `nstat`), `iptables`, `iperf3`, `tcpdump`, `hping3`.
- **AI Assistance:** Both Member A (`areeshabadar-29`) and Member B (`Aleesha-786`) used AI coding assistance to scaffold and refine source modules, tests, Docker/experiment scripts, and report drafts. All code, tests (`pytest`), local 5-repeat benchmarks, and Linux Docker 2,000-client runs were reviewed, executed, and verified by the group members, and each member can explain both parts in the viva. Signed Contribution Statement & Ethics Undertaking are recorded in [D6_contribution_ethics.md](file:///c:/Users/HP/Documents/Home/sem4/cn/project/docs/D6_contribution_ethics.md).
