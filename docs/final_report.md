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
| Start-of-exam login (`E2`, `2,000` in `60 s`) | `p95 < 2 s`, `< 0.5%` failures | **`2,000.0 ± 0.0`**, `login_p95 =` **`647.40 ± 213.72 ms`** (`0.0 ± 0.0` overflows/drops at `1024`) | Met |
| Concurrent scale (`E1`, `2,000` sockets) | Low RAM, CPU, FD budget | `V3`: **`2,000.0 ± 0.0`**, **`68.44 ± 0.91 MB` RSS** (`5.5x` less than `V1`), `66` threads, **`0.0` errors** | Met |
| Deadline spike (`E3`, `2,000` in `5 s`) | All ACKed **`< 10 s`**, `0` lost | Default `group_commit`: **`2,000.0 ± 0.0`** in **`5.253 ± 0.464 s`** (`0` errs); `per_save` fails `2,000` | Met with conditions |
| Durability under `SIGKILL` (`E5`) | **`0`** lost / duplicate answers | **`200 / 200`** recovered (`LOST=0`) in Docker; **`1,200 / 1,200`** (`0` lost, `0` dup) local CI | Met |
| Comparable-path fairness (`E6`) | Jain's index `>= 0.9` | Docker `5`-repeat CI (`200` clients): **`0.9977–0.9982`** within-path; **`0.9979 ± 0.0004`** per-client | Met |
| SYN-flood NAT protection (`E7`) | Legit NAT stays usable | Controlled `somaxconn=16` + router `RST` drop + `max_retries=0`: **`50.0 ± 0.0`** vs **`0.0 ± 0.0 / 50`** | Met with conditions |

---

## 2. Transport-Layer Background & Kernel Mechanics

Five RFC mechanisms directly govern exam-server stability and tail latency:

1. **TCP Handshake Queues & `TIME_WAIT` Placement (RFC 9293):**  
   Linux splits listening socket buffering into a half-open `SYN_RECV` queue (`net.ipv4.tcp_max_syn_backlog`) and a completed accept queue (`min(backlog, net.core.somaxconn)`). Once connected, whichever peer initiates the active `FIN` close enters `TIME_WAIT` for `2MSL` (`60 s` hardcoded in Linux) to drain delayed duplicate segments and acknowledge retransmitted `FIN`s (`RFC 9293 Section 3.5`). Because `net.ipv4.tcp_fin_timeout` tunes only `FIN-WAIT-2` rather than `TIME_WAIT`, our protocol keeps one persistent TCP connection per student and uses **client-first close** after `SUBMIT ACK` to keep server `TIME_WAIT` sockets at zero.

2. **Nagle's Algorithm, Delayed ACK & Keep-Alive (RFC 1122):**  
   Delayed ACKs (`ato: 40 ms` in Linux) defer empty acknowledgments to piggyback on reply data. Paired with Nagle's algorithm, consecutive small TCP writes stall for `40 ms+` waiting on the peer's delayed ACK unless `TCP_NODELAY = 1` disables Nagle (`RFC 1122 Section 4.2.3.4`). Separately, TCP keep-alive probes default to `7,200 s` idle (`RFC 1122 Section 4.2.3.6`); tuned probes (`60 + 10 x 5 = 110 s`) still trail application `HEARTBEAT`s (`15 s`, `read_timeout = 45 s`) for dead-peer cleanup.

3. **SYN Retransmission Timers (RFC 6298 vs. Linux 6.18 Behavior):**  
   Classic RFC 6298 initializes `RTO = 1 s` and doubles it exponentially (`1 s, 2 s, 4 s, ...`, cumulative `~1, 3, 7 s`). Modern Linux kernels introduce `net.ipv4.tcp_syn_linear_timeouts` (verified **`= 4`** inside our `Linux 6.18.58.1` Docker containers alongside `tcp_syn_retries = 6` and `tcp_rto_min_us = 200000`), emitting **linear `~1.02 s` SYN retries (`[1.0, 2.0, 3.0, 4.0, 5.0 s]`) before doubling (`7.0 s`)**. Our `data/pcaps/e2_syn_retrans.pcap` capture directly observes this exact sequence (`+1.014 s` .. `+1.026 s` through `5.112 s`, then `+2.015 s` -> `7.127 s`), and `experiments/analytical_b.py` now models `linear_timeouts=4` explicitly.

