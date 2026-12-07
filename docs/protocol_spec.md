# Online-Exam Protocol Specification (v1)

**Project:** CSC340 Computer Networks — Transport-Layer Design, Load Testing and Hardening of a Scalable Online-Exam Server  
**Owner:** Member A (Server and Correctness)

---

## 1. Transport & Framing

All communication runs over a persistent **TCP** connection using **4-byte big-endian unsigned integer (`!I`) length-prefixed JSON frames**:

```text
+--------------------+------------------------------------------+
| Length (4 bytes)   | UTF-8 JSON Payload (Length bytes)        |
| network byte order | {"type": "...", "seq": ..., ...}         |
+--------------------+------------------------------------------+
```

- **Maximum Frame Size:** `65536` bytes (64 KiB) by default to bound memory per connection and protect against malformed/hostile payloads.
- **Partial Reads & Writes:** Both client and server must loop (`recv_exact` / `send_all` or `StreamReader.readexactly` / `StreamWriter.drain`) because TCP is a byte stream and does not preserve message boundaries.
- **Connection Ownership:** One persistent connection per active student session. After a normal `SUBMIT` `ACK`, the **client closes first** so `TIME_WAIT` stays on the client side rather than accumulating on the server. The server initiates close only on idle timeout, read/header timeout, or abusive/excess connections.

---

## 2. Message Types

### 2.1 Client → Server Requests

| Type | Required Fields | Optional Fields | Purpose |
| :--- | :--- | :--- | :--- |
| `LOGIN` | `type`, `seq`, `student_id`, `exam_id` | `client_group` | Authenticate/enroll student, issue `session_token`, start/return exam timer. |
| `GET_PAPER` | `type`, `seq`, `token` | — | Fetch the exam questions and authoritative remaining time. |
| `SAVE` | `type`, `seq`, `token`, `question_id`, `answer` | — | Durably store an answer. Idempotent on `(token, question_id, seq)`. |
| `HEARTBEAT` | `type`, `seq`, `token` | — | Keep session alive, detect half-open peers, sync remaining time. |
| `SUBMIT` | `type`, `seq`, `token` | — | Finalize exam submission. One-way idempotent state transition. |
| `RESUME` | `type`, `seq`, `token` | — | Re-attach after disconnect/server restart; returns saved answers summary. |

### 2.2 Server → Client Responses

Every server response includes `type`, `ok` (boolean), `seq` (echoed client sequence number, or `0` if unparseable), `server_ts` (Unix epoch float), and `remaining_s` (authoritative seconds remaining, `0.0` when expired or unauthenticated).

| Type | Trigger | Key Fields |
| :--- | :--- | :--- |
| `ACK` | Successful `LOGIN`, `SAVE`, `HEARTBEAT`, `SUBMIT`, `RESUME` | `ok: true`, `request_type`, `seq`, `remaining_s`, `token` (on `LOGIN`/`RESUME`), `status` (`ACTIVE`/`SUBMITTED`/`EXPIRED`), `duplicate` (bool), `saved_questions` (on `RESUME`) |
| `PAPER` | Successful `GET_PAPER` | `ok: true`, `seq`, `remaining_s`, `exam_id`, `questions` (list) |
| `ERROR` | Validation, auth, state, deadline, or overload failure | `ok: false`, `seq`, `error_code`, `message`, `remaining_s`, `retry_after_ms` (on `BUSY`) |

---

## 3. Error Codes

| Code | Meaning | Client Action |
| :--- | :--- | :--- |
| `BUSY` | Global connection cap, pre-login IP cap, or in-flight limit reached | Back off with exponential jitter (`retry_after_ms` hint). |
| `EXPIRED` | Authoritative exam timer reached `0` | Stop sending `SAVE`; transition to finished UI. |
| `BAD_SEQ` | Missing, negative, or non-integer `seq` | Fix request sequence number before retrying. |
| `BAD_REQUEST` | Malformed JSON, unknown `type`, missing fields, or oversized frame | Do not retry identical malformed payload. |
| `UNAUTHORIZED` | Unknown or invalid `token` | Re-run `LOGIN` or abort. |
| `ALREADY_SUBMITTED` | `SAVE` sent after `SUBMIT` has been committed | Treat exam as finalized. |
| `RATE_LIMITED` | Per-session request rate exceeded | Wait before next request. |
| `INTERNAL_ERROR` | Unexpected server-side storage failure | Retry with backoff. |

---

## 4. Session State Diagram

```mermaid
stateDiagram-v2
    [*] --> Unauthenticated: TCP Connect
    Unauthenticated --> Active: LOGIN (new or existing active session)
    Active --> Active: GET_PAPER / SAVE / HEARTBEAT / RESUME
    Active --> Submitted: SUBMIT (durable commit)
    Submitted --> Submitted: SUBMIT (idempotent replay returns original ACK)
    Active --> Expired: Server clock >= expires_at
    Submitted --> [*]
    Expired --> [*]
```

---

## 5. Sequence Diagrams

### 5.1 `LOGIN` & `GET_PAPER`
```mermaid
sequenceDiagram
    participant C as Client
    participant S as Exam Server
    participant DB as SQLite WAL

    C->>S: LOGIN(seq=1, student_id, exam_id)
    S->>DB: Create/Load session (authoritative expires_at)
    DB-->>S: Committed
    S-->>C: ACK(seq=1, token, remaining_s, status=ACTIVE)
    C->>S: GET_PAPER(seq=2, token)
    S-->>C: PAPER(seq=2, questions, remaining_s)
```

### 5.2 Idempotent `SAVE` (Durable ACK)
```mermaid
sequenceDiagram
    participant C as Client
    participant S as Exam Server
    participant DB as SQLite WAL

    C->>S: SAVE(seq=3, token, qid="Q1", answer="B")
    S->>DB: BEGIN IMMEDIATE; INSERT/UPDATE answer + ack; COMMIT
    Note over S,DB: ACK is NEVER sent before commit completes
    DB-->>S: fsync / group commit complete
    S-->>C: ACK(seq=3, request_type=SAVE, duplicate=false, remaining_s)

    Note over C,S: Packet/ACK lost or client retries same seq
    C->>S: SAVE(seq=3, token, qid="Q1", answer="B")
    S->>DB: Lookup (token, qid="Q1", seq=3)
    DB-->>S: Stored ACK found (no new write)
    S-->>C: ACK(seq=3, request_type=SAVE, duplicate=true, remaining_s)
```

### 5.3 Disconnect, Crash & `RESUME`
```mermaid
sequenceDiagram
    participant C as Client
    participant S as Exam Server
    participant DB as SQLite WAL

    Note over S: Server crashes (SIGKILL) and restarts
    S->>DB: Open SQLite WAL & recover committed state
    C->>S: TCP Reconnect (with exponential backoff + jitter)
    C->>S: RESUME(seq=4, token)
    S->>DB: Query session & saved_questions map
    DB-->>S: Session + {Q1: seq 3, ...}
    S-->>C: ACK(seq=4, request_type=RESUME, status, remaining_s, saved_questions)
```

### 5.4 Final `SUBMIT` (Client Closes First)
```mermaid
sequenceDiagram
    participant C as Client
    participant S as Exam Server
    participant DB as SQLite WAL

    C->>S: SUBMIT(seq=5, token)
    S->>DB: Mark SUBMITTED + store ACK; COMMIT
    DB-->>S: Committed
    S-->>C: ACK(seq=5, request_type=SUBMIT, status=SUBMITTED, remaining_s)
    C->>S: FIN (Client initiates close -> TIME_WAIT on client)
```
