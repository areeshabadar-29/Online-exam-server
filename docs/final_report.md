# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Course:** CSC340 Computer Networks — Assignment 3  
**Authors:** Member A (`areeshabadar-29`, Server & Correctness) and Member B (`Aleesha-786`, Network, Load & Analysis)  
**Environment:** 6-container Linux Docker Compose (`Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`) + Python 3.12/3.13 (`asyncio`, SQLite `WAL`)  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Introduction, Problem Analysis & Quantitative Targets

During a synchronous university mid-term examination, **2,000 students** connect concurrently to a single online-exam server across heterogeneous campus LAN, residential broadband, and mobile cellular links. The server must survive five operational and adversarial stresses:
1. **Start-of-exam burst:** 2,000 students opening TCP connections, authenticating, and downloading the exam paper within a `10 s–60 s` arrival window.
2. **Steady-state saves and heartbeats:** periodic auto-save frames (`200 B–2 KB` payloads) interleaved with keep-alive heartbeats across persistent sockets.
3. **Flaky wireless links & abrupt crashes:** random disconnects requiring idempotent `RESUME` without losing state, plus abrupt `SIGKILL` server crash and restart.
4. **Deadline submission spike:** 2,000 final `SUBMIT` requests converging within a `5 s` window as the exam clock expires.
5. **Overload & attacks behind NAT:** `SYN` floods, slow-header (`Slowloris`) connections, and client retry storms complicated by campus computer labs sharing one NAT public IP.

**Strict Priority Hierarchy:** Durability & Integrity > Legitimate Availability (including NAT) > Security > Latency > Resource Cost.

| Requirement | Design Target | Measured Outcome (`V3` + default `group_commit`, 5-Repeat Docker 95% CI) | Status |
| :--- | :--- | :--- | :---: |
| Start-of-exam login (`2,000` in `60 s`) | `p95 < 2 s`, `< 0.5%` failures | **`2,000 / 2,000`** completed, `0` kernel overflows/drops (`somaxconn=1024`) | Met |
| Concurrent scale (`E1`, `2,000` sockets) | Low RAM, CPU, FD budget | `V3`: **`2,000.0 ± 0.0`** completed, **`68.44 ± 0.91 MB` RSS**, `66` threads, **`0.0` errors** | Met |
| Deadline spike (`2,000` in `5 s`) | All ACKed **`< 10 s`**, `0` lost | Default `group_commit`: **`2,000.0 ± 0.0`** in **`5.253 ± 0.464 s`** (`p95 = 56.81 ms`, `0` errs) | Met |
| Durability under `SIGKILL` (`E5`) | **`0`** lost / duplicate answers | **`200 / 200`** recovered (`LOST=0`) in Docker; **`1,200 / 1,200`** (`0` lost, `0` dup) local CI | Met |
| Comparable-path fairness (`E6`) | Jain's index `>= 0.9` | Within-path Jain's index **`> 0.99`**; per-client **`0.9981 ± 0.0004`** | Met |
| SYN-flood NAT protection (`E7`) | Legit NAT stays usable | Zero-retry 5-repeat CI: **`50.0 ± 0.0 / 50`** (`p95 = 162.97 ms`) vs **`0.0 ± 0.0 / 50`** off | Met |

---

## 2. Transport-Layer Background & Kernel Mechanics

Five RFC mechanisms directly govern exam-server stability and tail latency:

1. **TCP Handshake Queues & `TIME_WAIT` Placement (RFC 9293):**  
   Linux splits listening socket buffering into a half-open `SYN_RECV` queue (`net.ipv4.tcp_max_syn_backlog`) and a completed accept queue (`min(backlog, net.core.somaxconn)`). Once connected, whichever peer initiates the active `FIN` close enters `TIME_WAIT` for `2MSL` (`60 s` hardcoded in Linux) to drain delayed duplicate segments and acknowledge retransmitted `FIN`s (`RFC 9293 Section 3.5`). Because `net.ipv4.tcp_fin_timeout` tunes only `FIN-WAIT-2` rather than `TIME_WAIT`, our protocol keeps one persistent TCP connection per student and uses **client-first close** after `SUBMIT ACK` to keep server `TIME_WAIT` sockets at zero.

