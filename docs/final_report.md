# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Course:** CSC340 Computer Networks — Assignment 3  
**Authors:** Member A (`areeshabadar-29`, Server & Correctness) and Member B (`Aleesha-786`, Network, Load & Analysis)  
**Environment:** 6-container Linux Docker Compose (`Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`) + Python 3.12/3.13 (`asyncio`, SQLite `WAL`)  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Introduction, Problem Analysis & Quantitative Targets

During a synchronous university mid-term examination, **2,000 students** connect concurrently to a single online-exam server across heterogeneous campus LAN, residential broadband, and mobile cellular links. The server must survive five operational and adversarial stresses:
1. **Start-of-exam burst:** 2,000 students opening TCP connections, authenticating, and downloading the exam paper within a `10 s–60 s` window.
2. **Steady-state saves and heartbeats:** periodic auto-save frames (`200 B–2 KB` payloads) interleaved with keep-alive heartbeats across persistent sockets.
3. **Flaky wireless links & abrupt crashes:** random disconnects requiring idempotent `RESUME` without losing state, plus abrupt `SIGKILL` server crash and restart.
4. **Deadline submission spike:** 2,000 final `SUBMIT` requests converging within `5 s` as the exam clock expires.
5. **Overload & attacks behind NAT:** `SYN` floods, slow-header (`Slowloris`) connections, and client retry storms complicated by campus labs sharing one NAT public IP.

**Strict Priority Hierarchy:** Durability & Integrity > Legitimate Availability (including NAT) > Security > Latency > Resource Cost.

| Requirement | Design Target | Measured Outcome (`V3` + `group_commit`, Linux Docker + 5-Repeat CI) | Status |
| :--- | :--- | :--- | :---: |
| Start-of-exam login (`2,000` in `60 s`) | `p95 < 2 s`, `< 0.5%` failures | **`2,000 / 2,000`** completed, `0` kernel overflows/drops at `somaxconn=1024` | Met |
| Concurrent scale (`E1`, `2,000` sockets) | Low RAM, CPU, FD budget | **`1,998` simultaneous `estab` sockets**, **`70.12 MB` RSS**, `2,133` FDs, `66` threads, `0%` errors | Met |
| Deadline spike (`2,000` in `5 s`) | All ACKed **`< 10 s`**, `0` lost | `group_commit` (`5 ms`, `batch=512`): **`2,000 / 2,000` in `7.499 s`** (`p95 = 47.44 ms`); `per_save` fails `2,000` | Conditional |
| Durability under `SIGKILL` (`E5`) | **`0`** lost / duplicate answers | **`200 / 200`** recovered (`LOST=0`) in Docker; **`1,200 / 1,200`** (`0` lost, `0` dup) local CI | Met |
| Comparable-path fairness (`E6`) | Jain's index `>= 0.9` | Within-path Jain's index **`> 0.99`**; per-client **`0.9981 ± 0.0004`** | Met |
| SYN-flood NAT protection (`E7`) | Legit NAT stays usable | Without retries (`max_retries=0`): **`50 / 50`** (`p95 = 108.8 ms`) vs **`0 / 50`** without SYN cookies | Met |

---

## 2. Transport-Layer Background & Kernel Mechanics

Five RFC mechanisms directly govern exam-server stability and tail latency:

1. **TCP Handshake Queues & `TIME_WAIT` Placement (RFC 9293):**  
   Linux splits listening socket buffering into a half-open `SYN_RECV` queue (`net.ipv4.tcp_max_syn_backlog`) and a completed accept queue (`min(backlog, net.core.somaxconn)`). Once connected, whichever peer initiates the active `FIN` close enters `TIME_WAIT` for `2MSL` (`60 s` hardcoded in Linux) to drain delayed duplicate segments and acknowledge retransmitted `FIN`s (`RFC 9293 Section 3.5`). Because `net.ipv4.tcp_fin_timeout` tunes only `FIN-WAIT-2` rather than `TIME_WAIT`, our protocol keeps one persistent TCP connection per student and relies on **client-first close** after `SUBMIT ACK` to keep server `TIME_WAIT` sockets at zero.

