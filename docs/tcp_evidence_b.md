# Transport-Layer Evidence & Annotated Captures — Linux Docker + Local Runs (Task B10)

**Scope:** All 8 required transport-layer items verified inside the Linux Docker `labnet/` topology (`Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`), packet captures (`data/pcaps/`), kernel counters (`ss`, `nstat`, `/proc/net/sockstat`), and 5-repeat 95% CI runs (`SETTINGS.md`).

> **Verified `tc` + `iperf3` Path Profiles (`data/raw/profile_verification.txt`):**
> - `clients-lab` (`100M, 2ms, 0%`): `ping avg = 5.480 ms`, `iperf3 = 92.4 Mbits/sec`
> - `clients-hostel` (`10M, 15ms, 0.1%`): `ping avg = 35.895 ms`, `iperf3 = 13.3 Mbits/sec`
> - `clients-mobile` (`2M, 60±20ms, 2%`): `ping avg = 132.154 ms`, `iperf3 = 2.09 Mbits/sec` (`34` retransmits)

---

## Item 1: Listen Backlog & Accept Queue (`E2`, 2,000 Clients in Docker)

- **Captured counters (`data/raw/docker_e2_burst.json`):**
  - `somaxconn=16, backlog=16, win=5.0s` (`2,000` logins): `ss -ltn` reported `Send-Q = 16`; `nstat -az` measured **`TcpExtListenOverflows = 1,036`** and **`TcpExtListenDrops = 1,036`** (`error_records = 56`, `/proc/net/sockstat`: `tw 1078`).
  - `somaxconn=128, backlog=128, win=10.0s`: `TcpExtListenOverflows = 0`, `TcpExtListenDrops = 0`, `error_records = 10`.
  - `somaxconn=1024, backlog=1024, win=60.0s`: **`TcpExtListenOverflows = 0`**, **`TcpExtListenDrops = 0`**, `2,000/2,000` completed with `0` errors.
- **Interpretation:** Bursts exceeding `min(backlog, somaxconn)` fill the completed-accept queue and increment `ListenOverflows`/`ListenDrops`. Setting both to `1024` eliminates accept drops.

---

## Item 2: SYN Queue & SYN Retransmission (`E2`, `data/pcaps/e2_syn_retrans.pcap`)

