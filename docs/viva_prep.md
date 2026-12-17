# Viva Cross-Explanation & Reproducibility Reference

**Purpose:** Prepare both Member A (`areeshabadar-29`) and Member B (`Aleesha-786`) to cross-explain every layer of the system, trace numbers back to raw files, and reproduce any benchmark live during the viva.

---

## 1. Quick Architecture & Ownership Summary
- **Wire Protocol & Servers (`Member A`):** 4-byte `!I` length prefix + UTF-8 JSON (`protocol.py`), SQLite `WAL` (`synchronous=FULL`) dedicated writer thread with `group_commit` `SAVEPOINT` batches (`store.py`), authoritative server expiry & idempotent `(token, question_id, client_seq)` tracking (`session.py`), NAT-aware limits (`limits.py`), and three server concurrency models (`server_threaded.py` V1, `server_pool.py` V2, `server_async.py` V3) plus live demo portal (`demo_ui/`).
- **Network Emulation, Load & Evidence (`Member B`):** 6-container isolated `internal: true` Docker topology (`labnet/docker-compose.yml`), `tc` (`tbf` + `netem`) path shaping (`labnet/apply_profiles.sh`), `iptables` DNAT/SNAT router (`labnet/router_entrypoint.sh`), async seeded 2,000-client workload generator (`loadgen/`), kernel capture & Student-$t$ CI analysis (`experiments/capture.py`, `process_results.py`, `analytical_a.py`, `analytical_b.py`).

---

## 2. How Member A Explains Member B's Network Layer (`labnet/` & `loadgen/`)
1. **Why Docker Engine 29 needed DNAT + SNAT (`labnet/router_entrypoint.sh`):**  
   On Docker Engine 29 `internal: true` bridge networks, `DOCKER-INTERNAL` rules block cross-subnet forwarding directly to `172.28.10.10`. Therefore `exam-router` assigns aliases `172.28.10.{2,3,4,5}` on `server_net`, DNATs client traffic hitting `172.28.{20,30,40,50}.2` to `172.28.10.10:9000`, and SNATs all `clients-lab` hosts behind one shared NAT IP (`172.28.10.2`), while `hostel`, `mobile`, and `attacker` receive `172.28.10.{3,4,5}`.
2. **How `tc tbf` + `netem` works (`labnet/apply_profiles.sh`):**  
   Linux Traffic Control shapes egress on both client containers (uplink) and `exam-router` client-facing interfaces (downlink): `lab` (`100M, 2ms, 0%`), `hostel` (`10M, 15ms, 0.1%`), `mobile` (`2M, 60±20ms normal, 2%`). Verified via `ping` and `iperf3` in `data/raw/profile_verification.txt`.
3. **Why earlier `E1` runs had 24% errors and `jains_groups = 0.884`:**  
   - Reusing default `--seed 42` across all three containers generated identical `stu-42-XXXX` student IDs, causing the server's 1-connection-per-token protection (`bind_session`) to kick the sibling container's socket (`UnexpectedEOFError`). Assigning distinct container seeds (`1000/2000/3000`) dropped E1 errors to `0%`.
   - `jains_groups = 0.8838` measured total aggregate OK count across `50%/30%/20%` unequal group sizes (mathematically bounded at `0.8772`), whereas per-client (`0.9981`) and `jains_within_group` (`> 0.99`) confirm comparable-path fairness.

---

## 3. How Member B Explains Member A's Server & Correctness Layer
1. **Why `V3 Asyncio` beats `V1 Threaded` and `V2 ThreadPool` at `2,000` connections:**  
   - `V1` spawns one OS thread + stack per client (`~375 MB` RSS, `>1,000` threads), wasting RAM and context switches.
   - `V2` avoids thread explosion, but blocking `recv()` calls pin worker threads across think/autosave sleeps (`head-of-line` queuing stalls queued clients past timeouts).
   - `V3` multiplexes all `2,000` sockets on one `asyncio` event loop (`~70 MB` RSS) and offloads blocking SQLite calls to a capped `64`-thread helper pool feeding one serialized WAL writer thread.