4. **Congestion Control Under Wireless Loss (RFC 5681):**  
   Loss-based congestion control (`cubic`, `reno`) treats random packet drops (`1.5%–2%`) as congestion, halving `cwnd`/`ssthresh` (`rto = 408 ms` via `ss -tin`). In our lossy Docker tests (`1.5%–2%` loss, `120 ms` RTT), Mathis bounds steady `cwnd` near `~10 MSS` inside `CUBIC`'s TCP-friendly region, producing overlapping 95% CIs between `cubic` and `reno` (**no statistically significant difference**).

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

![Protocol State Machine & Recovery Sequence](../figures/protocol_flows.png)

### 3.3 Storage Correctness & Fail-Closed Tests (`store.py`)
`ExamStore` runs SQLite behind one writer thread (`PRAGMA wal_autocheckpoint=4000;`), keeping thread-local read connections for `GET_PAPER`/`RESUME`, keying `answers` on `(token, question_id, client_seq)` for idempotency, and refusing writes after `SUBMIT` (`ALREADY_SUBMITTED`). Fault-injection test `test_failed_commit_sends_no_ack_and_preserves_state` raises an `OperationalError` on `COMMIT` and verifies the server returns `ERR_INTERNAL` (**never `ACK`**) with zero persisted partial state.

---

## 4. Testbed Topology, Load Model & Statistical Rigor (`labnet/`, `loadgen/`)

`labnet/docker-compose.yml` isolates six CPU-pinned containers (`nofile = 65535`) across five `internal: true` bridges interconnected solely via `exam-router` (`NET_ADMIN`), with `iptables` DNAT to `exam-server` (`172.28.10.10`) and SNAT masquerading all `clients-lab` hosts onto one shared NAT IP (`172.28.10.2`):

![System Architecture & 6-Container Docker Network Topology](../figures/architecture_topology.png)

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

