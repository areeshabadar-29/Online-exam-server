# Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server

**Course:** CSC340 Computer Networks — Assignment 3  
**Group:** Member A (Server & Correctness) and Member B (Network, Load & Analysis)  
**Repository:** `Online-exam-server`

---

## 1. Introduction & Problem Analysis *(Shared)*

Universities running synchronous timed online mid-term examinations for **2,000 concurrent students** face five distinct transport-layer and systems stress regimes over a single session:
1. **Login burst:** 2,000 students connecting and authenticating within a `10 s–60 s` window.
2. **Steady-state mixed traffic:** periodic `SAVE` writes (~every `30 s` with jitter) and `HEARTBEAT` probes (`15 s`) across heterogeneous campus LAN, hostel broadband, and lossy mobile networks.
3. **Random disconnects & crash recovery:** flaky wireless links dropping ~`5%` of clients plus abrupt server process crashes requiring zero loss of acknowledged answers.
4. **Deadline submit spike:** 2,000 `SUBMIT` requests arriving within `5 s` at the end of the exam.
5. **Hostile or accidental overload:** `SYN` floods, Slowloris partial-header clients, and aggressive retry storms—complicated by campus labs sharing a single NAT public IP.

Our objective is to engineer a TCP exam server, realistic load generator, and isolated emulated network (`Docker` + `tc netem`/`tbf` + `iptables` NAT), measure transport behavior across experiments `E1–E8` with 5-repeat 95% Student-$t$ confidence intervals, and recommend a final hardened configuration backed by capacity calculations.

---

## 2. Transport-Layer Background & RFC References *(Member B)*

1. **TCP Lifecycle, Backlog & `TIME_WAIT` (RFC 9293):** Defines the three-way handshake, SYN/accept queues on listening sockets, and `2MSL` `TIME_WAIT` (`60 s` Linux `TCP_TIMEWAIT_LEN`) held by whichever peer sends the first `FIN`. Linux `net.ipv4.tcp_fin_timeout` controls `FIN-WAIT-2`, **not** `TIME_WAIT`.
2. **Delayed ACK & TCP Keep-Alive (RFC 1122):** Permits Delayed ACKs (`40–200 ms`, up to `500 ms`) which interact with Nagle's algorithm to stall small request/response writes unless `TCP_NODELAY` is enabled. Default keep-alive idle time (`>= 7200 s`) is far too slow for timed exams, requiring tuned keep-alive (`60 s + 10 s × 5 = 110 s`) plus application heartbeats (`15 s`).
3. **Retransmission Timer & Exponential Backoff (RFC 6298):** Computes `SRTT`, `RTTVAR`, and `RTO` with exponential backoff (`1 s`, `3 s`, `7 s`, `15 s` cumulative SYN retry delays on loss).
4. **TCP Congestion Control (RFC 5681):** Slow Start, Congestion Avoidance, Fast Retransmit, and Fast Recovery halve `cwnd` on packet drops, inflating tail latency on 2% lossy mobile links.
5. **SYN Flooding & SYN Cookies (RFC 4987):** Forged `SYN` packets exhaust `SYN_RECV` slots unless `net.ipv4.tcp_syncookies=1` encodes state in the `SYN-ACK` sequence number.

---

## 3. Stakeholder-Requirement Matrix & Conflict Resolution *(Member A)*

Priority order: **Durability & Integrity > Availability for Legitimate Users (including NAT) > Security > Latency > Cost.**

| Stakeholder | Key Requirement | Design Conflict | Resolution |
| :--- | :--- | :--- | :--- |
| **Students** | Fast login, no lost answers, tolerate flaky links | Strict timeouts & IP caps block mobile/NAT users | `read_timeout_s=45s`, token `RESUME` returning `saved_questions`, exponential backoff + jitter. |
| **Exam Cell** | Integrity, authoritative timer, reliable `SUBMIT` | Durable `fsync` adds latency during spikes | `ACK` sent only after SQLite `WAL` `COMMIT`; `group_commit` (`5 ms`) preserves durability at high throughput. |
| **IT Security** | Resist SYN floods, slowloris, request abuse | Tight per-IP limits lock out NAT-ed labs | Loose `max_prelogin_per_ip=600` + `prelogin_timeout_s=5s`; strict 1-conn-per-token + `session_rate=20/s` post-login. |
| **Network Admins** | Avoid uplink saturation, fair sharing | Extra connections & large buffers add queueing | 1 persistent connection per student; client closes first after `SUBMIT`; `TCP_NODELAY=1`; moderate buffers. |
| **Helpdesk** | Predictable failures, clear diagnostics | Opaque tuning parameters | Clear codes (`BUSY`, `EXPIRED`, `BAD_SEQ`, `UNAUTHORIZED`, `ALREADY_SUBMITTED`, `RATE_LIMITED`) + CSV logs. |

