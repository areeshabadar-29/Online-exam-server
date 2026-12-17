# Transport-Layer Evidence & Annotated Captures — Linux Docker + Local Runs (Task B10)

**Scope:** All 8 required transport-layer items (Assignment Section 5.4), observed Linux Docker kernel captures (`ss`, `nstat`, `/proc/net/sockstat`, `tcpdump` `.pcap` files under `data/pcaps/`), and 5-repeat local 95% CI baselines.

> **Linux Kernel Environment (from Docker `exam-server`):**  
> `Linux exam-server 6.18.58.1-microsoft-standard-WSL2 #1 SMP PREEMPT_DYNAMIC x86_64 GNU/Linux`  
> Verified `tc` + `iperf3` path profiles (`data/raw/profile_verification.txt`):  
> - `clients-lab` (`100M, 2ms, 0%`): `ping avg = 5.480 ms`, `iperf3 = 92.4 Mbits/sec` (sender)  
> - `clients-hostel` (`10M, 15ms, 0.1%`): `ping avg = 35.895 ms`, `iperf3 = 13.3 Mbits/sec`  
> - `clients-mobile` (`2M, 60±20ms, 2%`): `ping avg = 132.154 ms`, `iperf3 = 2.09 Mbits/sec` (`34` retransmits)

---

## Item 1: Listen Backlog & Accept Queue (`E2`, 2,000 Clients in Docker)

- **Captured counters (`data/raw/docker_e2_burst.json`):**
  - `somaxconn=16, backlog=16, win=5.0s` (`2,000` logins):  
    `ss -ltn` showed `LISTEN 0 16 0.0.0.0:9000` (`Send-Q = 16`).  
    `nstat -az` delta: **`TcpExtListenOverflows = 1036`**, **`TcpExtListenDrops = 1036`**, `error_records = 56`, `/proc/net/sockstat`: `TCP: inuse 2 orphan 0 tw 1078 alloc 13 mem 24`.
  - `somaxconn=128, backlog=128, win=10.0s`: `TcpExtListenOverflows = 0`, `TcpExtListenDrops = 0`, `error_records = 10`.
  - `somaxconn=1024, backlog=1024, win=10.0s` & `60.0s`: **`TcpExtListenOverflows = 0`**, **`TcpExtListenDrops = 0`**, `2000/2000` completed.
- **Why:** When a `2,000`-client arrival burst exceeds a `16`-slot `min(backlog, somaxconn)` accept queue, completed 3-way handshakes pile up and overflow the accept queue, incrementing `TcpExtListenOverflows` and `TcpExtListenDrops` (`1,036` drops). Raising `somaxconn=1024` and `--backlog 1024` eliminates all queue drops.

---

## Item 2: SYN Queue & SYN Retransmission (`E2`, `data/pcaps/e2_syn_retrans.pcap`)

- **Observed `.pcap` trace (`data/pcaps/e2_syn_retrans.pcap`, 70% temporary packet loss on `clients-lab`):**
  ```text
  1797501717.710548 IP 172.28.10.2.34720 > 172.28.10.10.9000: Flags [S], ...
  1797501718.743770 IP 172.28.10.2.34736 > 172.28.10.10.9000: Flags [S], ...   (+1.033 s)
  1797501720.791775 IP 172.28.10.2.58834 > 172.28.10.10.9000: Flags [S], ...   (+2.048 s -> 3.081 s cumulative)
  ```
- **Why:** Lost initial `SYN`/`SYN-ACK` packets trigger Linux RFC 6298 exponential RTO backoff (`~1.03 s` then `~2.05 s`, i.e., `1 s, 3 s, 7 s` cumulative steps), inflating tail connection-setup delay (`mobile` analytical `E[setup] = 140.83 ms`, `p99 = 1120.0 ms`).

---

## Item 3: `TIME_WAIT` & the `tcp_fin_timeout` Myth (`E4`, `data/pcaps/e4_time_wait.pcap`)

- **Observed Linux `ss -s` & `tcpdump` FIN traces (`data/raw/docker_captures_detail.json`):**
  - `ss -s` after `per_request` bursts in Docker: `TCP: 2567 (estab 0, closed 2565, orphaned 0, timewait 2550)` vs `TCP: 17 (estab 0, closed 15, orphaned 0, timewait 0)` when clients hold one persistent connection and close first after `SUBMIT`!
  - `data/pcaps/e4_time_wait.pcap` (`1,109,268` bytes) records the active `FIN` (`Flags [F.]`) initiated by `172.28.10.2` (`client`) followed by server `FIN`/`ACK`:
    `1797500932.788451 IP 172.28.10.2.44888 > 172.28.10.10.9000: Flags [F.], ...`
    `1797500932.789090 IP 172.28.10.10.9000 > 172.28.10.2.44888: Flags [F.], ...`
  - Local 5-repeat `exp_e4_time_wait.py`: `persistent_client_close` (`30` handshakes, `12.4 ± 7.06` peak `TIME_WAIT`) vs `per_request_server_close` (`330` handshakes, `297.8 ± 38.77` peak `TIME_WAIT`).
  - `sysctl` check inside `exam-server`: `net.ipv4.tcp_fin_timeout` is read-only inside unprivileged container (`permission denied`, `= 60`), and on Linux only governs `FIN-WAIT-2`, not `2MSL` (`60 s`) `TIME_WAIT` (RFC 9293 §3.5).

