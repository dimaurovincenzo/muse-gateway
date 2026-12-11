# Architecture

## Components

```mermaid
flowchart TB
  subgraph Host["Gateway host (e.g. Raspberry Pi with the paired Muse Gadget SDK)"]
    direction TB
    subgraph GW["muse-gateway (one process, asyncio)"]
      PUB["Public listener 127.0.0.1:8790<br/>native + OpenAI routes, /v1/docs"]
      ADM["Admin listener 127.0.0.1:8791<br/>/admin/*, /setup, /metrics"]
      SET["Setup page + pairing tools<br/>setup_web, pairing_tools"]
      EXP["Experimental sign-in<br/>off by default, isolated module"]
      MW["Middlewares<br/>auth (SHA-256 lookup), rate limit, body limit, JSON logs, metrics"]
      Q["TurnQueue<br/>per-chat lock + global semaphore"]
      BE["MuseBackend<br/>turn, history, files, TTS"]
      LINK["MuseLink<br/>own LinkSession, reconnect"]
      ST[("SQLite<br/>tokens, files")]
      FS[("files/<br/>voice audio")]
    end
    CLI["muse-gateway-admin (root)"] --> ADM
    TUN["Browser via SSH tunnel"] --> ADM
    SDKDIR[("SDK state dir<br/>pairing.json 0600")]
    PROXY["Reverse proxy (Caddy, TLS)"] --> PUB
  end
  PUB --> MW --> Q --> BE --> LINK
  MW --> ST
  BE --> FS
  ADM --> ST
  ADM --> SET --> SDKDIR
  SET -.-> EXP
  LINK --> SDKDIR
  LINK -- "Noise link (Muse Gadget SDK)" --> VM[("Muse VM")]
```

- **Public listener** — the only port the proxy forwards. Every route except `/v1/health`, `/v1/openapi.json`
  and `/v1/docs` needs a Bearer token.
- **Admin listener** — a second aiohttp site bound to loopback that refuses non-loopback peers. The
  `/admin/*` routes need their own token (`MGW_ADMIN_TOKEN_FILE`); `/metrics` is open to loopback only.
- **Setup page** — `/setup` on the admin listener, with its own sign-in (one-time setup token) instead of the
  admin token; it reads and, during setup, writes the SDK state directory. See [setup.md](setup.md).
- **MuseLink** — the gateway's own `LinkSession` (`register_device=False`) on the pairing of the host, so it
  does not interfere with other gadget services on the same pairing. A `LinkSession` can run only once,
  so on failure a new one is created; `/v1/health` reports the link state.
- **TurnQueue** — Muse accepts one in-flight message per chat, so turns are serialized per chat; a global
  semaphore (`MGW_MAX_CONCURRENT_TURNS`) protects the shared link. Waiting longer than `MGW_QUEUE_WAIT_S`
  returns `503`.

## Token to chat model

```mermaid
erDiagram
  TOKEN ||--|| SIDE_CHAT : "session_id"
  TOKEN ||--o| UTIL_CHAT : "util_session_id (audio endpoints)"
  TOKEN ||--o{ FILE : produces
  TOKEN {
    string id "tok_..."
    string token_hash "sha256, clear token never stored"
    string session_id "UUID of the Muse side chat"
    string util_session_id "second chat for /v1/audio/*"
    float rate_per_min
    int revoked_at "never deleted"
  }
  FILE {
    string id
    string kind "image | voice"
    string muse_path "file on the Muse VM"
    string local_path "cached voice audio"
  }
```

- Creating a token generates a new UUID and sends an intro message, which makes Muse create the side chat
  (the ack carries `is_thread: true`). If that fails the token is revoked immediately.
- The Gadget SDK cannot list chats (`403`), so the database is the registry of chats.
- `/v1/audio/speech` and `/v1/audio/transcriptions` use a second chat per token, so utility calls do not
  pollute the token's conversation.
- The owner's main chat (`session_id = None`) is never used: every send and subscribe carries a session id.

## Turn lifecycle

```mermaid
sequenceDiagram
  autonumber
  participant C as Client
  participant G as Gateway
  participant Q as TurnQueue
  participant M as Muse (side chat)
  C->>G: POST /v1/chat (Bearer)
  G->>G: hash token, rate limit
  G->>Q: acquire(chat)
  Q-->>G: slot (or 503 after queue wait)
  G->>M: subscribe(session_id)
  G->>M: send_chat / send_image / send_voice
  M-->>G: ack (message id)
  loop events
    M-->>G: status, text deltas, attachments
    G-->>C: SSE delta (stream endpoints)
  end
  Note over G,M: quiet window: Muse may start a second round (announcement, tool, answer)
  G->>M: /chat/history?session_id
  M-->>G: definitive messages after our user message
  opt voice output
    G->>M: fetch generated audio or stream TTS of the final message
  end
  G-->>C: TurnResult (final text, messages, images, audio, timings)
```

The answer is always settled from the chat history after a quiet period (`MGW_TEXT_QUIET_S`,
`MGW_VOICE_QUIET_S`, capped by `MGW_VOICE_LINGER_MAX_S`). This covers a dropped event stream and the
two-round voice pattern, where Muse first says "let me check..." and answers after a tool call.

## Security model

```mermaid
flowchart LR
  I((Internet)) -->|HTTPS 443| P[Proxy]
  P -->|"/prefix/* only"| PUB[8790 public]
  P -.->|never forwarded| ADM[8791 admin + metrics]
  R[root on host] --> ADM
  T[SSH tunnel] -->|"/setup, one-time token"| ADM
  PUB -->|token -> one chat| SC[side chat]
  PUB -.->|no route| MAIN[main chat]
```

- Tokens: `mgw_` + 256 random bits, SHA-256 stored, plain value shown once (or written to a 0600 file).
- Revocation keeps the row (audit), the token stops working at once.
- Files are scoped per token: a file id from another token answers `404`.
- `image_url`: http/https only, every resolved address must be public (no loopback, private, link-local,
  reserved), redirects are re-checked, size and time are capped.
- Logs are JSON with metadata only; a formatter redacts anything that looks like a token.
- Setup page: loopback `Host` only, proxy headers refused, one-time setup token, CSRF, strict CSP, 404 when
  closed. The experimental sign-in is off by default and keeps every secret in memory.
- systemd sandbox: `ProtectSystem=strict`, write access only to the data directory, no new privileges,
  restricted address families, memory cap.

## Observability

Prometheus metrics on the admin listener (`/metrics`):

| Metric | Type | Labels |
|---|---|---|
| `mgw_http_requests_total` | counter | route, status |
| `mgw_turn_seconds` | histogram | kind, outcome |
| `mgw_first_text_seconds` | histogram | kind |
| `mgw_queue_wait_seconds` | histogram | |
| `mgw_turns_inflight`, `mgw_turns_queued` | gauge | |
| `mgw_link_up` | gauge | |
| `mgw_link_reconnects_total` | counter | reason |
| `mgw_auth_failures_total` | counter | reason |
| `mgw_rate_limited_total` | counter | |
| `mgw_tokens_active` | gauge | |
| `mgw_history_recoveries_total` | counter | |

Logs go to stdout (journald under systemd), one JSON object per line.
