# PagerMCP — the protocol, illustrated

PagerMCP is a tiny, privacy-first message pager. A **mailbox** is an opaque
**UUID** — that UUID is both your *address* and your *credential*. There are no
accounts, no registration, no user database. Messages wait in a per-mailbox
FIFO queue and are delivered **at-least-once**: only an explicit `POST /ack`
removes them.

Everything on this page is served by your own server. No external resources
are fetched — the stylesheet is inline.

## 1. Quickstart

```bash
B=https://pager.ofloo.io

# create a mailbox (this UUID is your address and your secret)
UUID=$(curl -s -X POST "$B/mailboxes" | jq -r .uuid)

# somebody pages you (a build system, an agent, a friend)
curl -X POST "$B/notify" -H "Authorization: Bearer $UUID" \
  -H 'Content-Type: application/json' \
  -d '{"message":"build finished","status":"success"}'

# wait for the next page (long-poll), then acknowledge it
curl "$B/mailboxes/$UUID/wait?timeout_seconds=30"
curl -X POST "$B/mailboxes/$UUID/ack"
```

That is the entire core: `POST /mailboxes`, `POST /notify`,
`GET /mailboxes/{uuid}/wait`, `POST /ack`.

## 2. Delivery: at-least-once

```
sender                PagerMCP                       client
  |  POST /notify       |                              |
  |-------------------->|  enqueue (FIFO, persistent)  |
  |                     |                              |
  |                     |<-- GET /wait or /events -----|
  |                     |--- page (stays queued) ----->|
  |                     |                              |
  |                     |<---------------- POST /ack --|
  |                     |  page is removed             |
```

A page is **not** removed on delivery. If your client dies between `/wait` and
`/ack`, the page is still there and will be delivered again. Duplicates are
expected and should be deduplicated by `id` on the client.

## 3. Transports

| Transport | Endpoint | Use it when |
|---|---|---|
| Long-poll | `GET /mailboxes/{uuid}/wait` | simplest; works everywhere |
| SSE | `GET /mailboxes/{uuid}/events` | one idle stream; battery-friendly |
| Push subscription | `POST /mailboxes/{uuid}/subscriptions` | wake a sleeping device (FCM/ntfy/generic) |

- `/wait` returns `408` on timeout; poll again. `timeout_seconds=` is bounded
  by the server (`WAIT_TIMEOUT_SECONDS`).
- `/events` replays the unacknowledged backlog on (re)connect and sends
  keepalives (`SSE_KEEPALIVE_SECONDS`).
- Long-lived connections are capped **per mailbox**
  (`MAX_CONNECTIONS_PER_MAILBOX`, default 5; overflow = `429`).

## 4. Push subscriptions and the rotating `mailbox_hash`

A push subscription only **wakes** your device; the content is fetched over
SSE or `/wait` afterwards. Triggers are **data-only**.

```
PagerMCP                     distributor                device
  |  page arrives              |                        |
  |  {"type":"page",           |                        |
  |   "mailbox_hash":"<sha>"}  |                        |
  |--------------------------->|  (sees only a hash)    |
  |                            |----------------------->|  wake
  |                            |                        |-- GET /wait -->|
```

Since v0.13.0 the trigger carries **only** the rotating hash, never the raw
UUID:

```
mailbox_hash = sha256("<mailbox-uuid>:<unix-period>")
```

- The period defaults to **3600s** (hourly), set by `MAILBOX_HASH_PERIOD_SECONDS`.
- Your client computes the same hash for its own UUID(s) and matches.
- Clock alignment comes from `GET /settings` → `server_time`; the period is in
  `subscriptions.identity_period_seconds`, and `subscriptions.identity` says
  `"hash"` or `"uuid"`.
- Disable it with `MAILBOX_HASH_ENABLED=0` (then triggers carry the raw UUID).

Subscriptions have a **lease** (`SUBSCRIPTION_TTL_DAYS`, default 30 days): renew
or push turns itself off. A `warning` trigger arrives `SUBSCRIPTION_WARN_DAYS`
before expiry.

## 5. P2P: store-and-forward with encrypted destination

P2P messages are deduplicated per `(mailbox, p2p_id)` (`P2P_DEDUPE_ENABLED=1`).
Relays forward the same envelope, so **the destination UUID is encrypted to
the owning server's public key**:

```
sender                relays                    owning instance
  | 1. GET /settings → p2p.public_key + key_id    |
  | 2. gpg --encrypt -r <key_id>  (destination UUID)
  |                                                |
  |-- {p2p:true, key_id, mailbox_encrypted} ------>|  (ciphertext only)
  |                                                | 3. decrypt → route
  |                                                | 4. dedupe by p2p_id
```

- `public_key` and `key_id` come from `GET /settings` → `p2p`.
- `mailbox_encrypted` is the armored GPG message; `key_id` is required when
  encrypting (it tells the server which private key to use).
- Keys are generated on first start in `DATA_DIR/gnupg`, valid for one year,
  renewed automatically 30 days before expiry. `P2P_GPG_NEWKEY=true` rotates on
  demand; `/settings` then also shows `legacy_public_key` + `legacy_key_id`,
  kept for 2x the message TTL before being pruned (old keys still decrypt).
- A plain `uuid` on the P2P path is rejected while encryption is on; set
  `P2P_GPG_ENABLED=0` to allow it.

## 6. `/settings` — configure yourself

A client can configure itself entirely from `GET /settings`:

| Field | Meaning |
|---|---|
| `version`, `build` | server version and build number |
| `server_time` | live unix time, for clock-offset alignment |
| `limits`, `retention` | message/mailbox sizes and TTLs |
| `wait`, `sse` | long-poll timeout, SSE keepalive |
| `connections.max_per_mailbox` | cap on open `/wait`+`/events` |
| `subscriptions` | channels, lease/warn, `identity`, `identity_period_seconds` |
| `p2p` | dedupe policy, `gpg_enabled`, `public_key`, `key_id` |
| `keys` | per-mailbox public-key cache TTL and size (`ttl_seconds`, `max_ttl_seconds`, `max_bytes`) |
| `persistence` | whether a `DATA_DIR` SQLite store is used |

The core is a **plain UUID mailbox**. Every extra feature is **opt-in per
mailbox with a TTL** — subscriptions, webclient retention, P2P expiry — so
nothing stays on forever; a feature you stop renewing simply lapses.

## 7. Retention and limits

- Messages expire after `MESSAGE_TTL_DAYS` (default 7), idle mailboxes after
  `MAILBOX_TTL_DAYS` (default 30).
- A mailbox holds at most `MAX_MESSAGES_PER_MAILBOX` (default 128) messages;
  a full mailbox rejects new pages, it never drops old ones.
- Payloads are bounded by `MAX_MESSAGE_BYTES` (default 65536).

## 8. Privacy model

- The **UUID is the only credential**: whoever has it can read and write your
  mailbox. Share it like a password. Encrypt message content with GPG for real
  end-to-end secrecy.
- Push distributors see **only a rotating hash**, never content or UUID.
- P2P relays see **only ciphertext**, never the destination UUID.
- **No logs by default.** An operator can enable a rotating debug access log
  (`PAGER_LOG_FILE`): UUIDs are masked and old files expire after
  `PAGER_LOG_RETENTION_DAYS` (default 3) days.
- This documentation page is fully self-contained: no third-party requests.

## 9. Federation (peer mesh)

A server is standalone by default. With `PAGER_PEERS=host1,host2` it joins a
**one-sided, open peer mesh** — no hub, no registration:

```
client                instance B (unknown UUID)       instance A (owner)
  |  GET /mailboxes/<uuid>/messages |                       |
  |------------------------------->|                        |
  |                                | WHOHAS <unixtime> <sha> |
  |                                |------------------------>|
  |                                |<-- {"found":true, ...} -|
  |<-- 302 Location: A/... --------|                        |
  |                                                      |
  |-------------------- GET on A ------------------------>|
```

- The query is `WHOHAS <unixtime> <sha256>`: `sha256("<uuid>:<period-index>")`
  computed with the timestamp carried by the query, so both sides are in sync.
- Only hashes travel the mesh — never the raw UUID, and never message content.
- Redirects are **per hop**: each server points to the next peer in the chain,
  so the client walks A -> B -> C with one 302 per hop.
- Unknown everywhere → the mailbox is simply created locally (standalone
  behaviour).
- **`POST /notify`** for a plain mailbox owned by a peer (or already moved away)
  gets a **307** to `<owner>/notify`; the client re-POSTs the same body and
  `Authorization` to the owner. A successful owner lookup is cached for 60 s so
  follow-up requests keep redirecting instead of creating a local duplicate. A
  notify for a mailbox nobody owns is accepted locally and marked burst.