**Why `V3` Wins on Resource Efficiency & Stability:** Under realistic persistent sessions (Table 5.1a), `V2 Pool (64)` drops `40%` of students (`1,201/2,000`) because sleeping TCP sockets pin worker threads head-of-line. Tuning `V2` to `pool = 256` restores `2,000/2,000` completion, yet still incurs `762.2 ± 115.7` retry errors and lower throughput (`441.28 ± 18.03` vs. `V3`'s `768.48 ± 188.91 req/s`) at higher RAM (`81.45` vs. `68.44 MB`). Between `V3` and `V1`, throughput 95% CIs overlap (`768.48 ± 188.91` vs. `645.81 ± 110.95 req/s`); **`V3`'s decisive, statistically separated advantages are `5.5x` lower RAM (`68.44 ± 0.91` vs. `374.99 ± 18.29 MB`), `21.9x` fewer threads (`66` vs. `1,445.6 ± 337`), `2.4x` fewer FDs (`2,132` vs. `5,052`), and `0.0` errors across all 5 repeats**. Fixing shared `seed=42` collisions and equalizing `max_in_flight=2048` also eliminated the earlier `761 BUSY` / `24%` error artifacts. *(Local 5-repeat 50-client CI: `V3` `267.61 req/s` > `V1` `193.01` > `V2` `142.48`.)*

**Table 5.1c — `E1` 2,000-Client Server CPU Utilization & `SAVE` Latency Breakdown (5-Repeat Docker 95% CIs, `data/raw/docker_missing_evidence.json`):**

| Server Model | Completed | CPU Time (`s`, `/proc/stat`) | Server `%CPU` (`1`-core eq.) | `SAVE p50` (`ms`) | `SAVE p95` (`ms`) | `SAVE p99` (`ms`) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` | `1,796.6 ± 503.3` | **`10.34 ± 1.59`** | `57.56 ± 6.72%` | `2,904.4 ± 1,702` | `5,308.9 ± 3,415` | **`6,226.0 ± 3,300`** |
| `V2 Pool (256)` | `2,000.0 ± 0.0` | `7.54 ± 0.83` | `41.78 ± 7.56%` | `499.4 ± 143.7` | `1,227.4 ± 234.8` | `1,690.6 ± 272.0` |
| **`V3 Asyncio`** | **`2,000.0 ± 0.0`** | `8.34 ± 0.56` | `63.14 ± 7.11%` (`910.4 req/s`) | `1,357.1 ± 450.2` | `2,082.8 ± 723.4` | `2,281.6 ± 733.5` |

![E1 Concurrency Comparison](../figures/e1_concurrency.png)

### 5.2 `E3` — `5 s` Deadline `SUBMIT` Spike (5-Repeat `2,000`-Submit Docker CIs)
Using the pre-login barrier in `loadgen/runner.py`, both durable policies ran **5 seeded repeats at `2,000` concurrent `SUBMIT`s** (`5 s` arrival spread, `docker_5repeat_ci.json`, supplemented by `docker_re_eval.json`):

| Flush Policy (`5` Repeats Docker / Single Run) | Target Clients | Submitted (`mean ± 95% CI`) | Server `SUBMIT` Span (`s`) | Client Spike (`s`) | `SUBMIT p95` (`ms`) | Rate / Behavior |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`group_commit` (`batch=512`, default, 5 repeats)** | `2,000` | **`2,000.0 ± 0.0`** | **`5.253 ± 0.464`** (`4.95–5.78`) | **`5.413 ± 0.358`** | **`56.81 ± 30.67`** | **`382.25 ± 32.67 /s`, `0.0` errors (< 10 s)** |
| `per_save` (`max-write-queue 24`, `in_flight 64`, 5 repeats) | `2,000` | **`532.4 ± 33.6`** | `6.322 ± 0.457` | `7.742 ± 0.790` | `402.78 ± 129.52` | `84.63 ± 11.29 /s`, `9,498` fast `BUSY`, `0` timeouts |
| `per_save` (`unbounded`, single run) | `2,000` | `0 / 2,000` | Timed out | `51.08` | — | Exceeds `10 s` client read timeout |
| `per_save` (`q=128`, `500` submits, single run) | `500` | `500 / 500` | `5.116` | `5.388` | `363.54` | Clean within single-writer `fsync` limit |
| `group_commit` (`TCP_NODELAY=True`, 5 repeats) | `2,000` | `2,000.0 ± 0.0` | `7.241 ± 2.524` | `~7.4` | `478.48 ± 423.22` | `p99 = 798.04 ± 456.40 ms` (`294.81 /s`) |
| `group_commit` (`TCP_NODELAY=False`, 5 repeats) | `2,000` | `2,000.0 ± 0.0` | `7.280 ± 2.626` | `~7.4` | `358.80 ± 232.92` | `p99 = 636.54 ± 451.49 ms` (`292.98 /s`, overlaps) |

*(Note: WSL2 virtualized disk `ext4`/9p I/O limits serial `synchronous=FULL` `per_save` commits to `~85–190 /s`; bare-metal NVMe with lower `fsync` latency would shift that ceiling higher. Comparing `TCP_NODELAY` On vs. Off across `5` repeats of the single-RPC `2,000`-submit spike shows overlapping 95% CIs (`p99`: `798.0 ± 456.4 ms` vs. `636.5 ± 451.5 ms`), confirming the deadline spike is SQLite-flush bound rather than Nagle-bound, unlike multi-RPC `E8` sessions.)*

![E3 Deadline Spike](../figures/e3_deadline_spike.png)

### 5.3 `E5` — Disconnections & `SIGKILL` Crash Recovery
In Docker (`docker_e3_e5.json`), `200` students acknowledged `600` saves (`ACKED_600`) immediately before `kill -9` terminated `server_async.py`. Restarting on `/data/exam_eval.db` recovered **`200 / 200` sessions (`LOST = 0`)**. Across 5-repeat local CI runs (`1,200` acknowledged saves across `per_save` and `group_commit`, plus `31` mid-exam `RESUME` storms per policy), lost and duplicate row counts were **`0` and `0`**.

![E5 Crash Recovery](../figures/e5_crash_recovery.png)

---

## 6. Network & Transport Evidence (`E2`, `E4`, `E6`, `E7`, `E8`)

### 6.1 `E2` — Login Burst Backlog Sweep (5-Repeat Docker CI) & SYN Retransmissions
- **5-Repeat Kernel Backlog & `60 s` Burst Sweep (`2,000` logins, `docker_e2_e4_e6_e8_ci.json` & `docker_missing_evidence.json`):** At `somaxconn = 16, --backlog 16` (`5 s` burst), `nstat` measured **`764.8 ± 417.3` `TcpExtListenOverflows`** and **`764.8 ± 417.3` `TcpExtListenDrops`** (`188.6 ± 199.7` retry errors; single run peaked at `1,036`, `ss -ltn Send-Q = 16`). At `somaxconn = 1024, --backlog 1024` under **both `10 s` and full `60 s` exam arrival windows (`5` repeats each)**, all runs recorded **`2,000.0 ± 0.0` completed and `0.0 ± 0.0` overflows, drops, and errors**; the `60 s` login burst achieved **`setup_p95 = 146.15 ± 4.70 ms`** and **`login_p95 = 647.40 ± 213.72 ms`** (`432.67–821.60 ms`, well under `< 2 s`). Local 5-repeat CI (`exp_e2_start_burst.py`) confirmed `6.66 ± 3.50 ms` (`backlog=8`) vs. `4.48 ± 1.60 ms` (`backlog=64`).
- **SYN Retransmission Capture (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` lines, `20` multi-retry chains):** Dropping returning `SYN-ACK`s at `exam-router` revealed Linux `6.18.58.1` (`net.ipv4.tcp_syn_linear_timeouts = 4`): client `src_port 45512` transmitted `SYN` (`0.000 s`), four linear retries through **`5.112 s`** (`+1.014, +1.024, +1.024, +1.024, +1.026 s`), and its first doubled step **`+2.015 s` (`7.127 s` cumulative)**.