2. **Nagle's Algorithm, Delayed ACK & Keep-Alive (RFC 1122):**  
   Delayed ACKs (`ato: 40 ms` in Linux) defer empty acknowledgments to piggyback on reply data. Paired with Nagle's algorithm, consecutive small TCP writes stall for `40 ms+` waiting on the peer's delayed ACK unless `TCP_NODELAY = 1` disables Nagle (`RFC 1122 Section 4.2.3.4`). Separately, TCP keep-alive probes default to `7,200 s` idle (`RFC 1122 Section 4.2.3.6`); tuned probes (`60 + 10 x 5 = 110 s`) still trail application `HEARTBEAT`s (`15 s`, `read_timeout = 45 s`) for dead-peer cleanup.

3. **SYN Retransmission Timers (RFC 6298 vs. Linux 6.18 Behavior):**  
   Classic RFC 6298 initializes `RTO = 1 s` and doubles it exponentially (`1 s, 2 s, 4 s, ...`, producing cumulative `~1, 3, 7 s` retransmissions). Modern Linux kernels introduce `net.ipv4.tcp_syn_linear_timeouts` (verified **`= 4`** inside our `Linux 6.18.58.1` Docker containers alongside `tcp_syn_retries = 6` and `tcp_rto_min_us = 200000`), which sends **linear `~1.02 s` SYN retries first before switching to exponential doubling**. Our `data/pcaps/e2_syn_retrans.pcap` trace directly captures this exact kernel behavior (`~1.02 s` gaps through `5.112 s`, then doubling to `+2.015 s` at `7.127 s`).

4. **Congestion Control Under Wireless Loss (RFC 5681):**  
   Loss-based congestion control (`cubic`, `reno`) interprets random cellular packet drops (`2%` in `clients-mobile`) as buffer congestion, halving `cwnd`/`ssthresh` and spiking retransmission timeouts (`rto = 408 ms` observed via `ss -tin`). Short RPC workloads also remain inside initial Slow Start windows unless sustained bulk transfers occur.

5. **Stateless SYN Cookies (RFC 4987):**  
   Under forged or RST-suppressed `SYN` floods filling the `SYN_RECV` queue, `net.ipv4.tcp_syncookies = 1` encodes connection parameters into the outgoing `SYN-ACK` Initial Sequence Number without allocating kernel socket state until the client's `ACK` returns, preventing `TCPReqQFullDrop` exhaustion against legitimate NAT users.

---

## 3. Stakeholder Matrix & Architecture Design

