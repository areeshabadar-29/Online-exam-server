# Transport-Layer Evidence & Annotated Captures — Linux Docker + Local Runs (Task B10)

**Scope:** All 8 required transport-layer items verified inside the Linux Docker `labnet/` topology (`Linux 6.18.58.1-microsoft-standard-WSL2 x86_64`), packet captures (`data/pcaps/`), kernel counters (`ss`, `nstat`, `/proc/net/sockstat`), and 5-repeat 95% CI runs (`SETTINGS.md`).

> **Verified `tc` + `iperf3` Path Profiles (`data/raw/profile_verification.txt`):**
> - `clients-lab` (`100M, 2ms, 0%`): `ping avg = 5.480 ms`, `iperf3 = 92.4 Mbits/sec`
> - `clients-hostel` (`10M, 15ms, 0.1%`): `ping avg = 35.895 ms`, `iperf3 = 13.3 Mbits/sec`
> - `clients-mobile` (`2M, 60±20ms, 2%`): `ping avg = 132.154 ms`, `iperf3 = 2.09 Mbits/sec` (`34` retransmits)

---

## Item 1: Listen Backlog & Accept Queue (`E2`, 5-Repeat Docker 2,000-Client CIs)

- **Captured counters (`data/raw/docker_e2_burst.json` + 5-repeat CIs in `data/raw/docker_e2_e4_e6_e8_ci.json`):**
  - `somaxconn=16, backlog=16, win=5.0s` (`2,000` logins, 5 Docker repeats): **`TcpExtListenOverflows = 764.8 ± 417.3`**, **`TcpExtListenDrops = 764.8 ± 417.3`**, `error_records = 188.6 ± 199.7` (single run reached `1,036` overflows, `ss -ltn Send-Q = 16`, `/proc/net/sockstat`: `tw 1078`).
  - `somaxconn=128, backlog=128, win=10.0s`: `TcpExtListenOverflows = 0`, `TcpExtListenDrops = 0`, `error_records = 10`.
  - `somaxconn=1024, backlog=1024, win=10.0s` (5 Docker repeats): **`TcpExtListenOverflows = 0.0 ± 0.0`**, **`TcpExtListenDrops = 0.0 ± 0.0`**, `error_records = 0.0 ± 0.0`, `2,000.0 ± 0.0` completed.
  - **`somaxconn=1024, backlog=1024, win=60.0s` (`2,000` logins, 5 Docker repeats, `data/raw/docker_missing_evidence.json`):** **`2,000.0 ± 0.0`** completed, **`0.0 ± 0.0`** overflows/drops/errors, `setup_p95 = 146.15 ± 4.70 ms`, **`login_p95 = 647.40 ± 213.72 ms`** (`432.67–821.60 ms`, meeting `< 2 s`).
- **Interpretation:** Bursts exceeding `min(backlog, somaxconn)` overflow the completed-accept queue and increment `ListenOverflows`/`ListenDrops`. Raising both to `1024` eliminates accept drops.

---

## Item 2: SYN Queue & SYN Retransmission (`E2`, `data/pcaps/e2_syn_retrans.pcap`)

- **Verified Kernel Sysctls (`data/raw/docker_re_eval.json` -> `syn_sysctls`):**
  `net.ipv4.tcp_syn_linear_timeouts = 4`, `net.ipv4.tcp_syn_retries = 6`, `net.ipv4.tcp_synack_retries = 5`, `net.ipv4.tcp_rto_min_us = 200000`.
- **Observed `.pcap` trace (`data/pcaps/e2_syn_retrans.pcap`, `28,824` bytes, `320` tcpdump lines, `20` multi-retry chains):**
  ```text
  src_port 45512 -> 172.28.10.10:9000 Flags [S] (SYN-ACKs dropped for 8.5s on router)
    t = 0.000s (SYN #1)
      +1.014s (retry #1) -> +1.024s (retry #2) -> +1.024s (retry #3)
      -> +1.024s (retry #4) -> +1.026s (retry #5, cumulative 5.112s)
      -> +2.015s (retry #6, cumulative 7.127s)
  ```
- **Interpretation:** Unlike older Linux/RFC 6298 pure doubling (`1, 3, 7 s`), Linux `6.18.58.1` defaults to `tcp_syn_linear_timeouts = 4`, emitting linear `~1.02 s` retries up to `5.112 s` before beginning exponential doubling (`+2.015 s` -> `7.127 s` cumulative).

---

## Item 3: `TIME_WAIT` & the `tcp_fin_timeout` Myth (`E4`, `data/pcaps/e4_time_wait.pcap`)