![E2 Start Burst](../figures/e2_start_burst.png)

### 6.2 `E4` — `TIME_WAIT` Placement & Persistent Reuse (`5`-Repeat Docker CI + `e4_time_wait.pcap`)
Across `5` Docker repeats (`40` clients × `4` saves, `docker_e2_e4_e6_e8_ci.json`), `persistent_client_close` executed **`40.0 ± 0.0` handshakes** (`0.0 ± 0.0` server `TIME_WAIT`, `40.0 ± 0.0` client `TIME_WAIT`), whereas `per_request` modes executed **`280.0 ± 0.0` handshakes (`7.0x` higher SYN/port churn)** and accumulated `269.2 ± 21.6` client `TIME_WAIT` sockets (`per_request_server_close` had `0.0` server `TIME_WAIT` here because `loadgen` closes actively right after receiving responses; under rapid unthrottled bursts in `docker_captures_detail.json`, server `ss -s` peaked at **`timewait 2,550`** vs. `0` persistent, while `e4_time_wait.pcap` (`1,109,268` bytes, `1,120` FINs) confirms client `172.28.10.2` emits `FIN` first). Furthermore, live Docker sysctl A/B testing (`SERVER_FIN_TIMEOUT=15` vs. `60` in `docker_missing_evidence.json` on `15` orphaned half-closed connections) proves `net.ipv4.tcp_fin_timeout` governs **`FIN-WAIT-2` (`15 -> 0` vs. `15 -> 15` at `t=22 s`)**, while `TIME_WAIT` remains at **`1,532` sockets** at `t=22 s` (`60 s` hardcoded `2MSL`).

![E4 TIME_WAIT](../figures/e4_time_wait.png)

### 6.3 `E6` — Heterogeneous Fairness, Latency & Dead Peers (`5`-Repeat Docker `tc`+NAT CI)
Across `5` repeats of `200` mixed students (`100` lab, `60` hostel, `40` mobile, `slow_ratio=2%` so `196.0 ± 0.0` non-Slowloris clients finish) inside real `tc`+NAT Docker (`docker_e2_e4_e6_e8_ci.json`):
- **Within-Path & Per-Client Fairness (`>= 0.9` Met):** `jains_lab = 0.9980 ± 0.0010`, `jains_hostel = 0.9977 ± 0.0008`, `jains_mobile = 0.9982 ± 0.0016`, `jains_per_student_across_groups = 0.9999 ± 0.0001`, `jains_clients = 0.9979 ± 0.0004` (while unweighted aggregate `jains_groups = 0.8769 ± 0.0029` simply mirrors `50%/30%/20%` group sizes).
- **Group `p95` Latency (`tc`+NAT Docker vs. Local CI):** Docker 200-client `5`-repeat means ordered `lab` (`511.45 ± 798.09 ms`) < `hostel` (`588.32 ± 801.17 ms`) < `mobile` (`863.22 ± 775.71 ms`, reflecting `1` tail-jitter outlier run out of `5`; median/local 60-client CI was `329.16 ± 43.25`, `359.79 ± 48.51`, `443.66 ± 51.37 ms`).
- **Keep-Alive & Mobile Loss (`e6_mobile_loss.pcap`):** Linux `ss -o` observed active keepalive timers (`57sec`), `read_timeout = 45 s` catches half-open drops `2.4x` faster than `110 s` keepalive (`1.503 s` at `1.5 s` timeout), and `ss -tin` recorded mobile loss cutting `cwnd: 7, ssthresh: 7, rto: 408`.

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

