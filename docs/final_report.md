# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Course:** CSC340 Computer Networks — Assignment 3  
**Team:** Member A (`areeshabadar-29`) & Member B (`Aleesha-786`)  
**Environment:** 6-container Linux Docker Compose (`Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`) + Python 3.12/3.13 (`asyncio`, SQLite `WAL`)  
**Repository:** `https://github.com/areeshabadar-29/Online-exam-server.git`

---

## 1. Introduction & Design Targets

A synchronous university exam places **2,000 concurrent students** behind mixed campus NAT, residential broadband, and lossy cellular links onto a single server. Beyond steady auto-saving, the server must absorb a start-of-exam login burst, survive abrupt process termination (`SIGKILL`) without losing any acknowledged answer, complete a `5 s` deadline `SUBMIT` spike within `10 s`, and preserve campus NAT access during SYN floods.

**Priority Order:** Durability & Integrity > Legitimate User Availability (including NAT) > Security > Latency > Resource Cost.

| Metric | Target | Achieved Solution & Verified Linux Result |
| :--- | :--- | :--- |
| Login burst (`2,000` in `60 s`) | `p95 < 2 s`, `< 0.5%` failure | `2,000 / 2,000` completed with `0` errors (`somaxconn=1024`, `tcp_syncookies=1`) |
| `E1` concurrency at `2,000` clients | Minimal RAM/FD footprint | `V3 Asyncio`: `1,998` simultaneous sockets, **`70.12 MB` RSS**, `2,133` FDs, `66` threads, `0%` errors |
| Deadline spike (`2,000` in `5 s`) | ACKed `< 10 s`, `0` lost | `group_commit` (`5 ms`, `batch=512`): **`2,000 / 2,000` in `7.499 s`** (`p95 = 47.44 ms`) |
| Crash durability (`SIGKILL`) | **`0`** lost / duplicate answers | SQLite `WAL` (`synchronous=FULL` before `ACK`): `200 / 200` Docker & `1,200 / 1,200` local, `0` lost |
| Comparable-path fairness | Jain's index `>= 0.9` | Within-path fairness `> 0.99`; per-client index `0.9981 ± 0.0004` |

---

## 2. Transport-Layer Principles Applied

1. **Dual Listen Queues & `TIME_WAIT` (RFC 9293):** Linux maintains separate `SYN_RECV` (`tcp_max_syn_backlog`) and completed accept (`min(backlog, somaxconn)`) queues. When an active close sends `FIN` first, that endpoint holds the 4-tuple in `TIME_WAIT` for `2MSL` (`60 s` on Linux). Keeping one persistent socket per student and having clients close first after `SUBMIT` leaves server `TIME_WAIT` near zero. Linux `tcp_fin_timeout` tunes only `FIN-WAIT-2`, not `TIME_WAIT`.
2. **Nagle, Delayed ACK & Keep-Alive (RFC 1122):** Pairing Nagle's algorithm with `40 ms` Delayed ACKs introduces tail stalls on small JSON RPCs unless `TCP_NODELAY` is enabled. TCP keep-alive defaults to over `2 hours`; tuned probes (`60 s + 10 s x 5 = 110 s`) still trail application heartbeats (`15 s`, `read_timeout = 45 s`).
3. **Exponential RTO Backoff & Congestion Control (RFC 6298, RFC 5681):** Dropped `SYN` or `SYN-ACK` packets trigger `1 s`-based RTO steps (`~1, 3, 7 s`), while non-congestive random mobile packet loss (`2%`) forces loss-based congestion control (`cubic` / `reno`) to halve `cwnd` and inflate tail latency.
4. **SYN Cookies (RFC 4987):** When `net.ipv4.tcp_syncookies = 1`, `SYN-ACK` ISNs encode connection state statelessly once `SYN_RECV` saturates, preventing spoofed `SYN` floods from locking out legitimate campus NAT clients.

---

## 3. Stakeholder Trade-Offs & System Architecture