---

## 4. Requirements, Protocol & Server Architecture *(Member A)*

- **Wire Framing (`protocol.py`, `docs/protocol_spec.md`):** 4-byte big-endian (`!I`) length-prefixed UTF-8 JSON frames (max `65536` bytes), using `recv_exact`/`send_all` (V1/V2) and `readexactly`/`drain` (V3) to handle partial reads/writes cleanly.
- **Messages:** `LOGIN`, `GET_PAPER`, `SAVE`, `HEARTBEAT`, `SUBMIT`, `RESUME`, returning `ACK`, `PAPER`, or `ERROR` carrying `seq` and authoritative `remaining_s`.
- **Durable Store (`store.py`) & Sessions (`session.py`):**
  - SQLite `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=FULL` behind a dedicated writer thread (`per_save` vs `group_commit` with `SAVEPOINT` isolation).
  - Idempotent `SAVE` keyed by `(token, question_id, client_seq)` returns stored `ACK` (`duplicate=True`) with zero duplicate writes.
  - One-way `SUBMIT` returns original ACK on replay and rejects subsequent `SAVE`s with `ALREADY_SUBMITTED`.
- **Server Concurrency Models:** `server_threaded.py` (V1 thread-per-connection), `server_pool.py` (V2 bounded thread pool + queue), and `server_async.py` (V3 `asyncio` event loop + bounded in-flight requests).

---

## 5. Experimental Setup, Topology & Load Model *(Member B)*

- **Isolated Docker Topology (`labnet/docker-compose.yml`):** Five `internal: true` bridge networks (`server_net`, `lab_net`, `hostel_net`, `mobile_net`, `attack_net`) routed via `router` (`NET_ADMIN`, `iptables MASQUERADE` for `clients-lab` behind `172.28.10.2`), CPU pinning (`--cpuset-cpus`), and `ulimit -n 65535`.
- **Path Profiles (`labnet/apply_profiles.sh`):**
  - `clients-lab` (50%): `100 Mbps`, `2 ms` one-way delay, `0%` loss (behind NAT).
  - `clients-hostel` (30%): `10 Mbps`, `15 ms` delay, `0.1%` loss.
  - `clients-mobile` (20%): `2 Mbps`, `60 ms ± 20 ms` jitter, `2%` loss.
- **Load Generator (`loadgen/`):** Seeded `asyncio` client simulator implementing uniform/Poisson login bursts, `SAVE` (~`30 s` + jitter, `200 B–2 KB`), `HEARTBEAT` (`15 s`), `5%` random disconnects + backoff + `RESUME`, `2%` slow clients, idempotent retries reusing `seq`, and client-side close after `SUBMIT`.
- **Emulation vs Reality:** Synthetic `tc netem` uses independent random drops and normal jitter over local bridges, unlike correlated Wi-Fi burst loss, heterogeneous campus NAT timeouts, and physical NIC interrupt coalescing.

---

## 6. Network & Transport Results (`E2`, `E4`, `E6`, `E7`, `E8`) *(Member B)*

*(Measured across 5 seeded repeats with 95% Student-$t$ CI on Windows loopback; Docker `tc`/`hping3` pipeline packaged in `experiments/docker_run_all_b.sh`.)*

