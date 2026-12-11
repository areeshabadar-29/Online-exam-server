# Member B Report Sections & Viva Reference (Sections 2, 5, 6, 7)

**Course:** CSC340 Computer Networks — Assignment 3  
**Author:** Member B (Network, Load and Analysis)  
**Covers:** Report Sections 2, 5, 6, 7, Emulation-vs-Reality Discussion, Design Questions (#1, #2, #3, #4, #6, #7), AI/Third-Party Declaration, Ethics Undertaking, and Viva Readiness

---

## Section 2: Transport-Layer Background & RFC References

1. **TCP Connection Lifecycle, Backlog, and `TIME_WAIT` (RFC 9293):**  
   RFC 9293 (standardizing TCP, superseding RFC 793) defines the three-way handshake (`SYN` → `SYN-ACK` → `ACK`), dual half-open/accept queueing on listening sockets, and the `2MSL` `TIME_WAIT` state entered by whichever endpoint initiates active `FIN` close (`Section 3.5`). Retaining `TIME_WAIT` for `2MSL` (`60 s` hardcoded `TCP_TIMEWAIT_LEN` in Linux) prevents delayed duplicate segments from being accepted by a newly bound connection on the same 4-tuple and ensures the final `ACK` of `FIN` can be retransmitted if lost. Importantly, Linux `net.ipv4.tcp_fin_timeout` governs `FIN-WAIT-2` duration, **not** `TIME_WAIT`.
2. **Delayed ACK & TCP Keep-Alive Requirements (RFC 1122):**  
   RFC 1122 (`Section 4.2.3.2`) permits Delayed ACKs (up to `500 ms`, typically `40–200 ms` in Linux/Windows) to piggyback acknowledgments onto reverse traffic. When combined with Nagle's algorithm (`Section 4.2.3.4`), small request/response writes stall for one Delayed-ACK timer unless `TCP_NODELAY` is enabled. RFC 1122 (`Section 4.2.3.6`) also specifies TCP keep-alive probes as an optional dead-peer detector with a default idle threshold of at least 2 hours (`7200 s`), making tuned keep-alive (`60 s + 10 s × 5 = 110 s`) plus application heartbeats (`15 s`, `read_timeout = 45 s`) essential for exam servers.
3. **Retransmission Timer Computation & Exponential Backoff (RFC 6298):**  
   RFC 6298 specifies `SRTT`, `RTTVAR`, and `RTO = max(1 s, SRTT + 4 * RTTVAR)` with exponential backoff (`1 s`, `2 s`, `4 s`, `8 s`, ...) on consecutive timeouts. When an initial `SYN` segment is dropped in the network or at a full SYN queue, client connection establishment stalls along cumulative `1 s`, `3 s`, `7 s`, `15 s` steps.
4. **TCP Congestion Control (RFC 5681):**  
   RFC 5681 defines Slow Start (`cwnd` growth), Congestion Avoidance, Fast Retransmit (after 3 duplicate ACKs), and Fast Recovery. On lossy wireless links (`2%` random loss), packet drops trigger multiplicative `cwnd` reductions even when the bottleneck is non-congestive wireless loss, increasing tail latency for mobile students relative to campus LAN students.
5. **TCP SYN Flooding Attacks and Defenses (RFC 4987):**  
   RFC 4987 documents how an attacker sending forged `SYN` packets fills the server's half-open `SYN_RECV` backlog. Enabling **SYN cookies** (`net.ipv4.tcp_syncookies=1`) encodes state cryptographically in the `ISN` of the `SYN-ACK` without allocating `SYN_RECV` memory until the final `ACK` returns, preserving service for legitimate students (including NAT-ed labs) during SYN floods.

---

## Section 5: Experimental Setup, Network Topology & Client Behavior Model

### 5.1 Isolated Docker Topology & `tc` Path Profiles (`labnet/`)
- **Topology (`labnet/docker-compose.yml`):** Five isolated `internal: true` Docker bridge networks (`server_net`, `lab_net`, `hostel_net`, `mobile_net`, `attack_net`) prevent any traffic—especially `E7` `hping3` tests—from leaving the host. A dedicated `router` container (`NET_ADMIN`, `ip_forward=1`) interconnects all subnets, applies `iptables -t nat -A POSTROUTING -s 172.28.20.0/24 -o <server_iface> -j MASQUERADE` so all `clients-lab` traffic shares a single source IP (`172.28.10.2`), and pins CPUs (`--cpuset-cpus`) so load generators cannot starve `exam-server`.
- **Path Profiles (`labnet/apply_profiles.sh`):**

| Group | Share | Rate (`tc tbf`) | One-Way Delay & Jitter (`tc netem`) | Loss (`tc netem`) |
| :--- | :---: | :---: | :---: | :---: |
| `clients-lab` (behind NAT) | 50% | `100 Mbps` | `2 ms` | `0%` |
| `clients-hostel` | 30% | `10 Mbps` | `15 ms` | `0.1%` |
| `clients-mobile` | 20% | `2 Mbps` | `60 ms ± 20 ms` (normal) | `2%` |

### 5.2 Realistic Client Behavior Model (`loadgen/`)
Implemented in `loadgen/behaviors.py`, `loadgen/client.py`, and `loadgen/runner.py`:
- **Arrivals:** Seeded uniform or Poisson bursts (`10 s` / `60 s` start burst; `5 s` deadline spike).
- **Session Activity:** Persistent TCP connection per student; `LOGIN` → `GET_PAPER` → periodic `SAVE` (~`30 s` ± 20% jitter, `200 B–2 KB` payload, exponential think time) + `HEARTBEAT` (`15 s`) → `SUBMIT` (client closes first).
- **Failures & Retries:** `5%` random disconnect probability followed by exponential backoff with full jitter (`compute_backoff_s`) and `RESUME` with token; per-request retry on lost ACK/`BUSY` **reusing the exact same `seq`**; `2%` slow clients (`slow_bps`) reading/writing a few bytes per second.
- **Scale Safeguards:** Multiple source IP aliases (`--source-ips`), `RLIMIT_NOFILE` raised to `65535`, and widened ephemeral port range (`1024–65535`).

### 5.3 System Settings & Methodology
Every run logs OS/kernel, CPU count, RAM, Python/Docker versions, and Linux `sysctl` values to `SETTINGS.md` via `experiments/record_settings.py`, executes **5 independent seeded repeats**, and computes mean and **95% Student-t confidence intervals** ($t_{0.975, 4} = 2.7764$) plus **Jain's fairness index** ($J = (\sum x_i)^2 / (n \sum x_i^2)$) in `experiments/process_results.py`.

### 5.4 How Emulation Differs from a Real Exam Day
Our lab setup uses synthetic `tc netem` independent random packet loss and normal jitter over a single Docker bridge on one physical machine, whereas real campus exams experience bursty Wi-Fi interference (Gilbert-Elliott correlated loss), heterogeneous campus NAT middleboxes with variable idle timeouts, student browser think-time spikes triggered by UI countdowns or exam-hall announcements, and physical NIC interrupt coalescing across separate hosts.

---

## Section 6: Experimental Results & Transport Evidence (`E2`, `E4`, `E6`, `E7`, `E8`)

> **Measurement Environment Note:** All numbers below are directly measured from 5-repeat runs on the Windows host (`--local` loopback mode, recorded in `SETTINGS.md` and `data/raw/*_summary.json`). Docker `tc`/NAT/`hping3` execution is packaged in `experiments/docker_run_all_b.sh` for Linux/WSL2.

### 6.1 E2 — Start Burst (`exp_e2_start_burst.py`, 80 local clients, 5 repeats)
| Config | Completed | Error Rate | Setup Mean ± 95% CI (ms) | Setup p95 ± 95% CI (ms) | Login Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `W=1s, backlog=8` | 80 / 80 | 0.0 | `3.10 ± 1.06` | `6.66 ± 3.50` | `20.45 ± 8.00` |
| `W=1s, backlog=64` | 80 / 80 | 0.0 | `3.20 ± 0.99` | `6.21 ± 1.92` | `20.60 ± 6.70` |
| `W=3s, backlog=8` | 80 / 80 | 0.0 | `2.65 ± 0.25` | `4.89 ± 0.96` | `15.68 ± 4.40` |
| `W=3s, backlog=64` | 80 / 80 | 0.0 | `2.68 ± 0.85` | `4.48 ± 1.60` | `13.41 ± 1.97` |

Figure: `figures/e2_start_burst.png`. Spreading arrivals (`3s` vs `1s`) reduces both TCP setup p95 (`4.48 ms` vs `6.66 ms`) and `LOGIN` mean latency (`13.41 ms` vs `20.45 ms`).

### 6.2 E4 — `TIME_WAIT` & Port Exhaustion (`exp_e4_time_wait.py`, 30 clients × 8 saves, 5 repeats)
| Mode & Close Order | Handshakes | Rate (/s) | Peak `TIME_WAIT` ± 95% CI | Latency Mean ± 95% CI (ms) |
| :--- | :---: | :---: | :---: | :---: |
| `persistent_client_close` | 30 | `10.46 ± 1.58` | **`12.4 ± 7.06`** | `216.43 ± 44.53` |
| `per_request_client_close` | 330 | `126.13 ± 14.72` | **`286.0 ± 45.48`** | `187.87 ± 30.13` |
| `per_request_server_close` | 330 | `119.23 ± 10.40` | **`297.8 ± 38.77`** | `204.20 ± 17.24` |

Figure: `figures/e4_time_wait.png`. Per-request connections multiply handshakes by `11x` and peak `TIME_WAIT` sockets by `>23x`. Keeping one persistent connection and having the client close first after `SUBMIT` prevents server-side `TIME_WAIT` and port exhaustion.

### 6.3 E6 — Heterogeneous Clients & Dead-Peer Detection (`exp_e6_heterogeneous.py`, 60 clients, 5 repeats)
- **Per-group p95 latency (with local RTT emulation):** `lab = 329.16 ± 43.25 ms`, `hostel = 359.79 ± 48.51 ms`, `mobile = 443.66 ± 51.37 ms`.
- **Fairness:** `Jain's index (clients) = 0.9981 ± 0.0004`, `Jain's index (groups) = 0.8838 ± 0.0087`.
- **Dead-Peer Detection:** Measured silent half-open timeout (`--read-timeout 1.5`) was **`1.503 s`** (matching `1.5 s` target), demonstrating why application heartbeats (`read_timeout = 45.0 s`) detect dead links much faster than tuned TCP keep-alive (`110.0 s`) or Linux default keep-alive (`7875.0 s`). Figure: `figures/e6_heterogeneous.png`.

### 6.4 E7 — Attack Side & NAT Lockout (`exp_e7_security.py`, 30 legit NAT + 12 slowloris, 5 repeats)
| Scenario | Legit Success (%) | Request Error Rate | Legit p95 ± 95% CI (ms) |
| :--- | :---: | :---: | :---: |
| `baseline_no_attack` | `100.0 ± 0.0` | `0.0` | `171.56 ± 45.04` |
| `nat_friendly_defended` (`prelogin_cap=600, timeout=0.5s`) | `100.0 ± 0.0` | `0.0` | `449.77 ± 767.12` |
| `strict_ip_nat_lockout` (`prelogin_cap=5, timeout=8.0s`) | `96.67 ± 5.07` | **`0.3909 ± 0.0236`** | `81.69 ± 20.65` |

Figure: `figures/e7_security.png`. Tight per-IP pre-login caps (`5`) paired with a long pre-login timeout (`8 s`) cause **39.1% error/rejection rate** for honest students sharing one NAT IP during a slowloris attack, whereas NAT-friendly pre-login caps (`600`) + fast pre-login reclamation (`0.5 s`) preserve **100% completion**.

### 6.5 E8 — TCP Tuning (`exp_e8_tcp_tuning.py`, 40 clients × 4 saves, 5 repeats)
| Tuning Config | Goodput ± 95% CI (req/s) | p95 Latency ± 95% CI (ms) | `GET_PAPER` Mean (ms) | Jain's Index |
| :--- | :---: | :---: | :---: | :---: |
| `nodelay_on_default_buf` | `123.02 ± 13.07` | `464.27 ± 254.20` | `99.84 ± 57.77` | `1.000` |
| `nodelay_off_nagle` | `121.87 ± 14.29` | `564.14 ± 324.52` | `72.66 ± 29.28` | `1.000` |
| `nodelay_on_buf_16k` | `119.27 ± 11.14` | `483.28 ± 160.83` | `111.22 ± 41.97` | `1.000` |
| `nodelay_on_buf_256k` | `92.43 ± 13.40` | `813.17 ± 372.76` | `181.28 ± 47.61` | `1.000` |

Figure: `figures/e8_tcp_tuning.png`. Disabling `TCP_NODELAY` inflates p95 tail latency (`564 ms` vs `464 ms`), while oversized `256 KiB` socket buffers degrade goodput (`92.4` vs `123.0 req/s`) and increase latency.

---

## Section 7: Member B Analytical Models & Measurement Comparison (`analytical_b.py`)

1. **`TIME_WAIT` & Ephemeral-Port Capacity:**  
   By Little's Law, $N_{TW} = \lambda_{\text{close}} \times T_{TW}$ with $T_{TW} = 60\text{ s}$ and $28{,}232$ ephemeral ports (`32768–60999`):  
   - Maximum sustainable connection rate $= 28{,}232 / 60 = \mathbf{470.53\text{ conn/s}}$.  
   - At $33.3\text{ conn/s}$ (2,000 logins in 60 s), $N_{TW} = 1{,}998$ (7.1% port utilization). At $500\text{ conn/s}$, $N_{TW} = 30{,}000 > 28{,}232$ (106.3%, **exhaustion**).  
   - *Measured vs Model Gap:* In local E4 (`126.13 conn/s` over a ~2.6 s burst), steady-state model predicts $126.13 \times 60 = 7{,}568$ `TIME_WAIT` sockets if sustained for 60 s, whereas our 2.6 s burst creates `330` total connections and peaks at `286.0` `TIME_WAIT` sockets because $t_{\text{run}} \ll 60\text{ s}$.
2. **SYN-Loss Setup Delay:**  
   With Linux cumulative backoff (`1, 3, 7, 15, 31, 63 s`), $E[T_{\text{setup}}] = \text{RTT} + \sum_{k=1}^{6} p^k (1-p)\,\text{backoff}_k / (1 - p^7)$:  
   - `lab` (`4 ms`, 0% loss): `4.0 ms`; `hostel` (`30 ms`, 0.1%): `31.0 ms`; `mobile` (`120 ms`, 2%): `140.83 ms` (`p99 = 1120.0 ms`).  
   - *Measured vs Model Gap:* Local E2 measured `2.65–3.20 ms` mean setup (`0%` loss) vs `2.0 ms` idealized RTT due to Python `asyncio` loop scheduling and OS socket allocation overhead.
3. **Dead-Peer Detection Time:**  
   - Tuned `SO_KEEPALIVE`: $60 + 10 \times 5 = \mathbf{110.0\text{ s}}$ (vs Linux default $7200 + 75 \times 9 = 7875\text{ s}$).  
   - Application heartbeat (`15 s`, `read_timeout = 45.0 s`): **45.0 s** worst-case, tolerating 3 missed heartbeats with false-disconnect probability $(1 - 0.98^2)^3 = \mathbf{6.21 \times 10^{-5}}$ on 2% mobile loss.

---

## Design Questions Answered by Member B (Assignment 5.5)

- **#1 Where each model degrades (`E1` with Member A):** V1 (threaded) degrades under OS thread context-switching and GIL contention as connections approach 2,000; V2 (pool) hits head-of-line blocking once concurrent persistent connections exceed `pool_size`; V3 (`asyncio`) scales to 2,000 sockets and is bounded only by SQLite `fsync` rate (`per_save` vs `group_commit`).
- **#2 Who closes the connection (`E4`):** Whichever side calls `close()` first sends `FIN` and holds `TIME_WAIT` for 60 s. Clients close first after `SUBMIT` `ACK`; the server closes first only on idle/prelogin timeout or abuse.
- **#3 Timeouts on a poor mobile link (`E6`):** `read_timeout = 45 s` (`3 x 15 s` heartbeats) gives a `6.21e-5` false-disconnect rate under 2% loss while still catching dead peers in `45 s`.
- **#4 NAT-ed lab under limits (`E7`):** Loose pre-login cap (`600`) + fast `prelogin_timeout` (`0.5–5 s`) + strict post-login per-token limits prevent Slowloris from locking out NAT-ed lab students (100% completion vs 39.1% errors under tight IP caps).
- **#6 Client reaction to overload (`loadgen`):** Clients honor server `BUSY` + `retry_after_ms` using exponential backoff with full jitter (`compute_backoff_s`) and close/re-dial cleanly, avoiding synchronized retry storms.
- **#7 Reconnection storms (`E5`):** Staggered exponential backoff + jitter spreads `RESUME` traffic over several seconds, and idempotent `(token, question_id, seq)` tracking ensures zero lost or duplicate answers.

---

## Declaration of AI & Third-Party Code (Member B Modules)

- **Standard Library & Open-Source Dependencies:** Python 3 standard library (`asyncio`, `socket`, `csv`, `json`, `random`, `subprocess`, `ipaddress`, `math`), `numpy`, `matplotlib`, `pytest`, Docker Compose, Linux `iproute2` (`tc`, `ss`, `nstat`), `iptables`, `iperf3`, `tcpdump`, `hping3`.
- **AI Assistance:** Used AI coding assistance to scaffold and refine `labnet/`, `loadgen/`, `experiments/capture.py`, `experiments/process_results.py`, `experiments/run_multi.py`, `experiments/analytical_b.py`, `experiments/exp_e2_start_burst.py`, `experiments/exp_e4_time_wait.py`, `experiments/exp_e6_heterogeneous.py`, `experiments/exp_e7_security.py`, `experiments/exp_e8_tcp_tuning.py`, `tests/test_member_b.py`, and report/evidence drafts. All scripts, tests, and local 5-repeat benchmarks were executed and verified directly.

## Ethics Undertaking (Isolated Lab Only)

All active-attack scripts (`experiments/exp_e7_security.py` and `hping3` commands) enforce target-IP validation restricting traffic strictly to loopback (`127.0.0.1`) or the isolated Docker `internal: true` subnet (`172.28.0.0/16`). No university or external production network is ever targeted.

## Viva Readiness Checklist (Member B)

- **How `tc` profiles work:** Root `tbf` shapes egress rate (`100M` / `10M` / `2M`) with child `netem` injecting one-way delay, normal jitter (`60 ms ± 20 ms`), and loss (`0%` / `0.1%` / `2%`) on both `router` (downlink) and client containers (uplink).
- **How `95% CI` and `Jain's index` are computed:** `mean ± t_{0.975, n-1} * (s / sqrt(n))` across `n >= 5` seeded repeats (`t = 2.7764` for `n=5`); Jain's index $J = (\sum x_i)^2 / (n \sum x_i^2) \in [1/n, 1]$.
- **How analytical formulas map to measurements:** `N_TW = rate * 60 s` predicts steady-state port saturation (`470.5/s`); SYN loss follows `1, 3, 7, 15...` s RTO backoff; `read_timeout = 45 s` catches dead peers `2.4x` faster than tuned keep-alive (`110 s`).