### 3.1 Conflict Resolution
- **Students vs. Security:** Rather than aggressive per-IP limits that lock out 1,000 lab students sharing one NAT address, `limits.py` applies loose pre-login IP bounds (`max_prelogin_per_ip=600`, `login_rate_per_ip=200/s`) alongside a `5.0 s` Slowloris header timeout, then switches post-login to **1 connection per `session_token`** and `20 req/s` per-session token buckets.
- **Exam Cell Durability vs. Spike Latency:** Every `ACK` waits strictly until SQLite `WAL` (`synchronous=FULL`) commits. Under burst load, `group_commit` (`5 ms`, `max_batch=512`) amortizes `fsync()` overhead without weakening durability, while bounded write queues (`--max-write-queue`) return fast `BUSY` retries on `per_save` overload rather than timing out silently.

### 3.2 Protocol & Crash-Safe State Machine
All control and answer traffic uses **4-byte big-endian (`!I`) length-prefixed UTF-8 JSON frames** (`protocol.py`, max `65536` bytes): `LOGIN`, `GET_PAPER`, `SAVE`, `HEARTBEAT`, `SUBMIT`, and `RESUME`.

```mermaid
stateDiagram-v2
    [*] --> Unauthenticated: TCP Connect
    Unauthenticated --> Active: LOGIN (stores fixed expires_at in SQLite)
    Active --> Active: GET_PAPER / SAVE / HEARTBEAT / RESUME
    Active --> Submitted: SUBMIT (durable COMMIT before ACK)
    Submitted --> Submitted: Replay SUBMIT returns stored ACK (duplicate=true)
    Active --> Expired: Server clock >= expires_at
```

A dedicated writer thread (`store.py`) serializes mutations using `SAVEPOINT` isolation per operation inside `BEGIN IMMEDIATE ... COMMIT` batches, eliminating `SQLITE_BUSY` contention and returning exact idempotent responses keyed by `(token, question_id, client_seq)`. `tests/test_store_and_session.py` explicitly verifies zero data loss on `SIGKILL` **and** that a simulated `COMMIT`/`fsync` failure emits an error instead of `ACK` and writes zero rows.

---

## 4. Isolated Docker Testbed & Load Methodology (`labnet/`, `loadgen/`)

The testbed (`labnet/docker-compose.yml`) isolates six CPU-pinned containers (`nofile=65535`) across five `internal: true` bridges routed through `exam-router` (`iptables` DNAT + `SNAT` masquerading `clients-lab` onto `172.28.10.2`):

| Group | Share | `tc` Rate / Delay / Loss | Measured Docker `ping` RTT | Measured `iperf3` |
| :--- | :---: | :---: | :---: | :---: |
| `clients-lab` (NAT) | 50% | `100 Mbps`, `2 ms`, `0%` | `5.48 ms` | `92.4 Mbits/s` |
| `clients-hostel` | 30% | `10 Mbps`, `15 ms`, `0.1%` | `35.90 ms` | `13.3 Mbits/s` |
| `clients-mobile` | 20% | `2 Mbps`, `60±20 ms`, `2%` | `132.15 ms` | `2.09 Mbits/s` (`34` retrans) |

Local benchmarks (`experiments/exp_e2..e8`, `run_e1_e3_local.py`) run `5` seeded repeats reporting mean ± 95% Student-$t$ CI; full-scale runs (`docker_full_eval.py`, `docker_re_eval_suite.py`, `docker_fix_e2_e3_e7.py`) measure real Linux kernel counters (`nstat`, `ss -s/-ltn/-tin/-tm/-o`) and `tcpdump` captures (`data/pcaps/`), logged in `SETTINGS.md`. Synthetic `tc netem` drops remain independent rather than bursty RF fading.

---

## 5. Server Concurrency, Spike & Crash Results (`E1`, `E3`, `E5`)

### 5.1 `E1` — Concurrency Models Up to `2,000` Simultaneous Sockets (Docker Linux)
To test true concurrency (`data/raw/docker_re_eval.json`), `2,000` distinct clients (`seeds 1000/2000/3000`, `4.5 s` persistent hold) ran simultaneously across `V1 Threaded`, `V2 Pool (pool=64)`, and `V3 Asyncio` (with the DB executor capped at `min(64, max_in_flight)`):

