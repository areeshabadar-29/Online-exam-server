# Transport-Layer Evidence & Annotated Captures — Member B (Task B10)

**Owner:** Member B (Network, Load and Analysis)  
**Scope:** All 8 required transport-layer items (Assignment Section 5.4), exact capture commands inside `labnet/`, local baseline measurements collected on Windows (`netstat` / `loadgen`), and annotation templates for Linux Docker `ss`/`nstat`/`.pcap` runs.

> **Environment Note (from `SETTINGS.md`):** On the current Windows 11 host (Python 3.13.7), Docker Desktop and WSL2 kernel are not installed (`wsl --update` required), so `tc`, `ss`, `nstat`, `tcpdump`, and `hping3` cannot execute natively here. Every Linux capture command is automated in `experiments/capture.py`, `labnet/verify_profiles.sh`, and `experiments/docker_run_all_b.sh` for one-command execution on Ubuntu/WSL2. All local baseline numbers below were directly measured on this Windows host.

---

## Item 1: Listen Backlog & Accept Queue (`E2`)

- **What to capture (Linux/Docker):**
  - `nstat -az TcpExtListenOverflows TcpExtListenDrops`
  - `ss -ltn` (`Recv-Q` = current completed accept queue depth, `Send-Q` = effective `min(backlog, net.core.somaxconn)`)
- **Automated capture path:** `data/raw/e2/<config>/run_<i>_seed_<s>/captures/{nstat.log, ss_ltn.log}`
- **Local baseline (`exp_e2_start_burst.py --local --clients 80 --repeats 5`):**
  - `win=1.0s, backlog=8`: `setup_mean = 3.10 ± 1.06 ms`, `setup_p95 = 6.66 ± 3.50 ms`, `error_rate = 0.0`
  - `win=1.0s, backlog=64`: `setup_mean = 3.20 ± 0.99 ms`, `setup_p95 = 6.21 ± 1.92 ms`, `error_rate = 0.0`
  - `win=3.0s, backlog=64`: `setup_mean = 2.68 ± 0.85 ms`, `setup_p95 = 4.48 ± 1.60 ms`, `error_rate = 0.0`
- **Annotation (Why):** When connection arrivals in a 10 s login burst exceed `accept()` drain speed or when `backlog` is small (e.g. `16`), `ss -ltn` `Recv-Q` approaches `Send-Q` and `TcpExtListenOverflows` / `TcpExtListenDrops` increment. Widening the burst window (60 s vs 10 s) or raising `--backlog 1024` and `net.core.somaxconn=1024` eliminates accept-queue drops.

---

## Item 2: SYN Queue & SYN Retransmission (`E2`, `E7`)

- **What to capture (Linux/Docker):**
  - `ss -s` (`synrecv` count) and `ss -ltn state syn-recv`
  - `tcpdump -i any -nn -w data/pcaps/e2_syn_retrans.pcap "tcp[tcpflags] & tcp-syn != 0"`
- **Expected trace annotation:** Look for client SYN retransmissions spaced at **~1 s, 3 s, 7 s** cumulative offsets (exponential RTO backoff per RFC 6298: initial RTO 1 s, then 2 s, then 4 s) when the SYN queue (`tcp_max_syn_backlog`) overflows or packets are dropped on the 2% lossy mobile `tc netem` link.
- **Analytical cross-check (`experiments/analytical_b.py`):** Under 2% loss on `mobile` (120 ms base RTT), `E[setup] = 140.83 ms`, `p95 = 120.0 ms`, `p99 = 1120.0 ms` (reflecting a 1 s first SYN retransmission at the 99th percentile).

---

## Item 3: `TIME_WAIT` & the `tcp_fin_timeout` Myth (`E4`)

- **What to capture:**
  - `ss -s` (`timewait` counts) on Linux; `netstat -ano -p TCP` via `SystemCapture` on Windows.
  - `sysctl net.ipv4.tcp_fin_timeout` check (`exp_e4_time_wait.py:check_tcp_fin_timeout()`).
- **Local measured evidence (`exp_e4_time_wait.py --local --clients 30 --requests 8 --repeats 5`):**
  - `persistent_client_close`: `30` handshakes (`10.46 ± 1.58 /s`), **`peak_time_wait = 12.4 ± 7.06`**
  - `per_request_client_close`: `330` handshakes (`126.13 ± 14.72 /s`), **`peak_time_wait = 286.0 ± 45.48`**
  - `per_request_server_close`: `330` handshakes (`119.23 ± 10.40 /s`), **`peak_time_wait = 297.8 ± 38.77`**
- **Annotation (Why):** Reusing one persistent TCP connection cuts handshakes by `11x` (`30` vs `330`) and `TIME_WAIT` accumulation by `>23x` (`12.4` vs `286.0`). Furthermore, whichever peer sends the first `FIN` enters `TIME_WAIT` (RFC 9293 Section 3.5); having the client close first after `SUBMIT` `ACK` keeps `TIME_WAIT` off the server. On Linux, `net.ipv4.tcp_fin_timeout` only controls `FIN-WAIT-2` timeout, **not** `TIME_WAIT` (`TCP_TIMEWAIT_LEN` is hardcoded to `60 s`).

---

## Item 4: Keep-Alive vs Application Heartbeat (`E6`)