- **Observed Linux `ss -s` & FIN direction (`data/raw/docker_captures_detail.json`):**
  - `per_request` bursts drove server `ss -s` to `TCP: 2567 (estab 0, closed 2565, timewait 2550)`, whereas persistent client-close kept server `timewait 0` (`TCP: 17, estab 0, closed 15, timewait 0`).
  - `data/pcaps/e4_time_wait.pcap` (`1,109,268` bytes, `1,120` FINs) captures client `172.28.10.2` transmitting the active `Flags [F.]` first, placing `2MSL` (`60 s`) `TIME_WAIT` on clients rather than the server.
  - Local 5-repeat `exp_e4_time_wait.py`: `persistent_client_close` (`30` handshakes, `12.4 ± 7.06` peak `TIME_WAIT`) vs `per_request_server_close` (`330` handshakes, `297.8 ± 38.77` peak `TIME_WAIT`).
  - Linux `net.ipv4.tcp_fin_timeout` controls orphaned **`FIN-WAIT-2`** only, not `TIME_WAIT` (RFC 9293 Section 3.5). Verified directly in Docker (`data/raw/docker_missing_evidence.json` -> `e4_tcp_fin_timeout_ab`, `15` simulated orphaned half-closed server sockets leaving `ACK` unread):
    - With `SERVER_FIN_TIMEOUT=15`: `FIN-WAIT-2` dropped from **`15` (`t=2 s`) -> `0` (`t=22 s`)**, while `TIME_WAIT` remained **`1,532`** at `t=22 s` (`2,751` at `t=2 s`).
    - With `SERVER_FIN_TIMEOUT=60`: `FIN-WAIT-2` remained **`15` (`t=2 s`) -> `15` (`t=22 s`)** still open (`TIME_WAIT` at `60` -> `30`).

---

## Item 4: Keep-Alive vs Application Heartbeat (`E6`, `ss -o`)

- **Observed Linux `ss -o` output (`data/raw/docker_captures_detail.json`):**
  `tcp 0 0 172.28.10.10:9000 172.28.10.4:54842 timer:(keepalive,57sec,0)`
- **Interpretation:** Application `HEARTBEAT` (`15 s`, `read_timeout = 45.0 s`, verified via silent-drop test at `1.503 s` for `1.5 s` timeout) reclaims half-open peers `2.4x` faster than tuned `SO_KEEPALIVE` (`60 + 10 x 5 = 110 s`) and `175x` faster than Linux's 2-hour default (`7,875 s`).

---

## Item 5: Nagle's Algorithm & Delayed ACK (`E8`, `e8_nodelay_on.pcap` vs `e8_nodelay_off.pcap`)

- **Captured pcaps:** `data/pcaps/e8_nodelay_on.pcap` (`300,452` bytes) and `data/pcaps/e8_nodelay_off.pcap` (`298,805` bytes).
- **Observed `e8_nodelay_off.pcap` stall (`+54.2 ms` gap) + `ss -tin` (`ato:40`):**
  ```text
  1797501048.241641 IP 172.28.10.3.38254 > 172.28.10.10.9000: Flags [P.], seq 1:107, length 106
  1797501048.241687 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [.], ack 107
  1797501048.295905 IP 172.28.10.10.9000 > 172.28.10.3.38254: Flags [P.], seq 1:240, length 239 (+54 ms)
  ```
- **Controlled 5-repeat `2,000`-submit `5 s` deadline spike A/B (`docker_missing_evidence.json` -> `e3_2000_nodelay_ab_5repeat_ci`):** On single-shot `SUBMIT` requests under disk queue saturation (`group_commit`), `TCP_NODELAY=True` (`2,000.0 ± 0.0` submitted, `span = 7.241 ± 2.524 s`, `submit_p95 = 478.48 ± 423.22 ms`, `p99 = 798.04 ± 456.40 ms`) and `TCP_NODELAY=False` (`2,000.0 ± 0.0`, `span = 7.280 ± 2.626 s`, `submit_p95 = 358.80 ± 232.92 ms`, `p99 = 636.54 ± 451.49 ms`) show **overlapping 95% CIs** because single-RPC `SUBMIT` finishes after one send/ACK exchange where SQLite batch commit latency dominates over Nagle's `40 ms` Delayed ACK stall (unlike pipelined multi-RPC `E8` traffic).
- **Interpretation:** Enabling `TCP_NODELAY=1` removes `40–54 ms` Delayed-ACK stalls in interactive multi-RPC sessions (`E8` p95 `464.27 ± 254.20 ms` vs `564.14 ± 324.52 ms`), while single-shot `E3` submits are disk-queue bound rather than Nagle-bound.

---

## Item 6: Socket Buffers & Flow Control (`E8`, `ss -tm`)

- **Observed `ss -tm` (`data/raw/docker_captures_detail.json`):** `skmem:(r0,rb131072,t0,tb87040,f2980,w1116,o0,bl0,d1)`.
- **Observed E8 buffer sweep (`exp_e8_tcp_tuning.py`):** Oversized `256 KiB` socket buffers degraded goodput (`92.43 ± 13.40` vs `123.02 ± 13.07 req/s`) and raised `GET_PAPER` latency (`181.28 ± 47.61 ms` vs `99.84 ± 57.77 ms`). Default Linux autotuning or `16 KiB` limits fit short exam frames cleanly.