### 3.1 Stakeholder Trade-Off Resolution
| Stakeholder | Requirement | Conflict | Resolution in Server Code |
| :--- | :--- | :--- | :--- |
| **Students** | Zero lost answers, tolerate Wi-Fi drops | Strict idle & IP limits cut off honest mobile/NAT users | Authenticated `read_timeout_s = 45 s`, token `RESUME` returning `saved_questions`, client jittered exponential backoff |
| **Exam Cell** | Authoritative timer & crash durability | Per-save `fsync()` stalls `5 s` submit spikes | Strict pre-`ACK` SQLite `WAL` `COMMIT` (`synchronous=FULL`); `5 ms` `group_commit` (`max_batch=512`) preserves durability |
| **IT Security** | Resist SYN floods, Slowloris & abuse | Per-IP caps break shared campus lab NAT | Loose pre-login cap (`max_prelogin_per_ip=600`, `200/s`), `prelogin_timeout_s=5 s`, strict 1-conn-per-token & `20 req/s` post-login |
| **Network Admins** | Low bandwidth & fair link sharing | Short-lived sockets + big buffers inflate delay/ports | Single persistent socket per student, client-first close, `TCP_NODELAY=1`, default/small socket buffers |
| **Management** | Modest single-VM footprint | Thread-per-conn consumes excess RAM/threads | Single-process `asyncio` event loop (`V3`) with `64`-thread SQLite helper cap (`70.12 MB` RSS at `2,000` connections) |
| **Helpdesk** | Clear error diagnostics | Silent timeouts hide capacity limits | Explicit codes (`BUSY`, `EXPIRED`, `BAD_SEQ`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED`) + CSV telemetry |

### 3.2 Module Ownership & Wire Protocol (`protocol.py`, `session.py`, `store.py`, `limits.py`)
Every message uses a **4-byte big-endian unsigned integer (`!I`) length prefix** followed by UTF-8 JSON (max `65,536` bytes):
- **Client → Server:** `LOGIN` (`student_id`, `exam_id`), `GET_PAPER` (`token`), `SAVE` (`token`, `question_id`, `answer`), `HEARTBEAT` (`token`), `SUBMIT` (`token`), `RESUME` (`token`).
- **Server → Client:** `ACK` (carrying `seq`, `duplicate`, `remaining_s`, `saved_questions`/`token`), `PAPER`, or structured `ERROR` (including `retry_after_ms` on `BUSY`/`RATE_LIMITED`).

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

### 3.3 Storage Correctness & Fail-Closed Durability (`store.py`)
`ExamStore` runs SQLite in `PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA wal_autocheckpoint=4000;` behind a single serialized writer thread using per-operation `SAVEPOINT`s inside `BEGIN IMMEDIATE ... COMMIT` batches:
- **Zero `SQLITE_BUSY` Contention:** All concurrent client tasks submit futures to one writer queue; read queries (`GET_PAPER`, `RESUME` lookups) use thread-local WAL read connections.
- **Strict Idempotency:** `answers` keys rows by `(token, question_id, client_seq)`. Retries after lost `ACK`s return stored `ack_json` with `duplicate = True` without duplicating rows; post-`SUBMIT` `SAVE` calls are rejected with `ALREADY_SUBMITTED`.
- **Simulated `fsync` Failure Test:** `tests/test_store_and_session.py::test_failed_commit_sends_no_ack_and_preserves_state` injects a `sqlite3.OperationalError` at `COMMIT` time and verifies the server emits `ERR_INTERNAL` (**never `ACK`**) while `count_all_saved_answers()` stays `0` upon store recovery.
- **Bounded Queue Option:** Configuring `--max-write-queue` raises `WriteQueueFullError` -> immediate `ERR_BUSY` (`retry_after_ms`) rather than allowing silent queueing past client read timeouts.

---

## 4. Testbed Topology, Load Model & Statistical Method (`labnet/`, `loadgen/`)

`labnet/docker-compose.yml` creates five `internal: true` bridge subnets (`172.28.{10,20,30,40,50}.0/24`) interconnected solely by `exam-router` (`NET_ADMIN`), with CPU pinning (`cpuset`), `nofile = 65535`, `iptables` DNAT to `exam-server` (`172.28.10.10`), and SNAT masquerading all `clients-lab` hosts onto one shared NAT IP (`172.28.10.2`):

| Container Group | Population Share | `tc` Profile (`tbf` + `netem`) | Measured `ping` Avg RTT | Measured `iperf3` Throughput |
| :--- | :---: | :--- | :---: | :---: |
| `clients-lab` (NAT) | 50% | `100 Mbps`, `2 ms` delay, `0%` loss | `5.48 ms` | `92.4 Mbits/s` |
| `clients-hostel` | 30% | `10 Mbps`, `15 ms` delay, `0.1%` loss | `35.90 ms` | `13.3 Mbits/s` |
| `clients-mobile` | 20% | `2 Mbps`, `60 ± 20 ms` normal delay, `2%` loss | `132.15 ms` | `2.09 Mbits/s` (`34` retrans) |

All runtime hosts/containers (kernel, CPU, RAM, sysctls, and `tc`/`tcpdump`/`iperf3`/`iptables`/`hping3` versions) are logged in `SETTINGS.md`. Local 5-repeat runs compute 95% Student-$t$ confidence intervals ($df = 4$, $t_{0.975,4} = 2.7764$) and Jain's fairness indices via `experiments/process_results.py`, while Linux Docker runs collect `nstat`, `ss`, `/proc/net/dev`, `ps`, and `tcpdump` `.pcap` files under `data/pcaps/`.

---

## 5. Server Concurrency, Deadline Spike & Crash Recovery (`E1`, `E3`, `E5`)

### 5.1 `E1` — Three-Way Concurrency Comparison at `2,000` Clients (`V1`, `V2`, `V3`)
Because holding persistent idle sockets exposes completely different behavior from saturating fast RPC bursts, we ran and report **both** Linux Docker `2,000`-client benchmarks (`data/raw/docker_re_eval.json`) cleanly separated:

**Table 5.1a — Run A: Simultaneous Persistent Idle-Hold Resource Test (`3.5 s` autosave hold, `--mode full_exam`, `--max-in-flight 1024`, distinct seeds `1000/2000/3000`):**

| Server Model | Clients | Completed | Peak `estab` | Peak RSS (MB) | Peak FDs | Peak Threads | Request Errors | Primary Limiting Behavior |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| `V1 Threaded` | `100 / 500 / 1,000` | `100%` | `99 / 491 / 996` | `45.1 / 117.6 / 208.7` | `297–2,800` | `102–999` | `0` | Linear thread & stack growth |
| `V1 Threaded` | `2,000` | `2,000 / 2,000` | `2,000` | `440.55` | `5,771` | `1,742` | `761 BUSY` | `6.3x` `V3` RAM; `1,742` threads + `max_in_flight=1024` saturation |
| `V2 Pool (64)` | `100 / 500 / 1,000` | `100% / 100% / 91%` | `100 / 499 / 1,116` | `39.3 / 40.6 / 41.4` | `236–1,241` | `67` | `0 / 344 / 2,256` | Worker threads blocked sleeping on persistent sockets |
| `V2 Pool (64)` | `2,000` | **`896 / 2,000` (44.8%)** | `2,128` | `42.49` | `2,246` | `67` | **`7,313`** (`6,510` Timeout) | **Severe head-of-line queuing** behind `64` workers |
| **`V3 Asyncio`** | `100 / 500 / 1,000` | `100%` | `100 / 470 / 875` | `33.7 / 47.2 / 53.7` | `147–1,013` | `31–66` | `0` | Event loop + capped DB helper pool |
| **`V3 Asyncio`** | **`2,000`** | **`2,000 / 2,000`** | **`1,998`** | **`70.12`** | **`2,133`** | **`66`** | **`0` (`0.0%`)** | **Capped 64-thread executor + non-blocking socket I/O** |

**Table 5.1b — Run B: Back-to-Back Burst Throughput & Collision Root-Cause Audit (`2,000` clients, `--mode persistent`, `--autosave-interval 0`, `max_in_flight=2048`):**

| Test Configuration | Server Model | Completed | OK Records | Error Rate | Throughput | Error Breakdown |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| `v3_shared_seed42_repro` (`max_in_flight=1024`) | `V3 Asyncio` | `2,000 / 2,000` | `12,157` | `1.27%` (`157`) | `847.00 req/s` | `136 UnexpectedEOFError`, `21 ConnectionResetError` |
| `v1_threaded_distinct_seeds` (`1000/2000/3000`) | `V1 Threaded` | `2,000 / 2,000` | `12,000` | `0.0%` (`0`) | `703.19 req/s` | `{}` (higher thread context-switch cost lowers RPS) |
| `v2_pool64_distinct_seeds` (`1000/2000/3000`) | `V2 Pool (64)` | `2,000 / 2,000` | `12,000` | `0.0%` (`0`) | `827.87 req/s` | `{}` (short zero-think bursts release pool workers rapidly) |
| **`v3_distinct_seeds_2048`** (`1000/2000/3000`) | **`V3 Asyncio`** | **`2,000 / 2,000`** | **`12,000`** | **`0.0%` (`0`)** | **`842.70 req/s`** | **`{}` — best throughput + scales with idle sockets** |

**Key Diagnostic:** Our earlier Docker scaling run (`docker_e1_scale.json`) suffered `5,386` errors (`24%`) because all three containers inadvertently shared default `--seed 42`, creating duplicate `stu-42-XXXX` logins that triggered the server's 1-connection-per-token eviction (`UnexpectedEOFError`), reproduced cleanly in `v3_shared_seed42_repro`. Separating container seeds eliminated every error across all three models (`0.0%`), while Run A proves why `V2` fails under realistic persistent exam think-times (`44.8%` completion) and `V1` burns `6.3x` `V3`'s memory (`440.55 MB` vs. `70.12 MB`). Local 5-repeat 95% CI tests at 50 clients (`run_e1_e3_local.py`) show the same ranking: `V3` (`267.61 ± 69.86 req/s`, `p95 = 261.58 ms`) outperforms `V1` (`193.01 req/s`, `p95 = 519.31 ms`) and `V2` (`142.48 req/s`, `p95 = 1,054.94 ms`).

![E1 Concurrency Comparison](../figures/e1_concurrency.png)

### 5.2 `E3` — `5 s` Deadline `SUBMIT` Spike (`2,000` Pre-Authenticated Clients)
Using a pre-login barrier (`loadgen/runner.py`) so all `2,000` students enter the `5 s` submission window simultaneously (`docker_re_eval.json`):

| Flush Policy & Queue Config | Target Clients | Submitted | Server `SUBMIT` Span | Client Spike Elapsed | `SUBMIT p95` | Errors & Root Cause |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`group_commit`** (`5 ms, batch=512`) | `2,000` | **`2,000 / 2,000`** | **`7.499 s`** | **`5.834 s`** | **`47.44 ms`** | **`0` errors — meets `< 10 s` target** |
| `per_save` (`max_write_queue=24`, `in_flight=64`) | `2,000` | **`526 / 2,000`** | `6.329 s` | `7.533 s` | `376.88 ms` | `9,298` fast `BUSY`, **`0` `TimeoutError`s** (fails 2,000 target cleanly via backpressure) |
| `per_save` (`max_write_queue=128`, `in_flight=2048`) | `2,000` | `2,000 / 2,000` | `10.669 s` | `10.392 s` | `448.50 ms` | `1,194` `TimeoutError`s (`>10 s`; misses `< 10 s` target) |
| `per_save` (`unbounded queue`) | `2,000` | **`0 / 2,000`** | Timed out | `51.08 s` | — | Queue wait exceeds `10 s` client timeout; complete collapse |
| `per_save` (`500` spike, `q=128`) | `500` | **`500 / 500`** | **`5.116 s`** | `5.388 s` | `363.54 ms` | **`0` errors** inside physical `fsync` limit (`~98–187 submits/s`) |

**Honest Evaluation:** `per_save` (`1 fsync` per commit) physically saturates at ~`100–190` commits/s on WSL2 virtual storage and **does not meet the `< 10 s` deadline target for `2,000` concurrent submits** without timing out or shedding excess load (`526/2,000` via fast `BUSY`). `group_commit` (`batch=512`, `5 ms`) satisfies `< 10 s` (`7.499 s` server span, `5.834 s` client spike, `0` errors), though draining spills `~0.8–2.5 s` past the `5.0 s` arrival interval. Local 5-repeat CI runs (`80` submits, `run_e1_e3_local.py`) likewise confirm `group_commit + TCP_NODELAY` (`273.27 ± 42.41 /s`, `p95 = 109.39 ms`) beats `per_save` (`119.38 /s`, `p95 = 446.29 ms`).

![E3 Deadline Spike](../figures/e3_deadline_spike.png)

### 5.3 `E5` — Disconnections & `SIGKILL` Crash Recovery
Inside Docker (`docker_e3_e5.json`), `200` students acknowledged `600` saves (`ACKED_600`) immediately before `kill -9` killed `server_async.py`. Restarting on `/data/exam_eval.db` recovered **`200 / 200` sessions (`LOST = 0`)**. Across 5-repeat local CI runs (`1,200` acknowledged saves across `per_save` and `group_commit`, plus `31` mid-exam `RESUME` storms per policy), lost and duplicate row counts were **`0` and `0`** (`RESUME` storm `p95 = 181.30 ms` for `per_save`, `289.43 ms` for `group_commit`).

![E5 Crash Recovery](../figures/e5_crash_recovery.png)

---

## 6. Network & Transport Evidence (`E2`, `E4`, `E6`, `E7`, `E8`)

### 6.1 `E2` — Login Burst Backlog Sweep & Linear-Then-Exponential SYN Retries
- **Kernel Backlog Sweep (`docker_e2_burst.json`, `2,000` logins):** At `somaxconn = 16, --backlog 16` (`5 s` burst), `nstat` captured **`1,036` `TcpExtListenOverflows`** and **`1,036` `TcpExtListenDrops`** (`ss -ltn Send-Q = 16`, `56` errors). Raising `somaxconn` to `128` (`10 s`) and `1024` (`60 s`) eliminated all kernel drops (**`0` overflows, `0` drops, `2,000/2,000` completed, `0` errors**). Local 5-repeat CI (`exp_e2_start_burst.py`): setup `p95` was `6.66 ± 3.50 ms` (`W=1s, backlog=8`) down to `4.48 ± 1.60 ms` (`W=3s, backlog=64`).
- **SYN Retransmission Capture (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` lines, `20` multi-retry chains):** Dropping returning `SYN-ACK`s at `exam-router` revealed exact Linux `6.18.58.1` behavior (`net.ipv4.tcp_syn_linear_timeouts = 4`): client `src_port 45512` sent initial `SYN` (`0.000 s`), four linear-timeout retries at **`+1.014 s`, `+1.024 s`, `+1.024 s`, `+1.024 s`, `+1.026 s` (`5.112 s` cumulative)**, and its first doubled retry **`+2.015 s` (`7.127 s` cumulative)**.