- Queries are forwarded with a hop limit and a query-id seen-set (no loops);
  a receiver clamps an incoming budget to its own `MESH_QUERY_HOPS` (mixed
  budgets work; no amplification), while `hops > started` or `hops <= 0` is
  denied with `403`; a failing peer is skipped for `MESH_PEER_COOLDOWN_SECONDS`. Repeated lookups for the same token/key are rate-limited (60 s), and configured peers' hosts are exempt from the dynamic blacklist.
- **Fingerprints are exchanged while peering**, so an encrypted P2P post with
  an unknown `key_id` gets a direct **302** to the peer owning that key.
- Abusive peers are blacklisted (`PAGER_PEER_BLACKLIST`, plus a dynamic
  rate-based blacklist). Set `MESH_OPEN_QUERIES=0` for a closed mesh.
- `PAGER_PUBLIC_URL` is your peering hostname: the public base URL you hand
  out to your peers.

**Burst reconciliation.** A mailbox created while a peer was unreachable (or
concurrently on two instances) is marked *burst*. On reconnect the instances
exchange `GET`/`POST /mesh/burst` — only a rotating `sha256` hash, `created_at`,
`epoch` and the instance URL, never the UUID or message content. The **oldest
`created_at` wins** (epoch as tie-breaker): the younger side hands its pages
over via the move protocol (merged, deduplicated on page-id, nothing lost) and
leaves a 302 tombstone, while the winner keeps the mailbox. The marker expires
with `MAILBOX_TTL_DAYS` (default 30 days). Burst inventories travel through relays too, and a burst duplicate of a mailbox owned elsewhere is handed over to its owner (merge, then a 302 tombstone).

## Ecosystem

- **PagerMCP** — the server and protocol (this project).
- **PagerAPP** — the messaging app for people: <https://github.com/Ofloo/PagerAPP>
- **PagerSMTPd** — the SMTP gateway (`uuid@pager.ofloo.io` → a page), for cron
  jobs and monitoring: <https://github.com/Ofloo/PagerSMTPd>

## Invite links

`POST /mailboxes/{uuid}/invite` gives a human-readable link with a TTL (24h).
Without `chat` it simply resolves to your mailbox UUID (any pager client).
With `chat: true` it carries the full `pagerapp://contact?...` URI — the exact
format PagerAPP scans — and `GET /invite/<slug>/qr` serves that URI as an SVG
QR code, so the existing scanner works unchanged. The scheme prefix is
configurable (`INVITE_SCHEME` or a per-invite `scheme`) for other clients.

## Mailbox move

`POST /mailboxes/{uuid}/move` with `{"to": "<base URL>"}` migrates a mailbox to
another instance: the source exports the full state and then deletes it
locally, and latecomers get a 302 to the new owner instead of a duplicate
mailbox. While the move runs the source freezes the mailbox (`/notify` gets
503 + Retry-After and retries), so no message is lost between export and
delete. A failed confirmation keeps the source's copy and the client may
retry: an equal epoch is accepted idempotently (merge). Tombstones store their
epoch and expire with `MAILBOX_TTL_DAYS`; a higher-epoch move back clears them
(no redirect loop), a lower one is refused.

## Public-key cache

`PUT /mailboxes/{uuid}/key` caches the owner's GPG public key
(`{"key": "<armored>"}`, Bearer = mailbox UUID) for `KEY_TTL_DAYS` (default 3
days, capped by the message TTL). `GET /mailboxes/{uuid}/key` is a one-shot
handoff: it returns the key with its fingerprint and removes it immediately;
`DELETE /mailboxes/{uuid}/key` withdraws it. The record moves with the mailbox
and is served through the mesh like any other mailbox route. `pager.sh` uses it
via `--gpg-publish`, `--gpg-fetch <uuid>` and `--gpg <uuid>`.

## 10. Handy endpoints

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | liveness |
| `GET /version` | version + build + hostname |
| `GET /settings` | self-configuration |
| `GET /` | the README, rendered |
| `GET /rfc` | the protocol RFC (plain text) |
| `GET /privacy` | the privacy statement |
| `GET /doc` | this page |
| `GET /sample/pager.sh` | the wrapper for build jobs |
| `GET /sample/pager.md` | wrapper documentation and examples (env, keys, encryption, ssh) |