2. **Nagle's Algorithm, Delayed ACK & Keep-Alive (RFC 1122):**  
   Delayed ACKs (`ato: 40 ms` in Linux) defer empty acknowledgments to piggyback on reply data. Paired with Nagle's algorithm, consecutive small TCP writes stall for `40 ms+` waiting on the peer's delayed ACK unless `TCP_NODELAY = 1` disables Nagle (`RFC 1122 Section 4.2.3.4`). Separately, TCP keep-alive probes default to `7,200 s` idle (`RFC 1122 Section 4.2.3.6`); tuned probes (`60 + 10 x 5 = 110 s`) still trail application `HEARTBEAT`s (`15 s`, `read_timeout = 45 s`) for dead-peer cleanup.

3. **SYN Retransmission Timers (RFC 6298 vs. Linux 6.18 Behavior):**  
   Classic RFC 6298 initializes `RTO = 1 s` and doubles it exponentially (`1 s, 2 s, 4 s, ...`, cumulative `~1, 3, 7 s`). Modern Linux kernels introduce `net.ipv4.tcp_syn_linear_timeouts` (verified **`= 4`** inside our `Linux 6.18.58.1` Docker containers alongside `tcp_syn_retries = 6` and `tcp_rto_min_us = 200000`), emitting **linear `~1.02 s` SYN retries first before switching to exponential doubling**. Our `data/pcaps/e2_syn_retrans.pcap` capture directly observes this exact kernel sequence (`~1.02 s` gaps through `5.112 s`, then doubling to `+2.015 s` at `7.127 s`).

4. **Congestion Control Under Wireless Loss (RFC 5681):**  
   Loss-based congestion control (`cubic`, `reno`) treats random cellular packet drops (`2%` in `clients-mobile`) as buffer congestion, cutting `cwnd`/`ssthresh` (`rto = 408 ms` via `ss -tin`). Across multi-MSS transfers (`72 KB` per student), `CUBIC` recovers throughput variance `3.8x` more tightly than `Reno` (`p95 = 9.55 ± 0.21 s` vs. `10.29 ± 0.80 s`).

5. **Stateless SYN Cookies (RFC 4987):**  
   Under forged or RST-suppressed `SYN` floods filling the `SYN_RECV` queue, `net.ipv4.tcp_syncookies = 1` encodes connection state cryptographically into the `SYN-ACK` Initial Sequence Number without allocating kernel socket memory until the client's `ACK` returns, preventing `TCPReqQFullDrop` lockout of legitimate NAT users.

---

## 3. Stakeholder Matrix & Architecture Design

### 3.1 Stakeholder Trade-Off Resolution & Recommended Durable Policy
| Stakeholder | Requirement | Conflict | Resolution in Server Code |
| :--- | :--- | :--- | :--- |
| **Students** | Zero lost answers, tolerate Wi-Fi drops | Strict idle & IP limits cut off honest mobile/NAT users | Authenticated `read_timeout_s = 45 s`, token `RESUME` returning `saved_questions`, jittered backoff |
| **Exam Cell** | Authoritative timer & crash durability | Per-save `fsync()` stalls `5 s` submit spikes | Default **`group_commit`** (`5 ms`, `batch=512`, `synchronous=FULL` **before** `ACK`) |
| **IT Security** | Resist SYN floods, Slowloris & abuse | Per-IP caps break shared campus lab NAT | Loose pre-login cap (`max_prelogin_per_ip=600`, `200/s`), `prelogin_timeout_s=5 s`, 1-conn-per-token & `20/s` post-login |
| **Network Admins** | Low bandwidth & fair link sharing | Short-lived sockets + huge buffers inflate delay/ports | Single persistent socket per student, client-first close, `TCP_NODELAY=1`, default socket buffers |
| **Management** | Modest single-VM footprint | Thread-per-conn consumes excess RAM/threads | Single-process `asyncio` (`V3`) with `64`-thread helper cap (`68.44 ± 0.91 MB` RSS at `2,000` connections) |
| **Helpdesk** | Live demo & clear diagnostics | Black-box TCP hard to observe live | Structured error codes, CSV logs, and live HTTP-to-TCP exam portal & telemetry dashboard (`demo_ui/`) |