| Model | Clients | Completed | Peak `estab` | Peak RSS (MB) | Peak FDs | Peak Threads | Burst Throughput (`fast`, `0%` err) |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: |
| `V1 Threaded` | `100 / 500 / 1,000 / 2,000` | `100%` | `99 / 491 / 996 / 2,000` | `45.1 / 117.6 / 208.7 / 440.6` | `297..5,771` | `102..1,742` | `703.19 req/s` (`0%` err @ `2,000`) |
| `V2 Pool (64)` | `100 / 500 / 1,000 / 2,000` | `100% / 100% / 91% / 45%` | `100 / 499 / 1,116 / 2,128` | `39.3 / 40.6 / 41.4 / 42.5` | `236..2,246` | `67` | `827.87 req/s` (`0%` err fast; **stalls on idle sockets**: `6,510` `TimeoutError`) |
| **`V3 Asyncio`** | `100 / 500 / 1,000 / 2,000` | **`2,000 / 2,000`** | **`1,998`** | **`33.7 / 47.2 / 53.7 / 70.12`** | **`147..2,133`** | **`66`** | **`842.70 req/s`** (`12,000/12,000 OK`, **`0.0%` err**) |

- **Memory & Thread Advantage:** At `2,000` concurrent connections, `V3 Asyncio` consumed **`70.12 MB` RSS** (`6.3x` less RAM than `V1`'s `440.55 MB`), `2,133` FDs (`2.7x` fewer), and `66` threads (`26.4x` fewer than `V1`'s `1,742`). Under realistic persistent sessions where clients hold sockets idle between saves, `V2 Pool (64)` suffered severe head-of-line queuing (`896/2,000` completed, `6,510` timeouts).
- **Root Cause of Earlier `24%` E1 Error Rate:** An initial run (`docker_e1_scale.json`) accidentally reused default `--seed 42` across all three client containers, generating duplicate `student_id`s (`stu-42-XXXX`) that intentionally triggered the server's 1-connection-per-token eviction (`UnexpectedEOFError`). Re-running with distinct seeds (`1000/2000/3000`) and `--max-in-flight 2048` eliminated all errors (**`12,000 / 12,000 OK`, `0.0%` error rate** across `V1`, `V2`, and `V3`).
- *(Local 5-repeat 95% CI, 50 clients, `run_e1_e3_local.py`: `V3` = `267.61 ± 69.86 req/s`, `p95 = 261.58 ms` vs `V2 = 142.48 req/s`, `p95 = 1054.94 ms`.)*

### 5.2 `E3` — `5 s` Deadline `SUBMIT` Spike (`2,000` Pre-Logged Students)
Wait-free pre-login barrier runs (`docker_re_eval.json`, `docker_fix_e2_e3_e7.py`) isolated the exact `5 s` submission spike:

| Configuration | Submitted | Server `SUBMIT` Span | Client Spike Elapsed | `SUBMIT p95` | Outcome & Backpressure |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`group_commit` (`5 ms, batch=512`)** | **`2,000 / 2,000`** | **`7.499 s`** | **`5.834 s`** | **`47.44 ms`** | **`0` errors — meets `< 10 s` target** |
| `per_save` (`unbounded queue`) | `0 / 2,000` | Timeout (`> 10 s`) | `51.08 s` | — | Physical `fsync` limit (~`100–200/s`) starves requests past `10 s` client timeout |
| `per_save` (`max-write-queue 24`) | **`526 / 2,000`** | `6.329 s` | `7.533 s` | `376.88 ms` | **`0` `TimeoutError`s**; `9,298` fast `BUSY` retries cap tail latency |
| `per_save` (`500` spike, `q=128`) | **`500 / 500`** | **`5.116 s`** | `5.388 s` | `363.54 ms` | **`0` errors** inside sustainable `fsync` rate (~`98 submits/s`) |

*(Local 5-repeat 95% CI, 80 submits: `group_commit + TCP_NODELAY` delivered `273.27 ± 42.41 submits/s`, `p95 = 109.39 ms` vs `119.38 /s`, `446.29 ms` for `per_save`.)*