### 6.5 `E8` — `TCP_NODELAY`, Socket Buffers & Congestion Control (`cubic` vs. `reno`, 5-Repeat CIs)
- **`TCP_NODELAY` & Buffers (`e8_nodelay_{on,off}.pcap`):** Disabling `TCP_NODELAY` caused `54.2 ms` Delayed-ACK stalls (`ato:40`, `p95 = 564.14` vs. `464.27 ms`); oversized `256 KiB` socket buffers degraded goodput (`92.43` vs. `123.02 req/s`) compared to kernel autotuning (`ss -tm`: `rb131072, tb87040`).
- **Congestion Control Comparison (2 Mbps Mobile Queue vs. 100 Mbps Fat-Pipe `cwnd` Regime):** WSL2 kernel `6.18.58.1` supports only `reno` and `cubic` (`tcp_bbr` kernel module unavailable; `BBR` was not tested). Both multi-MSS regimes gave **no statistically significant difference between `cubic` and `reno`** (all 95% CIs overlap):

| Benchmark Regime (`5` Docker repeats each) | `cubic` Goodput / Latency (`mean ± 95% CI`) | `reno` Goodput / Latency (`mean ± 95% CI`) | Physical Interpretation |
| :--- | :---: | :---: | :--- |
| **Mobile `2 Mbps` (`25 × 72 KB`, `2%` loss)** | `1,293.40 ± 97.01 kbps` (`p95 = 9.55 ± 0.21 s`) | `1,283.55 ± 68.62 kbps` (`p95 = 10.29 ± 0.80 s`) | `25` flows saturate shared `2 Mbps` `tbf` pipe (`~8.5 s` queue) |
| **Fat-Pipe `100 Mbps` (`2 × 960 KB`, `120 ms` RTT, `1.5%` loss)** | `1,422.73 ± 140.53 kbps` (`11.62 ± 1.52 s`) | `1,358.14 ± 164.33 kbps` (`12.00 ± 1.29 s`) | Even unthrottled, `1.5%` loss bounds Mathis `cwnd` near `~10 MSS` (CUBIC TCP-friendly zone) |

![E8 TCP Tuning](../figures/e8_tcp_tuning.png)

---

## 7. Production Configuration, Analytical Validation & Capacity Model

**Recommended Command & Kernel Sysctls (`group_commit` default):**
`python server_async.py --host 0.0.0.0 --port 9000 --db /data/exam.db --flush-policy group_commit --group-commit-ms 5 --group-commit-max-batch 512 --backlog 1024 --max-conns 2500 --max-prelogin-per-ip 600 --max-in-flight 2048 --prelogin-timeout 5.0 --read-timeout 45.0` with `somaxconn = 1024`, `tcp_max_syn_backlog = 2048`, `tcp_syncookies = 1`, `ulimit -n 65535`.

### 7.1 Little's Law ($L = \lambda W$), Queue Sizing & Load-Latency Curves (`analytical_a.py`, `analytical_b.py`)

1. **Separate SYN Queue vs. Accept Queue Sizing (`2,000` Logins, Weighted $\overline{\text{RTT}} = 38.2\ \text{ms}$, Accept Service $= 2.0\ \text{ms}$):**
   Treating `SYN_RECV` ($L_{\text{SYN}} = \lambda \cdot \overline{\text{RTT}}$) and completed accept buffering ($L_{\text{accept}} = \lambda \cdot W_{\text{accept}}$) separately captures half-open RTT residency (`20x` longer than `accept()` dequeue latency) and directly sizes kernel parameters (`analytical_a.py`):
   - **`60 s` Burst ($\lambda = 33.33\ \text{s}^{-1}$):** $L_{\text{SYN}} = 1.273$ (`rec tcp_max_syn_backlog >= 256`), $L_{\text{accept}} = 0.07$ (`rec somaxconn >= 128`) -> Observed: `0.0` drops (`somaxconn=1024`), `setup_p95 = 146.15 ms`.
   - **`10 s` Burst ($\lambda = 200.0\ \text{s}^{-1}$):** $L_{\text{SYN}} = 7.64$ (`>= 256`), $L_{\text{accept}} = 0.40$ (`>= 128`) -> Observed: `0` drops at `somaxconn=128/1024`.
   - **`5 s` Tight Burst ($\lambda = 400.0\ \text{s}^{-1}$):** $L_{\text{SYN}} = 15.28$ (`>= 489` with `2x` retry factor), $L_{\text{accept}} = 0.80$ -> Observed: `somaxconn=16` micro-bursts still hit **`764.8 ± 417.3` overflows** (single peak `1,036`), confirming why `somaxconn=1024` is mandatory against sub-second burst clustering.