- **What to capture (Linux/Docker & local):**
  - `ss -o` (`timer:(keepalive,...)`) on Linux server sockets
  - Half-open link-cut / silent peer detection measurement (`exp_e6_heterogeneous.py:measure_half_open_detection`)
- **Measured + analytical evidence:**
  - Local silent-peer detection with `--read-timeout 1.5`: **`1.503 s`** (exact match to configured `1.5 s` timeout).
  - Production application heartbeat (`15 s` interval, `read_timeout = 45.0 s`): detects dead peers within **`45.0 s`** (3 missed heartbeats, mobile false-disconnect probability `6.21e-05` under 2% loss).
  - Tuned TCP `SO_KEEPALIVE` (`idle=60 s, intvl=10 s, cnt=5`): **`110.0 s`** worst-case backup (versus Linux default `7200 + 75 * 9 = 7875 s` = 2 h 11 m).

---

## Item 5: Nagle's Algorithm & Delayed ACK (`E8`, `E3`)

- **What to capture (Linux/Docker):**
  - `tcpdump -i any -nn -w data/pcaps/e8_nodelay.pcap port 9000` with `TCP_NODELAY=1` vs `--no-nodelay` (`TCP_NODELAY=0`).
- **Local measured evidence (`exp_e8_tcp_tuning.py --local --clients 40 --saves 4 --repeats 5`):**
  - `nodelay_on_default_buf`: `p95 = 464.27 ± 254.20 ms`, `p99 = 507.13 ± 253.02 ms`, `goodput = 123.02 ± 13.07 req/s`
  - `nodelay_off_nagle`: `p95 = 564.14 ± 324.52 ms`, `p99 = 599.58 ± 323.45 ms`, `goodput = 121.87 ± 14.29 req/s`
- **Annotation (Why):** With `TCP_NODELAY=0`, Nagle holds small subsequent writes while waiting for an ACK of prior unacknowledged data, interacting badly with TCP Delayed ACK (`40–200 ms`, RFC 1122) on multi-frame request/response exchanges. Enabling `TCP_NODELAY=1` avoids tail-latency inflation (`464 ms` vs `564 ms` p95 locally, and eliminates `~40–200 ms` stalls per frame over real WAN RTT).

---

## Item 6: Socket Buffers & Flow Control (`E8`)

- **What to capture (Linux/Docker):**
  - `ss -tm` (`skmem:(r...,rb...,t...,tb...)`) to inspect `SO_RCVBUF` / `SO_SNDBUF` allocations
  - `tcpdump` filter `tcp.window_size == 0` for zero-window / flow-control backpressure
- **Local measured evidence (`exp_e8_tcp_tuning.py`):**
  - `buf=16 KiB` (`nodelay_on_buf_16k`): `GET_PAPER mean = 111.22 ± 41.97 ms`, `p95 = 483.28 ± 160.83 ms`, `goodput = 119.27 req/s`
  - `buf=256 KiB` (`nodelay_on_buf_256k`): `GET_PAPER mean = 181.28 ± 47.61 ms`, `p95 = 813.17 ± 372.76 ms`, `goodput = 92.43 req/s`
- **Annotation (Why):** Setting overly large socket buffers (`256 KiB`) per connection increases kernel memory pressure and queueing/bufferbloat without benefiting small exam JSON frames (`200 B–2 KB`). Keeping moderate buffers (`16–64 KiB` or OS autotuning) gives lower latency and better memory efficiency at 2,000 connections.

---

## Item 7: Congestion Control & Lossy Mobile Links (`E6`, `E8`)

- **What to capture (Linux/Docker):**
  - `ss -ti` (`cwnd`, `rtt`, `retrans`, `rto`) on `clients-mobile` (`2 Mbps, 60 ms ± 20 ms, 2% loss` via `tc netem`)
  - Optional `cubic` vs `bbr` check via `TCP_CONGESTION`
- **Local heterogeneous evidence (`exp_e6_heterogeneous.py` with emulated group RTTs, 5 repeats):**
  - `lab` (`4 ms` RTT): `p95 = 329.16 ± 43.25 ms`
  - `hostel` (`30 ms` RTT): `p95 = 359.79 ± 48.51 ms`
  - `mobile` (`120 ms` RTT): `p95 = 443.66 ± 51.37 ms`
  - `jains_clients = 0.9981 ± 0.0004`, `jains_groups = 0.8838 ± 0.0087`
- **Annotation (Why):** Under 2% random packet loss in `tc netem`, loss-based congestion control (CUBIC) halves `cwnd` on every loss event and increases RTO on consecutive losses, raising mobile tail latency relative to campus lab while per-client throughput fairness remains near `1.0`.

---

## Item 8: Connection Reuse vs Per-Request TCP (`E4`)

- **What to capture:** Handshake counts, `TIME_WAIT` peaks, and latency across `persistent` vs `per_request` modes.
- **Measured comparison (`exp_e4_time_wait.py`):**
  - `persistent_client_close`: **`30` handshakes**, **`12.4` peak `TIME_WAIT`**, `0` connect errors
  - `per_request_client_close`: **`330` handshakes**, **`286.0` peak `TIME_WAIT`**, `0` connect errors
- **Annotation (Why):** Persistent connections amortize the 3-way handshake and TLS/LOGIN overhead over the entire exam (`1` handshake per student instead of `11+`), reducing ephemeral port consumption and SYN/accept queue load by over an order of magnitude.