![E2 Start Burst](../figures/e2_start_burst.png)

### 6.2 `E4` — `TIME_WAIT` Placement & Persistent Reuse (`e4_time_wait.pcap`)
- Short-lived `per_request` bursts drove Docker `ss -s` server sockets to **`timewait 2,550`** (`330` handshakes in local CI: `286.0 ± 45.48` client-close and `297.8 ± 38.77` server-close peak `TIME_WAIT`). Persistent client-close (`e4_time_wait.pcap`, `1,109,268` bytes, `1,120` FINs initiated by `172.28.10.2`) kept Docker server **`timewait 0`** and cut TCP handshakes **`11x`** (`30` vs. `330`).

![E4 TIME_WAIT](../figures/e4_time_wait.png)

### 6.3 `E6` — Heterogeneous Latency, Fairness & Dead Peers (`e6_mobile_loss.pcap`)
- Local 5-repeat CI (`exp_e6_heterogeneous.py`, `60` clients) measured `lab p95 = 329.16 ± 43.25 ms`, `hostel p95 = 359.79 ± 48.51 ms`, `mobile p95 = 443.66 ± 51.37 ms`.
- **Fairness Clarification:** Comparing aggregate group throughput across `50% / 30% / 20%` population shares mathematically caps `jains_groups` at `0.8772` (`0.8838` observed); within each comparable network path (`jains_within_group`), fairness exceeds **`0.99`**, and per-client Jain's fairness is **`0.9981 ± 0.0004`**.
- **Keep-Alive & Lossy Mobile Traces:** Linux `ss -o` observed active kernel timers (`timer:(keepalive,57sec,0)`), while `read_timeout = 45 s` catches silent half-open drops `2.4x` faster than `110 s` tuned keep-alive (`1.503 s` measured at `1.5 s` timeout). On `clients-mobile` (`e6_mobile_loss.pcap`), `ss -tin` measured `cubic rto:408 rtt:141.418/46.74 ato:40 cwnd:7 ssthresh:7 bytes_retrans:243 retrans:0/1`.