- **E2 Start Burst (`figures/e2_start_burst.png`):** Spreading arrivals (`3 s` vs `1 s`, 80 clients) cuts TCP setup p95 (`4.48 ± 1.60 ms` vs `6.66 ± 3.50 ms`) and `LOGIN` mean (`13.41 ± 1.97 ms` vs `20.45 ± 8.00 ms`), with `0.0` error rate.
- **E4 `TIME_WAIT` & Port Exhaustion (`figures/e4_time_wait.png`):** Persistent client-close (`30` handshakes, **`12.4 ± 7.06` peak `TIME_WAIT`**) vs per-request client-close (`330` handshakes, **`286.0 ± 45.48` `TIME_WAIT`**) vs server-close (`297.8 ± 38.77` `TIME_WAIT`). Client-initiated close after persistent `SUBMIT` prevents server-side port exhaustion.
- **E6 Heterogeneous Clients & Dead-Peer Detection (`figures/e6_heterogeneous.png`):** Group p95 latency (`lab=329.16 ms`, `hostel=359.79 ms`, `mobile=443.66 ms`), client Jain's fairness **`0.9981 ± 0.0004`**, group fairness **`0.8838 ± 0.0087`**. Silent peer detection matched `--read-timeout 1.5` at **`1.503 s`**.
- **E7 Attack Side & NAT Lockout (`figures/e7_security.png`):** Under Slowloris + 30 NAT-ed clients, strict IP caps (`cap=5, timeout=8s`) caused **`39.09%`** request errors, while NAT-friendly defended settings (`cap=600, timeout=0.5s`) achieved **`100.0%`** legitimate completion (`0.0` errors).
- **E8 TCP Tuning (`figures/e8_tcp_tuning.png`):** `TCP_NODELAY=1` lowered p95 latency (`464.27 ms` vs `564.14 ms` with Nagle on); oversized `256 KiB` buffers degraded goodput (`92.43` vs `123.02 req/s`) and inflated `GET_PAPER` latency (`181.28 ms` vs `99.84 ms`).

---

## 7. Analytical Models & Measurement Comparison *(Member A & Member B)*

| Analytical Model | Formula / Parameters | Prediction | Measured Comparison & Explanation |
| :--- | :--- | :--- | :--- |
| **Accept Backlog (A)** | 2,000 logins in `10 s` ($\lambda=200\text{ /s}$), $\mu_{\text{accept}}=500\text{ /s}$ | Expected depth `0.40`, `somaxconn >= 128` | `somaxconn=1024`, `backlog=1024` yields `0` drops in E2. |
| **$M/M/1$ Spike (A)** | $\lambda=400\text{ /s}$ (`per_save` $\mu=150$ vs `group` $\mu=1000$) | `per_save` $\rho=2.67$ (unstable); `group` $\rho=0.40$ | E3 confirms `group_commit` is `2.29x` faster (`273.3` vs `119.4 submits/s`). |
| **Little's Law (A)** | $L = \lambda W$ | In-flight concurrency | E1 (`V3, n=50`): `267.61 * 0.1199 = 32.08` active in-flight. |
| **`TIME_WAIT` Limit (B)** | $N_{TW} = \lambda_{\text{close}} \times 60\text{ s}$, `28,232` ports | Max `470.53 conn/s`; `500/s -> 30,000` (exhaustion) | E4 burst (`126.1/s` over `2.6 s`) peaked at `286` sockets ($t_{\text{run}} \ll 60\text{ s}$). |
| **SYN Loss Delay (B)** | $E[T_{\text{setup}}]$ with `1, 3, 7, 15...` s RTO | `mobile` (2% loss, `120 ms` RTT): `140.83 ms`, `p99=1120 ms` | Local `0%` loss setup measured `2.65–3.20 ms` (asyncio + socket overhead). |
| **Dead-Peer Time (B)** | App `3 × 15s` vs `keepalive` (`60+10×5`) vs default | `45.0 s` vs `110.0 s` vs `7875.0 s` | Measured silent peer timeout with `--read-timeout 1.5` = `1.503 s`. |

---

## 8. Security, Hardening & Overload Protection *(Member A)*

Implemented in `limits.py` and verified by `experiments/verify_e7_defense.py`:
- **Global & NAT-Friendly Pre-Login Limits:** `max_connections=2500`, `max_prelogin_per_ip=600`, token-bucket `login_rate_per_ip=200/s` (burst `400`).
- **Per-Session Isolation:** `bind_session` releases the pre-login IP slot on authentication and enforces **1 active connection per token** (closing superseded half-open sockets on `RESUME`), plus `session_rate_per_s=20/s` (`RATE_LIMITED`).
- **Slow-Client Reclamation & Fast `BUSY`:** `prelogin_timeout_s=5.0s` reclaims partial-header Slowloris sockets; `max_in_flight=512` returns `BUSY` with jittered `retry_after_ms`.

---

## 9. Concurrency, Durability & Crash Recovery (`E1`, `E3`, `E5`) *(Member A)*

