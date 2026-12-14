# Architectural Decisions (ADR Log)

## ADR 001 — Isolate the unofficial MAX user-account adapter

- The official MAX Bot API is not the user-account login or messaging API.
- Keep unofficial transport and auth in the MAX protocol/client/auth layers.
- Normalize incoming events before publishing them so IPC and Telegram consumers do not depend on MAX wire details.

## ADR 002 — Use QR-first login and handle the password challenge

- Use QR as the normal interactive login flow and reuse saved tokens on later starts.
- If QR completion returns `passwordChallenge`, submit the password with its `trackId` using opcode `115`.
- Persist the session only after a login token is returned. Mask or otherwise protect password input; Telegram accepts it only in a private chat.

## ADR 003 — Lease Telegram polling and latch HTTP 409

- `TelegramPollingLease` uses a Linux abstract `AF_UNIX` socket keyed by bot identity; lack of a lease prevents polling.
- A `getUpdates` HTTP 409 latches `external_conflict`, stops polling, and releases the lease without breaking MAX or Telegram forwarding.
- Remove the competing poller and restart the daemon to clear the latch; do not retry ownership automatically.

## ADR 004 — Reject duplicate MAX producers by canonical identity

- Configured aliases and session files are not proof of distinct MAX accounts.
- `AccountManager` selects one producer per verified, normalized contact ID and does not activate duplicates or unknown identities.
- Duplicate auth must not overwrite or clear the existing canonical session.

## ADR 005 — Reconcile delayed attachments separately

- After opcode `128` delivers a message, attachments may become available only with opcode `136`.
- Publish a complete attachment-bearing message directly; otherwise refetch recent history by chat and message ID and publish the recovered message.
- Count unresolved attempts and log sanitized diagnostics instead of silently dropping media.

## ADR 006 — December 2026 MAX binary wire migration (`proto=10`)

- Target `wss://api.oneme.ru/websocket`; the legacy `ws-api.oneme.ru` endpoint is dead (`NXDOMAIN`).
- Replaced legacy JSON text `ver=11` with binary `proto=10` framing in `protocol/framing.py` (10-byte big-endian header, MsgPack with `ExtType(1)` bigint fallback, optional LZ4 block compression, signed `int16` sequence wrapping, empty-body `{}`).
- Updated `HELLO` / browser headers (`appVersion: 26.11.9`, Chrome 152, `clientSessionId`, `pushDeviceType: WEBPUSH`), photo/file uploads (`opcode 80` / `opcode 87` + `opcode 136` `NOTIF_ATTACH` waiter), and explicit config propagation into `MaxClient`.

## ADR 007 — Canonical Telegram `/auth` recovery and transport hardening

- Telegram `/auth` must re-activate accounts via `AccountManager.activate_reauthenticated_account()` so duplicate checks, canonical producer state, and packet callbacks are restored without restarting the daemon.
- `TelegramControlBot` shares `config.telegram_config_path`, live-reloads alongside `TelegramForwarder` without clearing a latched `external_conflict`, discovers bot username via `getMe`, and uses `link_preview_options`.
- `TelegramForwarder` uses HTML-safe truncation, streaming `_download` size enforcement with SSRF host/IP filtering, OK video CDN header handling, and `HTTP 429` retry; `token_auth` preserves sessions on transport/TLS/WebSocket errors.