2. **How `group_commit` guarantees identical crash durability to `per_save`:**  
   No `ACK` frame is ever written before SQLite's `COMMIT` (`PRAGMA synchronous=FULL`, WAL mode) returns on the writer thread. `group_commit` waits at most `5 ms` (`max_batch=512`), wraps each operation in its own `SAVEPOINT` inside one `BEGIN IMMEDIATE ... COMMIT` (`fsync`), and only releases `ACK`s once that shared `COMMIT` succeeds.
3. **Why SYN retries in `e2_syn_retrans.pcap` stayed linear through `5.11 s`:**  
   Verified live in `exam-server` and `clients-lab`: Linux `6.18.58.1` sets `net.ipv4.tcp_syn_linear_timeouts = 4` (`net.ipv4.tcp_syn_retries = 6`), sending linear `~1.02 s` retries through `5.112 s` before beginning exponential doubling (`+2.015 s` -> `7.127 s`).

---

## 4. Exact Live Reproducibility Commands
- **Unit, Concurrency, `SIGKILL`, Failed-`COMMIT`, Loadgen & Demo UI Tests (`27` tests):**
  `python -m pytest -v`
- **Live Interactive Professor Demo (`http://127.0.0.1:8080`):**
  `python -m demo_ui.app` (starts real TCP `server_async.py` underneath, supports live student exam + Kill Server `-9` + Auto-Reconnect `RESUME` + Wireshark/protocol frame log).
- **Linux Docker `labnet/` 5-Repeat 95% CI Suite (`E1`, `E3`, `E7`, `E8`, 30s Steady BW):**
  `python -u experiments/docker_5repeat_ci.py`
- **Single-Run Targeted Verification (`tcp_syn_linear_timeouts`, `E7` zero-retry, `E2` 7.1s pcap):**
  `python -u experiments/docker_verify_gaps.py` & `python -u experiments/docker_fix_e2_e3_e7.py`
- **5-Repeat `E2`, `E4`, `E6`, and Fat-Pipe `cwnd`-Limited `E8` Docker CIs:**
  `python -u experiments/docker_e2_e4_e6_e8_ci.py`

---

## 5. Member B Live Walkthrough & Git History Preparation (`Aleesha-786`)
Because PR #15+ fixes were committed under Member A during joint integration testing, Member B should be ready to walk through and defend these exact files and mechanisms live:
1. **`labnet/router_entrypoint.sh` & Docker Engine 29 `DOCKER-INTERNAL` Fix:**
   Show lines 14–34 explaining why `internal: true` bridges block direct inter-subnet routing in Docker Engine 29, necessitating per-group aliases (`172.28.10.{2,3,4,5}`), `PREROUTING` `DNAT` (`172.28.{20,30,40,50}.2 -> 172.28.10.10`), and `POSTROUTING` `SNAT` (keeping all `clients-lab` hosts behind `172.28.10.2`).
2. **`labnet/apply_profiles.sh` & `verify_profiles.sh`:**
   Demonstrate live `tc qdisc show` on `exam-router` and `clients-mobile` (`tbf` rate + `netem` delay/loss) and explain `iperf3` + `ping` verification (`data/raw/profile_verification.txt`).
3. **`loadgen/` & `experiments/process_results.py`:**
   Explain seeded `uniform`/`poisson`/`deadline_spike` arrivals, jittered auto-save, `compute_backoff_s`, and why `jains_within_group` / `jains_per_student_across_groups` (`> 0.997`) differs mathematically from `jains_groups` (`0.877`).
4. **Honest Git Commit Split Discussion:**
   Acknowledge candidly that core `labnet/`, `loadgen/`, and `E2..E8` scripts are under `Aleesha-786` (`8` commits), initial commits by Member A were under `Muhammad Saad Badar` (`18` commits on shared laptop global git config), and Docker-scale validation/fixes ran under `areeshabadar-29`; be prepared to answer live code/network questions on both sides equally.