2. **Little's Law ($L = \lambda W$) — Predicted vs. Observed In-Flight Concurrency & Latency Across Loads:**

| Workload / Server Model (`5`-Repeat Docker) | Throughput $\lambda$ (`req/s`) | Predicted $W$ (`ms`) | Measured Mean $W$ (`ms`) | Little's Law $L_{\text{pred}} = \lambda W$ | Observed In-Flight / Sockets |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`E1` Burst `V3 Asyncio`** (`2,000` clients) | `723.40` | `1.25` (db) + net | `1,224.68` (RTT + q) | **`885.9` concurrent RPCs** | `1,993.4 ± 17.6` live TCP sockets |
| **`E1` Burst `V2 Pool (256)`** (`2,000` clients) | `504.76` | Head-of-line queue | `1,278.29` | **`645.2` RPCs** (`256` active) | `259` threads (`1,799.6` sockets) |
| **`E1` Burst `V1 Threaded`** (`2,000` clients) | `403.34` | Lock/context contention | `2,737.34` | **`1,104.1` active RPCs** | `1,445.6 ± 337` OS threads (`375 MB`) |
| **Steady `M/M/1` (`group`, $\lambda=200\ \text{s}^{-1}$)** | `200.00` | `1.25` ($\rho = 0.20$) | `< 50 ms` local | `L = 0.25` queued DB ops | `1.043 Mbps` wire BW (`4.84 MB / 37.2 s`) |
| **`E3` Spike (`group`, $\lambda=382\ \text{s}^{-1}$)** | `382.25` | `1.62` ($\rho = 0.38$, db) | `56.81 ± 30.67` (`p95`) | `L_db = 0.62` batches | `2,000.0 ± 0.0` ACKed in `5.253 s` |
| **`E3` Spike (`per_save`, $\mu=150\ \text{s}^{-1}$)** | `84.63` (capped) | **UNSTABLE** ($\rho = 2.55$) | `402.78` (`q=24` `p95`) | Unbounded queue collapses | `0/2,000` unbounded; `532.4/2,000` (`q=24`) |

3. **Updated Linux `6.18.58.1` SYN Loss Model (`analytical_b.py`):** Replacing RFC 6298's pure `[1, 3, 7 s]` schedule with Linux `tcp_syn_linear_timeouts = 4` (`[1.0, 2.0, 3.0, 4.0, 5.0, 7.0 s]`) yields `E[setup] = 140.41 ms` (`p99 = 1,120.0 ms`, vs. RFC `140.83 ms`) on `mobile` (`2%` loss) and `141.11 ms` (vs. `154.99 ms`) on `10%` burst drop, while accurately matching `e2_syn_retrans.pcap`.

4. **Measured Footprint at Scale (`2,000` Live Students):** `V3` consumes **`68.44 ± 0.91 MB` RSS**, **`2,132.0 ± 18.7` FDs**, **`66` threads**, **`8.34 ± 0.56 s` CPU** (`63.1%` 1-core), and **`1.043 Mbps`** aggregate wire bandwidth (`0.791` RX + `0.252` TX Mbps).

---

## 8. What Did Not Meet Target and Why