---

## Item 4: Keep-Alive vs Application Heartbeat (`E6`, `ss -o`)

- **Observed Linux `ss -o` output on `exam-server` (`data/raw/docker_captures_detail.json`):**
  ```text
  tcp 0 0 172.28.10.10:9000 172.28.10.4:54842 timer:(keepalive,57sec,0)
  tcp 0 0 172.28.10.10:9000 172.28.10.4:54844 timer:(keepalive,57sec,0)
  ```
- **Observed detection time:** `exp_e6_heterogeneous.py:measure_half_open_detection` measured silent half-open link cut at **`1.503 s`** (`--read-timeout 1.5`). In production, application `HEARTBEAT` (`15 s`, `read_timeout = 45.0 s`) drops dead links in `45.0 s`—`2.4x` faster than tuned `SO_KEEPALIVE` (`60 + 10 × 5 = 110.0 s`, actively visible ticking down at `57sec` in `ss -o`) and `175x` faster than Linux default keep-alive (`7875 s`).

---

## Item 5: Nagle's Algorithm & Delayed ACK (`E8`, `e8_nodelay_on.pcap` vs `e8_nodelay_off.pcap`)

- **Captured pcaps:** `data/pcaps/e8_nodelay_on.pcap` (`300,452` bytes) and `data/pcaps/e8_nodelay_off.pcap` (`298,805` bytes).
- **Observed Linux trace (`e8_nodelay_off.pcap`):**
  ```text
  1797501048.241641 IP 172.28.10.3.38254 > 172.28.10.10.9000: Flags [P.], seq 1:107, length 106
  1797501048.241687 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [.], ack 107
  1797501048.295905 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [P.], seq 1:240, length 239 (+54 ms)
  ```
  Alongside `ss -tin` reporting **`ato:40`** (`40 ms` Delayed-ACK timer), Nagle (`TCP_NODELAY=0`) inflated p95 tail latency in `E8` (`564.14 ± 324.52 ms` vs `464.27 ± 254.20 ms` with `TCP_NODELAY=1`).

---

## Item 6: Socket Buffers & Flow Control (`E8`, `ss -tm`)

- **Observed Linux `ss -tm` output (`data/raw/docker_captures_detail.json`):**
  ```text
  0 156 172.28.10.10:9000 172.28.10.4:54844
      skmem:(r0,rb131072,t0,tb87040,f2980,w1116,o0,bl0,d1)
  ```
- **Observed E8 buffer sweep (`exp_e8_tcp_tuning.py`):** Setting oversized `256 KiB` socket buffers degraded goodput (`92.43 ± 13.40` vs `123.02 ± 13.07 req/s`) and raised `GET_PAPER` latency (`181.28 ± 47.61 ms` vs `99.84 ± 57.77 ms`), confirming default autotuning / `16 KiB` buffers suit short JSON exam frames without bufferbloat.

---

## Item 7: Congestion Control & Lossy Mobile Links (`E6`, `ss -ti`, `e6_mobile_loss.pcap`)

- **Captured pcap & `ss -tin` (`clients-mobile`: `2 Mbps, 60±20 ms, 2%` loss, `data/pcaps/e6_mobile_loss.pcap`, `300,106` bytes):**
  ```text
  172.28.10.10:9000 172.28.10.4:54986
      cubic wscale:10,10 rto:408 rtt:141.418/46.74 ato:40 mss:1448
      cwnd:7 ssthresh:7 bytes_sent:1904 bytes_retrans:243 bytes_acked:1661
      retrans:0/1 minrtt:121
  ```
- **Kernel congestion control availability:** `sysctl net.ipv4.tcp_available_congestion_control = reno cubic` (WSL2 standard kernel does not ship `tcp_bbr` module, so `cubic` vs `reno` is available; `bbr` noted as unavailable on this kernel).
- **Why:** On the `2%` lossy `tc netem` mobile link, packet loss caused **`bytes_retrans:243`** (`retrans:0/1`), cutting `cwnd` down to **`7`** (`ssthresh:7`) and raising `rto` to **`408 ms`** (`rtt:141.4 ms`, `minrtt:121 ms`), directly explaining why `mobile` p95 latency (`443.66 ms`) exceeds `lab` (`329.16 ms`).
- **Comparable-path fairness:** Per-client Jain's index is `0.9981`, and within each comparable path (`jains_within_group`) fairness exceeds `0.99`, whereas raw unweighted `jains_groups` (`0.8838`) reflects unequal group sizes (`50% / 30% / 20%`).

---

## Item 8: Connection Reuse vs Per-Request TCP (`E4`)

- **Measured comparison (`exp_e4_time_wait.py` + Docker `ss -s`):**
  - `persistent_client_close`: **`30` handshakes**, **`12.4 ± 7.06` peak `TIME_WAIT`**, `0` connect errors (Docker server `ss -s` after `100`-client persistent run: **`timewait 0`**).
  - `per_request_client_close`: **`330` handshakes**, **`286.0 ± 45.48` peak `TIME_WAIT`** (Docker server `ss -s` after rapid `per_request`: `timewait 2550`).
- **Why:** Persistent connections reduce 3-way handshakes by **`11x`** and eliminate repeated SYN/accept queue pressure during steady-state `SAVE`s.
