# Design 2e: signed customer sessions and voice WebSocket auth

Status: **built** (2026-12-09): steps 2e-1 to 2e-4 (`364b0b7`, `0c20d40`, `c79a981`, and the WebSocket commit). Plan item 2, last part. Line numbers refer to commit `57497e3`.

## 1. The problem

There are two holes, and both come down to the server trusting the client about who it is.

**A. The client picks its own customer ID.**
- `/chat` reads `player_id` from the body (`server.py:471`). `/create-call` reads `customer_id` from the query string (`:392`).
- The browser makes the ID up: `'user_' + Math.random()…` (`demo.html:818`, `widget.js:29`).
- Whatever ID is sent, that customer's last 10 messages go into the prompt (`:489`). So anyone who knows or guesses an ID can:
  - **read** that customer's history ("repeat what we discussed"), and
  - **write** to it, poisoning their next conversation.

**B. Anyone can open the voice WebSocket.**
- `/llm-websocket/{call_id}` (`:723`) accepts any connection.
- Whoever connects sends a `call_details` event, and the server takes `customer_id` from its `metadata` (`:594-598`).
- So a stranger can claim any customer, read that history, and use your OpenAI key with no rate limit.

**What Retell offers.** Retell's docs say it "sends no auth headers on this WebSocket". It suggests two protections:
- a secret in the URL (a path segment or query string), or
- allowlisting its outbound IP, `100.20.5.228`.

For **webhooks** (a different feature), Retell signs requests with HMAC-SHA256 in `X-Retell-Signature`. That doesn't apply to the LLM socket.

## 2. Goals and non-goals

**Goals**
- The **server** creates every customer ID. A client can only use an ID the server gave it.
- Only Retell can open the voice WebSocket.
- No new dependency; offline tests for every rule.

**Not in scope (said plainly, because an interviewer will ask)**
- **Knowing *who* the customer is.** This design proves "the same browser as before", not "this is Jane Smith". To link a chat to a logged-in user of the business's site, the business's own backend would request the token for its user (section 7).
- Revoking one session before it expires (see trade-offs).
- Moving rate limits to Redis (plan item 9).

## 3. Design

### 3a. Session tokens for chat and voice

```mermaid
sequenceDiagram
  participant B as Browser (demo.html / widget.js)
  participant S as Server
  B->>S: POST /session (no token yet)
  S->>S: customer_id = "c_" + random 16 bytes
  S-->>B: token = v1.<customer_id>.<expiry>.<signature>
  B->>B: store token in localStorage
  B->>S: POST /chat  Authorization: Bearer <token>  {message}
  S->>S: check signature + expiry → customer_id
  S-->>B: reply (body's player_id is ignored)
```

- **New `POST /session`:**
  - If there's no valid token, it creates a new customer ID with `secrets.token_urlsafe`. That ID can't be guessed, unlike `Math.random`.
  - It returns a signed token. If a still-valid token is sent, it returns a fresh token **for the same ID**, so history survives renewal.
  - It is rate-limited per IP, so an attacker can't mint tokens without limit.
- **Token format:** `v1.<customer_id>.<expiry_unix>.<sig>`, where `sig = HMAC-SHA256(SESSION_SECRET, "v1.<customer_id>.<expiry>")`.
  - About 30 lines with the standard library (`hmac`, `secrets`, `base64`). It's the same idea as a JWT, without the library and its algorithm options.
  - Signatures are compared in constant time, as with the admin key.
  - Expiry: 30 days.
- **`/chat` and `/create-call`** need `Authorization: Bearer <token>` and take `customer_id` **only** from the token.
  - A missing, bad or expired token → 401 → the frontend calls `/session` once and retries.
  - `player_id` in the body is ignored. It stays accepted so old clients get a clear 401, not a crash.
- **New `SESSION_SECRET` env var.** If it's empty, `/session`, `/chat` and `/create-call` return 503 (closed), the same rule as `ADMIN_API_KEY`. The template gets a placeholder, and the server logs a clear warning at startup.

### 3b. Voice WebSocket: secret path

```mermaid
sequenceDiagram
  participant B as Browser
  participant S as Server
  participant R as Retell
  B->>S: POST /create-call  Bearer <token>
  S->>R: create-web-call (metadata.customer_id from token)
  R-->>S: call_id, access_token
  S->>S: store call_id → customer_id
  S-->>B: access_token
  R->>S: WS /llm-websocket/<LLM_WS_SECRET>/<call_id>
  S->>S: secret matches? else close (4401)
  R->>S: call_details {metadata.customer_id}
```