1. **`per_save` at `2,000` Deadline Submits:** Unbounded `per_save` collapsed (`0/2,000` timeouts) and bounded `per_save` (`q=24`) submitted `532.4 ± 33.6 / 2,000` (`p95 = 402.78 ms`) because single-writer `PRAGMA synchronous=FULL` `fsync()` on WSL2 virtual storage sustains only `~85–190` serial commits/s. Consequently, we switched the default CLI policy to `group_commit` (`batch=512`), which retains identical pre-`ACK` `synchronous=FULL` durability while meeting the `< 10 s` target across all 5 repeats (`5.253 ± 0.464 s`).
2. **`V2` Thread Pool (`pool = 64`) on Persistent Sockets:** Idle persistent connections saturate 64 blocking worker threads (`60.1%` completion, `6,294.6` errors). Raising `pool = 256` restores `100%` completion but still yields `762.2` retry errors and `441.28 req/s` vs. `V3`'s `68.44 MB` / `66`-thread footprint (`0` errors; throughput CIs vs. `V1` overlap).
3. **`BBR` Untested & `cubic` vs. `reno` Equivalence:** WSL2 kernel `6.18.58.1` omits `tcp_bbr`, so `BBR` was not tested (a bare-metal/cloud Linux VM with `tcp_bbr` is required). Across both `2 Mbps` mobile (`2%` loss) and `100 Mbps` fat-pipe (`120 ms` RTT, `1.5%` loss) multi-MSS 5-repeat Docker CIs, `cubic` and `reno` showed no statistically significant difference due to `~10 MSS` loss-limited `cwnd` bounds.
4. **Hardware Power-Loss, `fsync` Virtualization & Controlled Flood Boundaries:** `E5` verified `SIGKILL` process crashes and simulated `COMMIT` failure (`OperationalError`), while `fsync` timings reflect WSL2 virtual disks rather than bare-metal NVMe drives; `E7` proves kernel SYN cookies under controlled `somaxconn=16` + router `RST` drop + `max_retries=0` (`p95 = 162.97 ± 130.59 ms` cookies-on), whereas `max_retries=5` masks queue drops cleanly (`49/50`).

---

## 9. Verification Summary, Declaration & References

- **Automated Tests:** `python -m pytest -v` passes all **`27 / 27` tests** (`21` Member A tests including `tests/test_demo_ui.py` and `test_failed_commit_sends_no_ack_and_preserves_state` + `6` Member B tests in `tests/test_member_b.py`).
- **References:**
  1. Eddy, W. (2022). *Transmission Control Protocol (TCP)*, **RFC 9293** (TCP states, `TIME_WAIT` 2MSL, handshake queues).
  2. Braden, R. (1989). *Requirements for Internet Hosts — Communication Layers*, **RFC 1122** (Section 4.2.3.4 Nagle/Delayed ACK; Section 4.2.3.6 Keep-Alive).
  3. Paxson, V., Allman, M., Chu, J., & Sargent, M. (2011). *Computing TCP's Retransmission Timer*, **RFC 6298**.
  4. Allman, M., Paxson, V., & Blanton, E. (2009). *TCP Congestion Control*, **RFC 5681** & Ha, S., Rhee, I., & Xu, L. (2008). *CUBIC: A New TCP-Friendly High-Speed TCP Variant*, ACM SIGOPS OSR.
  5. Eddy, W. (2007). *TCP SYN Flooding Attacks and Common Mitigations*, **RFC 4987** (Stateless SYN cookies).
  6. Jain, R., Chiu, D., & Hawe, W. (1984). *A Quantitative Measure of Fairness and Discrimination for Resource Allocation in Shared Computer Systems*, DEC Research Report TR-301.
  7. Stevens, W. R., Fall, K. R. (2011). *TCP/IP Illustrated, Vol. 1: The Protocols* (2nd ed.), Addison-Wesley.
  8. Linux Kernel Documentation. *Networking `ip-sysctl.rst`* (`somaxconn`, `tcp_max_syn_backlog`, `tcp_syn_linear_timeouts`, `tcp_fin_timeout`, `tcp_syncookies`).
  9. Hipp, D. R. (SQLite Consortium). *Write-Ahead Logging (`WAL`) and `PRAGMA synchronous=FULL`* Architecture Specification.
- **Tools & AI Assistance:** Python 3, `pytest`, `numpy`/`scipy`/`matplotlib`/`psutil`, Docker Compose, `iproute2`, `iptables`, `tcpdump`, `iperf3`, `hping3`. AI coding assistance helped scaffold and refine code, scripts, and report text; both members independently ran, inspected, and verified all `27` tests, 5-repeat benchmarks, and Docker captures. Ethics & commit breakdown: [D6_contribution_ethics.md](D6_contribution_ethics.md); viva guide: [viva_prep.md](viva_prep.md).