**Durability Justification Up Front — Why `group_commit` Is the Default Policy:** Both `per_save` and `group_commit` enforce `PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL;`, and neither releases any client `ACK` frame before SQLite's `COMMIT` (`fsync`) finishes on disk. Unlike write-behind caching (`synchronous=NORMAL`/`OFF`), `group_commit` never acknowledges an uncommitted answer: it holds pending writes for at most `5 ms` (up to `512` ops), wraps each operation in an isolated `SAVEPOINT`, and commits the entire batch atomically in one `fsync` — preserving zero crash data loss (`E5`) while clearing `2,000` submits in `5.253 ± 0.464 s` (`E3`). `per_save` remains available via `--flush-policy per_save` with optional bounded backpressure (`--max-write-queue`).

### 3.2 Module Ownership & Wire Protocol (`protocol.py`, `session.py`, `store.py`, `limits.py`, `demo_ui/`)
Every wire message uses a **4-byte big-endian unsigned integer (`!I`) length prefix** followed by UTF-8 JSON (max `65,536` bytes):
- **Client → Server:** `LOGIN` (`student_id`, `exam_id`), `GET_PAPER` (`token`), `SAVE` (`token`, `question_id`, `answer`), `HEARTBEAT` (`token`), `SUBMIT` (`token`), `RESUME` (`token`).
- **Server → Client:** `ACK` (`seq`, `duplicate`, `remaining_s`, `saved_questions`/`token`), `PAPER`, or structured `ERROR` (`BUSY`, `EXPIRED`, `BAD_SEQ`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED` + `retry_after_ms`).
- **Live Demo Portal (`demo_ui/`):** Bridges browser exam interactions over HTTP/SSE to a real TCP `server_async.py` process using the exact length-prefixed wire protocol (`27th` pytest in `tests/test_demo_ui.py`), allowing live crash (`SIGKILL`) + `RESUME` demonstration during the viva.

```mermaid
stateDiagram-v2
    [*] --> Unauthenticated: TCP Connect (prelogin_timeout = 5s)
    Unauthenticated --> Active: LOGIN (stores fixed expires_at)
    Active --> Active: GET_PAPER / SAVE / HEARTBEAT / RESUME
    Active --> Submitted: SUBMIT (COMMIT before ACK)
    Submitted --> Submitted: Replay SUBMIT returns stored ACK (duplicate=true)
    Active --> Expired: Server clock >= expires_at
    Submitted --> [*]
    Expired --> [*]
```

```mermaid
sequenceDiagram
    participant C as Student Client
    participant S as Exam Server (V3)
    participant DB as SQLite WAL Writer

    C->>S: LOGIN(seq=1, student_id, exam_id)
    S->>DB: Insert/load session (authoritative expires_at)
    DB-->>S: COMMIT complete
    S-->>C: ACK(seq=1, token, remaining_s)

    C->>S: SAVE(seq=2, token, Q1, "B")
    S->>DB: BEGIN IMMEDIATE + SAVEPOINT; INSERT answer
    Note over S,DB: ACK is NEVER sent before SQLite COMMIT succeeds
    DB-->>S: fsync / group_commit complete
    S-->>C: ACK(seq=2, duplicate=false, remaining_s)

    Note over S: Abrupt SIGKILL crash & restart
    C->>S: RESUME(seq=3, token)
    S->>DB: Load saved_questions from WAL DB
    S-->>C: ACK(seq=3, saved_questions={Q1}, remaining_s)

    C->>S: SUBMIT(seq=4, token)
    S->>DB: Mark SUBMITTED + store submit_ack_json; COMMIT
    S-->>C: ACK(seq=4, status=SUBMITTED)
    C->>S: FIN (Client closes first -> TIME_WAIT on client)
```

### 3.3 Storage Correctness & Fail-Closed Tests (`store.py`)
`ExamStore` runs SQLite behind one writer thread (`PRAGMA wal_autocheckpoint=4000;`), keeping thread-local read connections for `GET_PAPER`/`RESUME`, keying `answers` on `(token, question_id, client_seq)` for idempotency, and refusing writes after `SUBMIT` (`ALREADY_SUBMITTED`). Fault-injection test `test_failed_commit_sends_no_ack_and_preserves_state` raises an `OperationalError` on `COMMIT` and verifies the server returns `ERR_INTERNAL` (**never `ACK`**) with zero persisted partial state.

---

## 4. Testbed Topology, Load Model & Statistical Rigor (`labnet/`, `loadgen/`)

`labnet/docker-compose.yml` isolates six CPU-pinned containers (`nofile = 65535`) across five `internal: true` bridges interconnected solely via `exam-router` (`NET_ADMIN`), with `iptables` DNAT to `exam-server` (`172.28.10.10`) and SNAT masquerading all `clients-lab` hosts onto one shared NAT IP (`172.28.10.2`):

| Container Group | Population Share | `tc` Profile (`tbf` + `netem`) | Measured `ping` Avg RTT | Measured `iperf3` Throughput |
| :--- | :---: | :--- | :---: | :---: |
| `clients-lab` (NAT) | 50% | `100 Mbps`, `2 ms` delay, `0%` loss | `5.48 ms` | `92.4 Mbits/s` |
| `clients-hostel` | 30% | `10 Mbps`, `15 ms` delay, `0.1%` loss | `35.90 ms` | `13.3 Mbits/s` |
| `clients-mobile` | 20% | `2 Mbps`, `60 ± 20 ms` normal delay, `2%` loss | `132.15 ms` | `2.09 Mbits/s` (`34` retrans) |

All runtime hosts/containers (kernel, CPU, RAM, sysctls, Docker version, and `tc`/`tcpdump`/`iperf3`/`iptables`/`hping3` versions) are logged in `SETTINGS.md`. Both Windows baseline scripts (`experiments/run_e1_e3_local.py`, `exp_e2..e8`) **and** full `2,000`-client Docker suites (`experiments/docker_5repeat_ci.py`) execute `5` seeded repeats reporting `mean ± 95% Student-t CI` ($df = 4$, $t_{0.975,4} = 2.7764$), paired with `nstat`, `ss`, `/proc/net/dev`, `ps`, and `tcpdump` captures in `data/pcaps/`.

---

## 5. Server Concurrency, Deadline Spike & Crash Recovery (`E1`, `E3`, `E5`)

### 5.1 `E1` — 5-Repeat Three-Way Comparison at `2,000` Clients (`V1`, `V2`, `V3`)
To evaluate `V2` fairly against `V1` and `V3`, all four server variants ran **5 seeded repeats each at `2,000` clients** inside Docker under identical `max_in_flight = 2048` (`autosave = 2.5 s` persistent hold, distinct seeds `1000/2000/3000`, `data/raw/docker_5repeat_ci.json`), including tuned **`V2 Pool (256)`** alongside baseline `V2 Pool (64)`:

**Table 5.1a — `E1` 2,000-Client 5-Repeat 95% CI Comparison (Linux Docker, `max_in_flight = 2048`, Persistent Idle Hold):**

| Server Model | Completed (`mean ± 95% CI`) | Peak `estab` | Peak RSS (`MB`) | Peak FDs | Peak Threads | Throughput (`req/s`) | Request Errors (`mean ± CI`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` | `2,000.0 ± 0.0` | `1,963.4 ± 40.0` | `374.99 ± 18.29` | `5,052.4 ± 482` | `1,445.6 ± 337` | `645.81 ± 110.95` | `0.6 ± 1.7` (`0–3`) |
| `V2 Pool (64)` | **`1,201.0 ± 56.6` (60.1%)** | `2,012.6 ± 101.5` | `42.95 ± 0.24` | `2,148.8 ± 112` | `67.0 ± 0.0` | `211.13 ± 3.38` | **`6,294.6 ± 199.8`** (Timeout) |
| `V2 Pool (256)` *(tuned)* | `2,000.0 ± 0.0` | `1,799.6 ± 58.6` | `81.45 ± 0.14` | `2,323.8 ± 64` | `259.0 ± 0.0` | `441.28 ± 18.03` | `762.2 ± 115.7` (`Timeout`/`retry`) |
| **`V3 Asyncio`** *(capped 64 DB)* | **`2,000.0 ± 0.0`** | **`1,993.4 ± 17.6`** | **`68.44 ± 0.91`** | **`2,132.0 ± 19`** | **`66.0 ± 0.0`** | **`768.48 ± 188.91`** | **`0.0 ± 0.0`** |

**Table 5.1b — Zero-Think Fast Burst & Earlier Collision Audit (`2,000` clients, `autosave = 0 s`, `data/raw/docker_re_eval.json`):**

| Configuration | Server Model | Completed | OK Records | Error Rate | Throughput | Error Root Cause |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `v3_shared_seed42_repro` (`in_flight=1024`) | `V3 Asyncio` | `2,000 / 2,000` | `12,157` | `1.27%` (`157`) | `847.00 req/s` | Shared `seed=42` triggered 1-conn-per-token eviction |
| `v1_threaded_distinct_seeds` (`1000/2000/3000`) | `V1 Threaded` | `2,000 / 2,000` | `12,000` | `0.0%` (`0`) | `703.19 req/s` | Clean with equal `max_in_flight=2048` & distinct seeds |
| `v2_pool64_distinct_seeds` (`1000/2000/3000`) | `V2 Pool (64)` | `2,000 / 2,000` | `12,000` | `0.0%` (`0`) | `827.87 req/s` | Workers free fast only when clients do not sleep |
| **`v3_distinct_seeds_2048`** | **`V3 Asyncio`** | **`2,000 / 2,000`** | **`12,000`** | **`0.0%` (`0`)** | **`842.70 req/s`** | **Fastest & `0` errors in both persistent & burst modes** |

**Why `V3` Wins Fairly:** Under realistic persistent sessions (Table 5.1a), `V2 Pool (64)` drops `40%` of students (`1,201/2,000`) because sleeping TCP sockets hold worker threads head-of-line. Tuning `V2` to `pool = 256` recovers `2,000/2,000` completion, yet still incurs `762.2` retry errors and lags `V3`'s throughput (`441.3` vs. `768.5 req/s`) at higher RAM (`81.45` vs. `68.44 MB`). `V1` completes `2,000` only by spawning `1,445.6` threads and burning **`374.99 ± 18.29 MB` RSS (`5.5x` `V3`)**. Fixing the shared-`seed=42` collision and equalizing `max_in_flight=2048` also eliminated the `761 BUSY` errors and earlier `24%` error artifact cleanly. *(Local 5-repeat 50-client CI shows the same ordering: `V3` `267.61 req/s` > `V1` `193.01` > `V2` `142.48`.)*

![E1 Concurrency Comparison](../figures/e1_concurrency.png)

### 5.2 `E3` — `5 s` Deadline `SUBMIT` Spike (5-Repeat `2,000`-Submit Docker CIs)
Using the pre-login barrier in `loadgen/runner.py`, both durable policies ran **5 seeded repeats at `2,000` concurrent `SUBMIT`s** (`5 s` arrival spread, `docker_5repeat_ci.json`, supplemented by `docker_re_eval.json`):

| Flush Policy (`5` Repeats Docker / Single Run) | Target Clients | Submitted (`mean ± 95% CI`) | Server `SUBMIT` Span (`s`) | Client Spike (`s`) | `SUBMIT p95` (`ms`) | Rate / Behavior |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`group_commit` (`batch=512`, default, 5 repeats)** | `2,000` | **`2,000.0 ± 0.0`** | **`5.253 ± 0.464`** (`4.95–5.78`) | **`5.413 ± 0.358`** | **`56.81 ± 30.67`** | **`382.25 ± 32.67 /s`, `0.0` errors (< 10 s)** |
| `per_save` (`max-write-queue 24`, `in_flight 64`, 5 repeats) | `2,000` | **`532.4 ± 33.6`** | `6.322 ± 0.457` | `7.742 ± 0.790` | `402.78 ± 129.52` | `84.63 ± 11.29 /s`, `9,498` fast `BUSY`, `0` timeouts |
| `per_save` (`unbounded`, single run) | `2,000` | `0 / 2,000` | Timed out | `51.08` | — | Exceeds `10 s` client read timeout |
| `per_save` (`q=128`, `500` submits, single run) | `500` | `500 / 500` | `5.116` | `5.388` | `363.54` | Clean within single-writer `fsync` limit |

*(Note: WSL2 virtualized disk `ext4`/9p I/O limits serial `synchronous=FULL` `per_save` commits to `~85–190 /s`; bare-metal NVMe with lower `fsync` latency would shift that absolute ceiling higher, though `group_commit` still preserves a ~5–10x batching win without sacrificing WAL commit guarantees.)*

![E3 Deadline Spike](../figures/e3_deadline_spike.png)

### 5.3 `E5` — Disconnections & `SIGKILL` Crash Recovery
In Docker (`docker_e3_e5.json`), `200` students acknowledged `600` saves (`ACKED_600`) immediately before `kill -9` terminated `server_async.py`. Restarting on `/data/exam_eval.db` recovered **`200 / 200` sessions (`LOST = 0`)**. Across 5-repeat local CI runs (`1,200` acknowledged saves across `per_save` and `group_commit`, plus `31` mid-exam `RESUME` storms per policy), lost and duplicate row counts were **`0` and `0`**.

![E5 Crash Recovery](../figures/e5_crash_recovery.png)

---

## 6. Network & Transport Evidence (`E2`, `E4`, `E6`, `E7`, `E8`)

### 6.1 `E2` — Login Burst Backlog Sweep & Linear-Then-Exponential SYN Retries
- **Kernel Backlog Sweep (`docker_e2_burst.json`, `2,000` logins):** At `somaxconn = 16, --backlog 16` (`5 s` burst), `nstat` recorded **`1,036` `TcpExtListenOverflows`** and **`1,036` `TcpExtListenDrops`** (`ss -ltn Send-Q = 16`, `56` errors). Raising `somaxconn` to `128` (`10 s`) and `1024` (`60 s`) eliminated all kernel drops (**`0` overflows, `0` drops, `2,000/2,000` completed, `0` errors**). Local 5-repeat CI setup `p95` improved from `6.66 ± 3.50 ms` (`backlog=8`) to `4.48 ± 1.60 ms` (`backlog=64`).
- **SYN Retransmission Capture (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` lines, `20` multi-retry chains):** Dropping returning `SYN-ACK`s at `exam-router` revealed Linux `6.18.58.1` (`net.ipv4.tcp_syn_linear_timeouts = 4`): client `src_port 45512` transmitted `SYN` (`0.000 s`), four linear retries through **`5.112 s`** (`+1.014, +1.024, +1.024, +1.024, +1.026 s`), and its first doubled step **`+2.015 s` (`7.127 s` cumulative)**.

![E2 Start Burst](../figures/e2_start_burst.png)

### 6.2 `E4` — `TIME_WAIT` Placement & Persistent Reuse (`e4_time_wait.pcap`)
Short-lived `per_request` bursts pushed Docker `ss -s` server sockets to **`timewait 2,550`** (`330` handshakes local CI: `286.0 ± 45.48` client-close / `297.8 ± 38.77` server-close peak `TIME_WAIT`). Persistent client-close (`e4_time_wait.pcap`, `1,109,268` bytes, `1,120` FINs sent by `172.28.10.2`) kept Docker server **`timewait 0`** and cut TCP handshakes **`11x`** (`30` vs. `330`).

![E4 TIME_WAIT](../figures/e4_time_wait.png)

### 6.3 `E6` — Heterogeneous Fairness, Dead Peers & Lossy Mobile (`e6_mobile_loss.pcap`)
Local 5-repeat CI (`exp_e6_heterogeneous.py`, `60` clients) measured `lab p95 = 329.16 ± 43.25 ms`, `hostel p95 = 359.79 ± 48.51 ms`, `mobile p95 = 443.66 ± 51.37 ms`. Unweighted group-total fairness (`0.8838`) reflects unequal group sizes (`50%/30%/20%`, mathematically capped at `0.8772`), whereas comparable-path fairness (`jains_within_group > 0.99`) and per-client fairness (`0.9981 ± 0.0004`) exceed `0.9`. Linux `ss -o` verified live keep-alive timers (`timer:(keepalive,57sec,0)`), `read_timeout = 45 s` catches silent half-open drops `2.4x` faster than `110 s` keep-alive (`1.503 s` at `1.5 s` timeout), and `ss -tin` caught mobile `2%` loss reducing `cwnd: 7, ssthresh: 7, rto: 408`.

![E6 Heterogeneous](../figures/e6_heterogeneous.png)

### 6.4 `E7` — Kernel Counters & 5-Repeat SYN-Cookie A/B Proof (`e7_syn_flood.pcap`)
Under `hping3 -S -p 9000 --flood` (`e7_syn_flood.pcap`, `216,024` bytes) with router `RST` suppression, `somaxconn = 16`, `tcp_max_syn_backlog = 16`, and `SYN_RECV = 18`:

| Policy & Flood Test (`5`-Repeat Docker 95% CI / Single-Run Retry Comparison) | `SyncookiesSent` (`mean ± CI`) | `SyncookiesRecv` | `TCPReqQFullDrop` (`mean ± CI`) | Legit Completed | Legit `p95` (`ms`) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| **`tcp_syncookies = 0`**, `max_retries = 0` (5 repeats) | `0.0 ± 0.0` | `0.0 ± 0.0` | **`138,279.2 ± 7,256.4`** | **`0.0 ± 0.0 / 50`** | `2,004.38 ± 1.31` |
| **`tcp_syncookies = 1`**, `max_retries = 0` (5 repeats) | **`31,662.4 ± 3,932.0`** | **`50.0 ± 0.0`** | **`0.0 ± 0.0`** | **`50.0 ± 0.0 / 50`** | **`162.97 ± 130.59`** |
| `tcp_syncookies = 0` vs `1`, `max_retries = 5` (`disconnect=5%`) | `0` vs `81,866` | `0` vs `52` | `169,583` vs `0` | `49 / 50` in both | Masked by retries |

Enabling SYN cookies eliminates `138k` queue drops cleanly and lifts legitimate fresh connections from **`0.0 ± 0.0 / 50` to `50.0 ± 0.0 / 50`**, while application limits (`max_prelogin_per_ip = 600`) keep NAT-ed labs at `100.0%` success vs. `39.09%` request errors under a naive cap of `5`.

![E7 Security](../figures/e7_security.png)

### 6.5 `E8` — `TCP_NODELAY`, Socket Buffers & 5-Repeat Bulk `cubic` vs. `reno`
- **`TCP_NODELAY` & Buffers (`e8_nodelay_{on,off}.pcap`):** Disabling `TCP_NODELAY` caused `54.2 ms` Delayed-ACK stalls (`ato:40`, `p95 = 564.14` vs. `464.27 ms`); oversized `256 KiB` socket buffers degraded goodput (`92.43` vs. `123.02 req/s`) compared to kernel autotuning (`ss -tm`: `rb131072, tb87040`).
- **Multi-MSS Mobile Congestion Control (`5`-repeat CI, `25` mobile students × `72 KB` per flow, `2%` loss):** WSL2 kernel `6.18.58.1` supports only `reno` and `cubic` (`tcp_bbr` module unavailable). While tiny `< 1 MSS` RPCs finished inside initial `cwnd = 10` (`172.51` vs `173.82 ms`), multi-MSS `72 KB` answer transfers revealed **`cubic`'s congestion-recovery advantage over `reno`**:

| Algorithm (`clients-mobile`, `2%` loss, 5 repeats) | Mean Latency (`ms ± 95% CI`) | Tail `p95` Latency (`ms ± 95% CI`) | Bulk Goodput (`kbps ± 95% CI`) |
| :--- | :---: | :---: | :---: |
| **`cubic`** *(recommended default)* | **`8,349.92 ± 278.02`** | **`9,551.69 ± 211.47`** | **`1,293.40 ± 97.01`** |
| `reno` | `8,723.43 ± 288.07` | `10,286.24 ± 798.80` (`3.8x` wider CI) | `1,283.55 ± 68.62` |

![E8 TCP Tuning](../figures/e8_tcp_tuning.png)

---

## 7. Production Configuration, Measured Capacity & Analytical Validation

**Recommended Command & Kernel Sysctls (`group_commit` default):**
`python server_async.py --host 0.0.0.0 --port 9000 --db /data/exam.db --flush-policy group_commit --group-commit-ms 5 --group-commit-max-batch 512 --backlog 1024 --max-conns 2500 --max-prelogin-per-ip 600 --max-in-flight 2048 --prelogin-timeout 5.0 --read-timeout 45.0` with `somaxconn = 1024`, `tcp_max_syn_backlog = 2048`, `tcp_syncookies = 1`, `ulimit -n 65535`.

| Analytical Prediction (`analytical_a.py`, `analytical_b.py`) | Measured Linux Docker Observation |
| :--- | :--- |
| **Backlog:** `somaxconn >= 128` at `200 logins/s` (`0.40` queue) | `somaxconn=16` dropped `1,036`; `128` & `1024` dropped `0` |
| **$M/M/1$ Spike (`400/s`):** `per_save` ($\rho = 2.67$) saturates; `group` ($\rho = 0.40$) stable | Unbounded `per_save` `0/2,000`; `group_commit` `2,000.0 ± 0.0` in `5.253 ± 0.464 s` |
| **`TIME_WAIT` Limit:** `500/s` short close fills `28,232` ports | `per_request` peaked at `2,550` server `timewait`; persistent kept `0` |
| **Memory & FDs (`2,000` live clients, 5-repeat CI):** | **`68.44 ± 0.91 MB` RSS**, **`2,132.0 ± 18.7` FDs**, **`66` threads** (`V3`) |
| **Steady-State Bandwidth (`2,000` live clients, measured `/proc/net/dev`):** | **`1.043 Mbps`** (`0.791 Mbps` RX + `0.252 Mbps` TX; `4.84 MB` over `37.16 s` steady window) |

---

## 8. What Did Not Meet Target and Why

1. **`per_save` at `2,000` Deadline Submits:** Unbounded `per_save` collapsed (`0/2,000` timeouts) and bounded `per_save` (`q=24`) submitted `532.4 ± 33.6 / 2,000` (`p95 = 402.78 ms`) because single-writer `PRAGMA synchronous=FULL` `fsync()` on WSL2 virtual storage sustains only `~85–190` serial commits/s. Consequently, we switched the default CLI policy to `group_commit` (`batch=512`), which retains identical pre-`ACK` `synchronous=FULL` durability while meeting the `< 10 s` target across all 5 repeats (`5.253 ± 0.464 s`).
2. **`V2` Thread Pool (`pool = 64`) on Persistent Sockets:** Idle persistent connections saturate 64 blocking worker threads (`60.1%` completion, `6,294.6` errors). Raising `pool = 256` restores `100%` completion but still yields `762.2` retry errors and `441.28 req/s` vs. `V3`'s `768.48 req/s` (`0` errors).
3. **`BBR` Congestion Control Unavailable:** WSL2 Linux kernel `6.18.58.1` omits the `tcp_bbr` module (`tcp_available_congestion_control = reno cubic`), preventing a `bbr` run; instead, 5-repeat multi-MSS bulk benchmarks confirmed `cubic`'s lower tail latency (`9.55 s` vs `10.29 s` p95) over `reno`.
4. **Hardware Power-Loss & `fsync` Virtualization Limits:** `E5` verified process crashes (`SIGKILL`) and simulated `COMMIT` failure (`OperationalError`), while `fsync` timings reflect WSL2 virtual disk behavior rather than bare-metal enterprise NVMe drives.

---

## 9. Verification Summary, Declaration & References

- **Automated Tests:** `python -m pytest -v` passes all **`27 / 27` tests** (`21` Member A tests including `tests/test_demo_ui.py` and `test_failed_commit_sends_no_ack_and_preserves_state` + `6` Member B tests in `tests/test_member_b.py`).
- **References:** RFC 9293 (TCP), RFC 1122 (Delayed ACK & Keep-Alive), RFC 6298 (RTO), RFC 5681 (Congestion Control), RFC 4987 (SYN Cookies).
- **Tools & AI Assistance:** Python 3, `pytest`, `numpy`/`scipy`/`matplotlib`/`psutil`, Docker Compose, `iproute2`, `iptables`, `tcpdump`, `iperf3`, `hping3`. AI coding assistance helped scaffold and refine code, scripts, and report text; both members independently ran, inspected, and verified all `27` tests, 5-repeat benchmarks, and Docker captures. Ethics & commit breakdown: [D6_contribution_ethics.md](D6_contribution_ethics.md); viva guide: [viva_prep.md](viva_prep.md).