- In the Retell dashboard, set the agent's LLM WebSocket URL to `wss://<host>/llm-websocket/<LLM_WS_SECRET>`. Retell adds `/<call_id>` itself.
- The new route is `/llm-websocket/{secret}/{call_id}`. A wrong or missing secret → reject before reading any event.
- **The old route `/llm-websocket/{call_id}` is removed.** Leaving it would keep the hole open.
- **Why a path segment and not a query string:** Retell's docs say the call ID is "appended as the final path segment", but don't say what happens to a query string. A path segment has no such ambiguity.
- **Why the metadata becomes trustworthy:** only Retell knows the secret, and Retell only sends the metadata **our server** set at `/create-call`, from the token.
- **Defense in depth (optional):** prefer the stored `call_id → customer_id` mapping (`db.py:149`) over `call_details` metadata. Today the code does the reverse (`:594-598`).
- **Not chosen: IP allowlist on `100.20.5.228`.** It's one published address with no promise it won't change. Behind Railway it depends on `TRUSTED_PROXY_HOPS` being right, and it would break local testing through ngrok. The secret path covers the same risk with fewer moving parts.

### 3c. Frontends

`demo.html` and `widget.js` get one helper, `ensureSession()`:
- It calls `POST /session`, sending the stored token if there is one, and stores the result.
- On a 401 from `/chat` or `/create-call`, it gets a new session once and retries.
- The visible "Session:" label shows the first characters of the server ID.

**Migration:** old IDs like `user_xxxxxxxx` are dropped, so existing demo users lose their history once. Accepting old IDs would keep the exact hole we're closing.

## 4. Trade-offs

| Choice | Gain | Cost |
|---|---|---|
| Stateless signed token (not a DB session table) | No DB read per request; works across instances | Can't revoke one token early; rotating `SESSION_SECRET` logs everyone out |
| Token in `localStorage` | Survives reloads, like today's ID | Any script on the host page can read it. An HttpOnly cookie is safer, but cross-site cookies on an embedded widget are increasingly blocked by browsers |
| Anonymous identity | No login needed | Proves "same browser", not "same person" |
| Secret in the URL path | Retell's own suggestion; nothing to run | The secret may show up in proxy or Retell logs; rotate it if it leaks |
| Closed when secrets unset | A forgotten env var can't open the system | Local setup needs two more env vars |

## 5. Tests (offline, written to fail first)

1. Token round trip: sign → verify → same `customer_id`.
2. A tampered ID, tampered expiry, wrong secret or expired token → rejected.
3. `/session` with no token → new `c_…` ID; with a valid token → **same** ID, later expiry.
4. `/chat` with no token or a bad one → 401; with a token for A plus `player_id: B` in the body → history loaded for **A**.
5. `/create-call` puts the token's ID in the Retell metadata and the call mapping.
6. WebSocket: wrong or missing secret → closed before any event; the right secret → `call_details` accepted. The old route → 404.
7. `SESSION_SECRET` unset → 503 on `/session`, `/chat`, `/create-call`.
8. `/session` rate limit: request 31 within a minute → 429.

## 6. Build order (one commit each)

| Step | What | Files | Effort |
|---|---|---|---|
| 2e-1 | Token sign/verify + `POST /session` | `retell/sessions.py` (new), `server.py`, `config.py` | S |
| 2e-2 | `/chat` and `/create-call` require the token | `server.py` | S |
| 2e-3 | Frontends use `ensureSession()` | `demo.html`, `widget.js` | S |
| 2e-4 | WebSocket secret path; remove old route | `server.py`, README (Retell dashboard step) | S |

2e-2 and 2e-3 must ship together: after 2e-2 alone, the current frontends can't chat. I'll keep them as separate commits and push them together.

**Your manual steps when deploying:**
- Set `SESSION_SECRET` and `LLM_WS_SECRET` (long random values).
- Update the agent's WebSocket URL in the Retell dashboard.

## 7. Later: real customer identity

If a business wants chats tied to its logged-in users, it calls `POST /session` from **its backend**, with a per-tenant API key and its user ID, and gives the token to its page. Then the same history follows the user across devices, and nobody can pose as them. This needs per-tenant keys (multi-tenancy), so it belongs with plan item 9 or later.

## Sources

- [Retell: set up a custom LLM WebSocket server](https://docs.retellai.com/integrate-llm/setup-websocket-server)
- [Retell: LLM WebSocket protocol](https://docs.retellai.com/api-references/llm-websocket)
- [Retell: secure webhooks](https://docs.retellai.com/features/secure-webhook)
- [Retell: custom LLM troubleshooting](https://docs.retellai.com/integrate-llm/troubleshooting)