![E6 Heterogeneous](../figures/e6_heterogeneous.png)

### 6.4 `E7` — Kernel Counters Prove SYN-Cookie Defense; Retry Masking vs. Zero-Retry Failure
Under `hping3 -S -p 9000 --flood` (`e7_syn_flood.pcap`, `216,024` bytes) with router `RST` suppression and tight listen queues (`somaxconn = 16`, `tcp_max_syn_backlog = 16`, `SYN_RECV = 18`), we tested both zero-retry clients and default 5-retry `full_exam` clients (`data/raw/docker_re_eval.json`):

| Scenario & Client Retry Policy | `SyncookiesSent` | `SyncookiesRecv` | `TCPReqQFullDrop` / `ListenDrops` | Legit Lab Completed | Legit Setup/Login `p95` |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `tcp_syncookies = 0`, **`max_retries = 0`** (`disconnect=0`) | `0` | `0` | **`136,078` / `136,078`** | **`0 / 50` (`0%`)** | `2,002.14 ms` (all fail) |
| `tcp_syncookies = 1`, **`max_retries = 0`** (`disconnect=0`) | **`39,317`** | **`50`** | **`0` / `0`** | **`50 / 50` (`100%`)** | **`108.80 ms`** (`0` errs) |
| `tcp_syncookies = 0`, `max_retries = 5` (`disconnect=5%`) | `0` | `0` | **`169,583` / `169,583`** | `49 / 50` (retries mask drops) | — |
| `tcp_syncookies = 1`, `max_retries = 5` (`disconnect=5%`) | **`81,866`** | **`52`** | **`0` / `0`** | `49 / 50` | — |