### 5.3 `E5` — Disconnections & `SIGKILL` Crash Recovery
In Docker (`docker_e3_e5.json`), `200` students saved `600` answers (`ACKED_600`) before `kill -9` terminated `server_async.py`. Restarting on `/data/exam_eval.db` recovered **`200 / 200` sessions (`LOST = 0`)**. Across 5-repeat Windows CI runs (`1,200` total acknowledged answers plus mid-exam disconnects/`RESUME`), lost and duplicate answer counts were **`0` / `0`**. *(Limitation: `SIGKILL` validates OS process crash recovery; physical disk cache loss is mitigated by `synchronous=FULL` and unit-tested via simulated `COMMIT` failure, not power-cut hardware.)*

---

## 6. Network & Transport Evidence (`E2`, `E4`, `E6`, `E7`, `E8`)

### 6.1 `E2` — Backlog Sweep (`2,000` Logins) & `7.1 s` SYN Retransmission Trace
- **Accept Queue Sweep (`docker_e2_burst.json`):** At `somaxconn = 16, --backlog 16` (`5 s` burst), `nstat` recorded **`1,036` `TcpExtListenOverflows`** and **`1,036` `TcpExtListenDrops`** (`ss -ltn Send-Q = 16`, `56` request retries). Raising `somaxconn` to `128` (`10 s`) and `1024` (`60 s`) reduced kernel overflows/drops to **`0`** (`2,000 / 2,000` completed, `0` errors).
- **SYN Retransmission Pcap (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` lines):** Dropping returning `SYN-ACK`s at `exam-router` captured `20` multi-retry socket chains up to **`7.127 s`** (`0.000, +1.014, +2.038, +3.062, +4.086, +5.112, +7.127 s`, showing `1 s` retries doubling to `+2.015 s`).

### 6.2 `E4` — `TIME_WAIT` & Connection Reuse (`e4_time_wait.pcap`)
- Short-lived `per_request` runs drove Docker `ss -s` server sockets to **`timewait 2,550`** (`330` handshakes in local CI: `286.0 ± 45.48` client-close / `297.8 ± 38.77` server-close peak `TIME_WAIT`). Persistent client-close (`e4_time_wait.pcap`, `1,109,268` bytes, client `172.28.10.2` emits active `Flags [F.]`) kept Docker server **`timewait 0`** and cut handshakes **`11x`** (`30` vs `330`).

### 6.3 `E6` — Heterogeneous Fairness, Dead-Peer Detection & Lossy Mobile (`e6_mobile_loss.pcap`)
- Local 5-repeat p95 latencies scaled cleanly with RTT/loss: `lab 329.16 ± 43.25 ms`, `hostel 359.79 ± 48.51 ms`, `mobile 443.66 ± 51.37 ms`.
- **Fairness Metric Clarification:** Unweighted group-total fairness (`0.8838`) reflects unequal group sizes (`50% / 30% / 20%`, mathematically capped at `0.8772`). Per-client Jain's index (`0.9981 ± 0.0004`) and within-comparable-path indices (`jains_within_group > 0.99` in `process_results.py`) exceed the `>= 0.9` target.
- **Dead Peers & Mobile `cwnd`:** Linux `ss -o` verified live kernel keepalive timers (`timer:(keepalive,57sec,0)`), while `read_timeout = 45 s` catches silent half-open drops `2.4x` faster (`1.503 s` measured at `1.5 s` timeout). On `clients-mobile` (`e6_mobile_loss.pcap`), `ss -tin` measured `cubic rto:408 rtt:141.418/46.74 ato:40 cwnd:7 ssthresh:7 bytes_retrans:243 retrans:0/1`.

### 6.4 `E7` — Real SYN-Cookie Proof & NAT-Friendly Defense (`e7_syn_flood.pcap`)
Using `hping3 -S -p 9000 --flood` from `attack_net` while `exam-router` dropped returning attacker `RST`s (`somaxconn=16`, `tcp_max_syn_backlog=16`, `SYN_RECV = 18`):

| Condition (`docker_re_eval.json`) | `SyncookiesSent` | `SyncookiesRecv` | `TCPReqQFullDrop` / `ListenDrops` | Legit Lab Submitted |
| :--- | :---: | :---: | :---: | :---: |
| **`tcp_syncookies = 0`** | `0` | `0` | **`169,583` / `169,583`** | `49 / 50` (with retries) |
| **`tcp_syncookies = 1`** (`e7_syn_flood.pcap`) | **`81,866`** | **`52`** | **`0` / `0`** | `49 / 50` (`0` queue drops) |

On the application layer (`exp_e7_security.py`), `max_prelogin_per_ip = 600` achieved **`100.0%`** NAT client completion (`0` errors), whereas a naive strict cap (`5`) caused a **`39.09%`** request failure rate (`62` errors in Docker).

### 6.5 `E8` — `TCP_NODELAY`, Socket Buffers & `reno` vs. `cubic`
- **`TCP_NODELAY` & Buffers:** Disabling `TCP_NODELAY` (`e8_nodelay_off.pcap`) produced `54.2 ms` stalls under `ato:40` Delayed ACKs (`p95 = 564.14` vs `464.27 ms`). `256 KiB` socket buffers degraded goodput (`92.43` vs `123.02 req/s`) relative to Linux autotuning (`ss -tm`: `rb131072, tb87040`).
- **Congestion Control:** WSL2 kernel `6.18.58.1` exports `reno` and `cubic` only (`tcp_bbr` module unavailable). Over `30` `clients-mobile` flows (`2%` loss, `6` saves each), `cubic` (`mean = 172.51 ms, p95 = 449.12 ms`) and `reno` (`mean = 173.82 ms, p95 = 429.71 ms`) performed identically because short RPCs finish within initial Slow Start (`cwnd = 10`, `minrtt ~130–212 ms`) without hitting multi-RTT cubic window growth.

---

## 7. Production Configuration, Capacity Budget & Analytical Validation

**Recommended Command & Sysctls:**
`python server_async.py --host 0.0.0.0 --port 9000 --db /data/exam.db --flush-policy group_commit --group-commit-ms 5 --group-commit-max-batch 512 --backlog 1024 --max-conns 2500 --max-prelogin-per-ip 600 --max-in-flight 2048 --prelogin-timeout 5.0 --read-timeout 45.0` with `somaxconn=1024`, `tcp_max_syn_backlog=2048`, `tcp_syncookies=1`, `ulimit -n 65535`.

| Analytical Prediction (`analytical_a.py`, `analytical_b.py`) | Measured Linux Docker Observation |
| :--- | :--- |
| **Backlog:** `somaxconn >= 128` needed at `200 logins/s` (`0.40` queue) | `somaxconn=16` dropped `1,036`; `128` and `1024` dropped `0` |
| **$M/M/1$ Spike (`400/s`):** `per_save` ($\rho=2.67$) saturates; `group_commit` ($\rho=0.40$) stable | Unbounded `per_save` failed `0/2,000`; `group_commit` cleared `2,000/2,000` in `7.499 s` |
| **`TIME_WAIT` Exhaustion:** `500/s` short-lived close fills `28,232` ports (`~30k`) | `per_request` hit `2,550` server `timewait`; client-first persistent kept `0` |
| **Measured Capacity (`2,000` clients):** | **`70.12 MB` RSS**, **`2,133` FDs**, **`~0.64 Mbps`** steady bandwidth (extrapolated), `0` server `TIME_WAIT` |

---

## 8. Declaration & References

- **References:** RFC 9293 (TCP), RFC 1122 (Delayed ACK & Keep-Alive), RFC 6298 (RTO), RFC 5681 (Congestion Control), RFC 4987 (SYN Cookies).
- **Tools & AI Assistance:** Built with Python 3, `pytest`, `numpy`/`scipy`/`matplotlib`/`psutil`, Docker Compose, `iproute2`, `iptables`, `tcpdump`, `iperf3`, and `hping3`. AI coding assistance was used by both members for scaffolding and refinement; all code, tests (`26 passed`), local 5-repeat CIs, and Docker `2,000`-client experiments were independently executed and verified. Ethics & contribution statement: [D6_contribution_ethics.md](D6_contribution_ethics.md).