---

## Item 7: Congestion Control & Lossy Mobile Links (`E6` / `E8`, `ss -tin`, `e6_mobile_loss.pcap`)

- **Captured `clients-mobile` `ss -tin` (`2 Mbps, 60±20 ms, 2%` loss, `data/pcaps/e6_mobile_loss.pcap` `300,106` bytes):**
  `cubic wscale:10,10 rto:408 rtt:141.418/46.74 ato:40 mss:1448 cwnd:7 ssthresh:7 bytes_sent:1904 bytes_retrans:243 bytes_acked:1661 retrans:0/1 minrtt:121`
- **Available Kernel Algorithms (`reno` vs `cubic` 5-Repeat 95% CIs in Docker, `docker_5repeat_ci.json` & `docker_e2_e4_e6_e8_ci.json`):**
  `sysctl net.ipv4.tcp_available_congestion_control = reno cubic` (`tcp_bbr` module is unavailable in WSL2 kernel `6.18.58.1`).
  - **Short exam RPCs (`30` clients x `6` small saves):** `cubic` (`mean = 172.51 ms, p95 = 449.12 ms`) and `reno` (`mean = 173.82 ms, p95 = 429.71 ms`) finish within Initial Congestion Window (`cwnd = 10`).
  - **Multi-MSS 2 Mbps mobile transfers (`25` students x `72 KB`, 5 repeats):** `cubic` (`p95 = 9,551.69 ± 211.47 ms`, `goodput = 1,293.40 ± 97.01 kbps`) vs `reno` (`p95 = 10,286.24 ± 798.80 ms`, `goodput = 1,283.55 ± 68.62 kbps`) — overlapping 95% CIs (`~8.5 s` delay reflects 25 flows sharing the `2 Mbps` `tbf` pipe).
  - **Fat-pipe `cwnd`-limited transfers (`100 Mbps` bridge, `120 ms` RTT, `1.5%` loss, `2` flows x `960 KB`, 5 repeats):** `cubic` (`goodput = 1,422.73 ± 140.53 kbps`, `elapsed = 11,622.56 ± 1,520.65 ms`) vs `reno` (`goodput = 1,358.14 ± 164.33 kbps`, `elapsed = 12,002.51 ± 1,294.78 ms`). Even without a `tbf` bandwidth cap, `1.5%` loss limits steady `cwnd` near `~10 MSS`, placing `cubic` in its TCP-friendly Reno region (**no statistically significant difference between `cubic` and `reno`**).
- **Comparable-path fairness (`docker_e2_e4_e6_e8_ci.json`, 200 clients x 5 Docker repeats):** `jains_lab = 0.9980 ± 0.0010`, `jains_hostel = 0.9977 ± 0.0008`, `jains_mobile = 0.9982 ± 0.0016`, `jains_per_student_across_groups = 0.9999 ± 0.0001`, `jains_clients = 0.9979 ± 0.0004`.

---

## Item 8: Connection Reuse (`E4`) & Kernel Counters for SYN Cookies (`E7`)

- **Connection reuse (`exp_e4_time_wait.py`):** Persistent connections cut handshakes **`11x`** (`30` vs `330`) and kept Docker server `timewait = 0` (`vs 2,550`).
- **SYN-cookie 5-repeat 95% CI proof (`data/raw/docker_5repeat_ci.json`, `data/pcaps/e7_syn_flood.pcap`):** Under `hping3 -S --flood` with router `RST` drop, `somaxconn=16`, and `tcp_max_syn_backlog=16` (`SYN_RECV = 18`):
  - **Without client retries (`max_retries=0`, `disconnect_prob=0.0`, 5 repeats each):**
    - `tcp_syncookies = 0`: **`0.0 ± 0.0 / 50`** legit (`p95 = 2,004.38 ± 1.31 ms`), `TcpExtSyncookiesSent = 0`, **`TcpExtTCPReqQFullDrop = 138,279.2 ± 7,256.4`**.
    - `tcp_syncookies = 1`: **`50.0 ± 0.0 / 50`** legit (`p95 = 162.97 ± 130.59 ms`), **`TcpExtSyncookiesSent = 31,662.4 ± 3,932.0`**, **`TcpExtSyncookiesRecv = 50.0 ± 0.0`**, **`TcpExtTCPReqQFullDrop = 0.0 ± 0.0`**.
  - **With default `full_exam` retries (`max_retries=5`, `disconnect_prob=0.05`):** Both `cookies=0` (`169,583` drops) and `cookies=1` (`81,866` cookies sent, `0` drops) finished `49 / 50` because 5-attempt client backoff recovered from SYN drops while `5%` random disconnects accounted for the 1 unfinished client.