**Explanation:** When client-side retries are enabled (`max_retries = 5`), exponential backoff recovers across fleeting flood gaps so both `cookies=0` and `cookies=1` appear equal (`49/50`, with `1` unfinished client due to random `5%` disconnect simulation). Removing client retries proves the actual kernel mechanism cleanly: disabling SYN cookies drops `136,078` SYNs and blocks **`100%`** (`50/50`) of fresh legitimate connections, whereas enabling SYN cookies validates every legitimate client (`50/50` in `108.8 ms` `p95`) with `0` queue drops. On the application layer (`exp_e7_security.py`), `max_prelogin_per_ip = 600` achieved `100.0%` NAT success (`0` errors) vs. `39.09%` request errors (`96.67%` client success) under a naive cap of `5`.

![E7 Security](../figures/e7_security.png)

### 6.5 `E8` — `TCP_NODELAY`, Socket Buffers & `reno` vs. `cubic`
- **`TCP_NODELAY` & Buffers (`e8_nodelay_{on,off}.pcap`):** `TCP_NODELAY=0` triggered `54.2 ms` Delayed-ACK stalls (`ato:40`) raising `p95` from `464.27 ± 254.20 ms` to `564.14 ± 324.52 ms`. Oversized `256 KiB` buffers cut goodput (`92.43` vs `123.02 req/s`) vs. kernel autotuning (`ss -tm`: `rb131072, tb87040`).
- **Congestion Control:** WSL2 kernel `6.18.58.1` exposes only `reno` and `cubic` (`tcp_bbr` module unavailable). Comparing them across `30` `clients-mobile` flows (`2%` loss, `6` saves each) yielded nearly identical latencies: `cubic` (`mean 172.51 ms, p95 449.12 ms`) vs. `reno` (`mean 173.82 ms, p95 429.71 ms`) because short JSON exam RPCs finish within initial Slow Start windows (`cwnd = 10`).