- **Observed `.pcap` trace (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` tcpdump lines, `20` multi-retry socket chains in `data/raw/docker_re_eval.json`):**
  ```text
  src_port 45512 -> 172.28.10.10:9000 Flags [S] (SYN-ACKs dropped for 8.5s on router)
    t = 0.000s, +1.014s, +2.038s (+1.024s), +3.062s (+1.024s), +4.086s (+1.024s), +5.112s (+1.026s), +7.127s (+2.015s)
  ```
- **Interpretation:** Dropping returning `SYN-ACK`s forces Linux client `SYN` retransmissions across a **`7.127 s`** span (`1.0 s` initial RTO steps doubling to `+2.015 s`), showing why early `SYN` loss inflates tail handshake latency (`mobile` analytical `p99 = 1,120.0 ms`).

---

## Item 3: `TIME_WAIT` & the `tcp_fin_timeout` Myth (`E4`, `data/pcaps/e4_time_wait.pcap`)

- **Observed Linux `ss -s` & FIN direction (`data/raw/docker_captures_detail.json`):**
  - `per_request` bursts drove server `ss -s` to `TCP: 2567 (estab 0, closed 2565, timewait 2550)`, whereas persistent client-close kept server `timewait 0` (`TCP: 17, estab 0, closed 15, timewait 0`).
  - `data/pcaps/e4_time_wait.pcap` (`1,109,268` bytes, `1,120` FINs) captures client `172.28.10.2` transmitting the active `Flags [F.]` first, keeping `2MSL` (`60 s`) `TIME_WAIT` on clients rather than the server.
  - Local 5-repeat `exp_e4_time_wait.py`: `persistent_client_close` (`30` handshakes, `12.4 ± 7.06` peak `TIME_WAIT`) vs `per_request_server_close` (`330` handshakes, `297.8 ± 38.77` peak `TIME_WAIT`).
  - Linux `net.ipv4.tcp_fin_timeout = 60` applies only to `FIN-WAIT-2`, not `TIME_WAIT` (RFC 9293 Section 3.5).

---

## Item 4: Keep-Alive vs Application Heartbeat (`E6`, `ss -o`)

- **Observed Linux `ss -o` output (`data/raw/docker_captures_detail.json`):**
  `tcp 0 0 172.28.10.10:9000 172.28.10.4:54842 timer:(keepalive,57sec,0)`
- **Interpretation:** Application `HEARTBEAT` (`15 s`, `read_timeout = 45.0 s`, verified by silent-drop test at `1.503 s` for `1.5 s` timeout) reclaims dead peers `2.4x` faster than tuned `SO_KEEPALIVE` (`60 + 10 x 5 = 110 s`) and `175x` faster than Linux's 2-hour default (`7,875 s`).

---

## Item 5: Nagle's Algorithm & Delayed ACK (`E8`, `e8_nodelay_on.pcap` vs `e8_nodelay_off.pcap`)

- **Captured pcaps:** `data/pcaps/e8_nodelay_on.pcap` (`300,452` bytes) and `data/pcaps/e8_nodelay_off.pcap` (`298,805` bytes).
- **Observed `e8_nodelay_off.pcap` stall (`+54.2 ms` gap) + `ss -tin` (`ato:40`):**
  ```text
  1797501048.241641 IP 172.28.10.3.38254 > 172.28.10.10.9000: Flags [P.], seq 1:107, length 106
  1797501048.241687 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [.], ack 107
  1797501048.295905 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [P.], seq 1:240, length 239 (+54 ms)
  ```
- **Interpretation:** Disabling Nagle via `TCP_NODELAY=1` removes `40-54 ms` Delayed-ACK stalls and cuts E8 p95 latency (`464.27 ± 254.20 ms` vs `564.14 ± 324.52 ms`).

---

## Item 6: Socket Buffers & Flow Control (`E8`, `ss -tm`)

- **Observed `ss -tm` (`data/raw/docker_captures_detail.json`):** `skmem:(r0,rb131072,t0,tb87040,f2980,w1116,o0,bl0,d1)`.
- **Observed E8 buffer sweep (`exp_e8_tcp_tuning.py`):** Oversized `256 KiB` buffers reduced goodput (`92.43 ± 13.40` vs `123.02 ± 13.07 req/s`) and inflated `GET_PAPER` latency (`181.28 ± 47.61 ms` vs `99.84 ± 57.77 ms`); default autotuning / `16 KiB` limits fit short exam JSON frames cleanly.

---

## Item 7: Congestion Control & Lossy Mobile Links (`E6` / `E8`, `ss -tin`, `e6_mobile_loss.pcap`)

- **Captured `clients-mobile` `ss -tin` (`2 Mbps, 60±20 ms, 2%` loss, `data/pcaps/e6_mobile_loss.pcap` `300,106` bytes):**
  `cubic wscale:10,10 rto:408 rtt:141.418/46.74 ato:40 mss:1448 cwnd:7 ssthresh:7 bytes_sent:1904 bytes_retrans:243 bytes_acked:1661 retrans:0/1 minrtt:121`
- **Available Kernel Algorithms (`reno` vs `cubic` in Docker `docker_re_eval.json`):**
  `sysctl net.ipv4.tcp_available_congestion_control = reno cubic` (`tcp_bbr` kernel module is absent in WSL2 kernel `6.18.58.1`). Testing `clients-mobile` (`30` clients, `6` saves) gave comparable steady performance on short RPCs: `cubic` (`mean = 172.51 ms, p95 = 449.12 ms`) vs `reno` (`mean = 173.82 ms, p95 = 429.71 ms`).
- **Comparable-path fairness (`exp_e6_heterogeneous.py`):** Within each homogeneous path (`jains_within_group`), fairness exceeds `0.99`, and per-client fairness is `0.9981 ± 0.0004`.

---

## Item 8: Connection Reuse vs Per-Request TCP (`E4`) & SYN Cookies (`E7`)

- **Connection reuse (`exp_e4_time_wait.py`):** Persistent connections cut TCP handshakes **`11x`** (`30` vs `330`) and kept Docker server `timewait = 0` (`vs 2,550`).
- **SYN-cookie A/B proof (`data/raw/docker_re_eval.json`, `data/pcaps/e7_syn_flood.pcap`):** Under `hping3 -S --flood` with router `RST` drop and `somaxconn=16, tcp_max_syn_backlog=16`:
  - `net.ipv4.tcp_syncookies = 0`: `TcpExtSyncookiesSent = 0`, **`TcpExtTCPReqQFullDrop = 169,583`**, **`TcpExtListenDrops = 169,583`**.
  - `net.ipv4.tcp_syncookies = 1`: **`TcpExtSyncookiesSent = 81,866`**, **`TcpExtSyncookiesRecv = 52`**, **`TcpExtTCPReqQFullDrop = 0`**, **`TcpExtListenDrops = 0`**, sustaining `49/50` NAT-ed `clients-lab` completions.