- **E1 (`figures/e1_concurrency.png`):** At 50 clients, `V3 Asyncio` (`server_async.py`) achieved **`267.61 ± 69.86 req/s`** and **`261.58 ± 42.51 ms` p95** (`39.46 MB` RSS, `0` errors), outperforming `V1 Threaded` (`193.01 ± 147.09 req/s`, `519.31 ms` p95) and `V2 Pool` (`142.48 ± 27.86 req/s`, `1054.94 ms` p95 head-of-line queuing when `clients > pool_size=32`).
- **E3 (`figures/e3_deadline_spike.png`):** Across 80 concurrent submits (`TCP_NODELAY=True`), `group_commit` delivered **`273.27 ± 42.41 submits/s`** and **`109.39 ± 39.23 ms` p95** vs `per_save` at `119.38 ± 26.46 submits/s` and `446.29 ± 169.94 ms` p95.
- **E5 (`figures/e5_crash_recovery.png`):** Across 5 repeats × 30 clients × 4 saves with 5% random mid-exam disconnects (`31` mid-exam `RESUME`s per policy) followed by abrupt `kill()` and reconnection storm:
  - `per_save`: `600` acked, **`0` lost**, **`0` duplicates**, recovery `1264.45 ± 395.86 ms`, `RESUME` p95 `181.30 ± 71.50 ms`.
  - `group_commit`: `600` acked, **`0` lost**, **`0` duplicates**, recovery `2373.76 ± 1637.00 ms`, `RESUME` p95 `289.43 ± 269.09 ms`.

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
- **Kernel `sysctl`s:** `net.core.somaxconn=1024`, `net.ipv4.tcp_max_syn_backlog=2048`, `net.ipv4.tcp_syncookies=1`, `net.ipv4.ip_local_port_range="1024 65535"`, `ulimit -n 65535`.

### 10.2 Capacity Calculations for 2,000 Concurrent Students
1. **File Descriptors:** `2,000` active sockets + `1` listening socket + `~5` SQLite WAL/log FDs = **`2,006` FDs** ($\ll 65{,}535$ `nofile` limit).
2. **Memory Footprint:** Extrapolating `V3 Asyncio` (`~31.4 MB` at 20 clients, `~39.5 MB` at 50 clients $\approx 270\text{ KB}$ marginal per connection) + SQLite WAL page cache gives **$\approx 550\text{–}650\text{ MB}$ RAM** for 2,000 persistent clients (fits comfortably inside a single `2 GB–4 GB` VM).
3. **Ephemeral Ports & `TIME_WAIT`:** With 1 persistent connection per student and **client-first close** after `SUBMIT`, server-side `TIME_WAIT` stays near **`0`**, and `2,000` logins over `60 s` (`33.3/s`) uses only `7.1%` of client-side NAT ports.
4. **Bandwidth:** Steady-state `2,000` students (`SAVE` every `30 s` @ `1 KB` + `HEARTBEAT` every `15 s` @ `100 B`) consumes `~67 KB/s + 13 KB/s` $\approx \mathbf{0.64\text{ Mbps}}$ (well within campus/hostel links).

---

## 11. Conclusion, References & Combined Declaration *(Shared)*

Combining an `asyncio` event-loop server (`V3`), 4-byte length-prefixed JSON framing, idempotent `(token, question_id, client_seq)` tracking, SQLite `WAL` (`synchronous=FULL` + `5 ms` `group_commit`), client-first close, and NAT-aware limits achieves **0 lost answers, 0 duplicate rows, `100%` legitimate completion under NAT Slowloris attack, and high fairness across heterogeneous links**.

### References
- **RFC 9293** — *Transmission Control Protocol (TCP)*, W. Eddy, Aug 2022.
- **RFC 1122** — *Requirements for Internet Hosts — Communication Layers*, R. Braden, Oct 1989.
- **RFC 6298** — *Computing TCP's Retransmission Timer*, V. Paxson et al., Jun 2011.
- **RFC 5681** — *TCP Congestion Control*, M. Allman et al., Sep 2009.
- **RFC 4987** — *TCP SYN Flooding Attacks and Common Mitigations*, W. Eddy, Aug 2007.

### Combined Declaration of Tools & AI Assistance
- **Tools & Libraries:** Python 3 (`socket`, `asyncio`, `sqlite3`, `threading`, `concurrent.futures`, `csv`, `json`, `struct`), `numpy`, `scipy`, `pandas`, `matplotlib`, `psutil`, `pytest`, Docker & Docker Compose, Linux `iproute2` (`tc`, `ss`, `nstat`), `iptables`, `iperf3`, `tcpdump`, `hping3`.
- **AI Assistance:** Both Member A and Member B used AI coding assistance to scaffold and refine implementation modules, tests, experiment scripts, and documentation drafts. All code, tests (`pytest`), benchmarks, and analytical calculations were reviewed, executed, and verified by the respective members, and both members can explain all modules in the viva.