![E8 TCP Tuning](../figures/e8_tcp_tuning.png)

---

## 7. Production Configuration, Measured Capacity & Analytical Check

**Recommended Server & Kernel Configuration:**
`python server_async.py --host 0.0.0.0 --port 9000 --db /data/exam.db --flush-policy group_commit --group-commit-ms 5 --group-commit-max-batch 512 --backlog 1024 --max-conns 2500 --max-prelogin-per-ip 600 --max-in-flight 2048 --prelogin-timeout 5.0 --read-timeout 45.0` with `somaxconn = 1024`, `tcp_max_syn_backlog = 2048`, `tcp_syncookies = 1`, `ulimit -n 65535`.

| Analytical Prediction (`analytical_a.py`, `analytical_b.py`) | Measured Linux Docker Observation |
| :--- | :--- |
| **Accept Queue:** `somaxconn >= 128` at `200 logins/s` (`0.40` queue) | `somaxconn=16` caused `1,036` overflows; `128` and `1024` caused `0` |
| **$M/M/1$ Spike (`400 / s`):** `per_save` ($\rho = 2.67$) saturates; `group` ($\rho = 0.40$) stable | Unbounded `per_save` `0/2,000`; `group_commit` `2,000/2,000` in `7.499 s` |
| **`TIME_WAIT` Limit:** `500/s` short-lived close fills `28,232` ports (`~30k`) | `per_request` peaked at `2,550` server `timewait`; persistent kept `0` |
| **Memory & FDs (`2,000` clients):** | **Measured `70.12 MB` RSS**, **`2,133` FDs**, `66` threads (`V3`) |
| **Network Bandwidth (`2,000` clients, `/proc/net/dev`):** | **Measured** `18.81 MB` (`10.94 MB` RX, `7.87 MB` TX) over `19.72 s` (`7.631 Mbps` compressed burst; `~1.0 Mbps` amortized over a `150 s` exam cycle) |

---

## 8. What Did Not Meet Target and Why

1. **`per_save` at `2,000` Deadline Submits (`5 s` Window):** Unbounded `per_save` collapsed (`0 / 2,000` timeouts), and bounded `per_save` (`--max-write-queue 24`) completed `526 / 2,000` via fast `BUSY` retries because single-writer `PRAGMA synchronous=FULL` `fsync()` throughput (`~100–190 /s` on WSL2 virtual disk) cannot physically commit `2,000` serial transactions in `< 10 s`. Using `group_commit` (`5 ms`, `batch=512`) solves this (`7.499 s` total), though queue draining still extends slightly beyond the `5.0 s` arrival window (`5.834 s` client spike / `7.499 s` server span).
2. **`V2` Thread-Pool Server (`pool = 64`) on Persistent Connections:** When `2,000` students hold idle TCP sockets (`3.5 s` interval), `V2` drops to `44.8%` completion (`896 / 2,000`, `6,510` timeouts) because synchronous `recv()` pins all `64` worker threads. Only `V3` (`asyncio`) achieves `0%` errors and `70.12 MB` RSS at `2,000` simultaneous sockets.
3. **`BBR` Congestion Control Unavailable:** WSL2 Linux kernel `6.18.58.1` omits the `tcp_bbr` kernel module (`tcp_available_congestion_control = reno cubic`), preventing a live `cubic` vs. `bbr` benchmark. We measured `reno` vs. `cubic` instead and documented the kernel limit explicitly.
4. **Flood Visibility Under Aggressive Client Retries & Process-Crash Boundary:** Under default `max_retries = 5`, legit clients masked `169,583` `SYN` queue drops (`49/50` in both cases), requiring a `max_retries = 0` isolated A/B test (`0/50` vs. `50/50`) to reveal the protection cleanly. Additionally, `E5` tests `SIGKILL` process recovery and a simulated `COMMIT` `OperationalError`, rather than physical disk controller power loss.

---

## 9. Verification Summary, Declaration & References

- **Automated Test Suite:** `python -m pytest -v` passes all **`26 / 26` tests** (`20` Member A unit/concurrency/`SIGKILL`/fsync-failure tests + `6` Member B load/CI/`labnet` tests).
- **References:** RFC 9293 (TCP), RFC 1122 (Delayed ACK & Keep-Alive), RFC 6298 (RTO), RFC 5681 (Congestion Control), RFC 4987 (SYN Cookies).
- **Tools & AI Assistance:** Python 3 (`socket`, `asyncio`, `sqlite3`, `pytest`), `numpy`/`scipy`/`matplotlib`/`psutil`, Docker Compose, `iproute2`, `iptables`, `tcpdump`, `iperf3`, `hping3`. AI coding assistance was used by both members for scaffolding and refinement; all source modules, `26` tests, local 5-repeat runs, and Linux Docker `2,000`-client captures were executed and verified directly by the group. Full commit/ethics breakdown: [D6_contribution_ethics.md](D6_contribution_ethics.md).
