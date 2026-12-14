# Architecture

## Overview

maxBridge is a Python 3.10+ daemon that bridges MAX Messenger user accounts to local
JSON-RPC clients and Telegram. The Python package lives under `cli/src/maxbridge/`;
its build metadata and console scripts are in `cli/pyproject.toml`.

| Entry point | Purpose |
| --- | --- |
| `maxbridge` (`main:cli_entry`) | Runs the multi-account daemon or authenticates accounts with `--auth-only`. |
| `maxbridge-cli` (`commander:commander_entry`) | Commander client for issuing daemon commands over IPC. |
| `maxbridge-tui` (`tui.app:tui_entry`) | Textual interface for sessions, chats, Telegram settings, and logs. |

In the daemon, authenticated MAX connections route packets through message and attachment
handlers. The handlers publish normalized messages to the event bus, which feeds IPC
subscribers and Telegram forwarding. The Telegram control bot is a separate consumer of
Telegram updates for operator commands and re-authentication.

## Directory Map

Directories under `cli/src/maxbridge/`:

| Directory | Responsibility |
| --- | --- |
| `auth/` | QR, token, and SMS auth; canonical identity extraction and encrypted sessions. |
| `bridge/` | Packet-to-message transformation and the internal event bus. |
| `cache/` | MAX chat and contact metadata used to enrich messages. |
| `client/` | Account lifecycle, connection recovery, identity arbitration, and packet routing. |
| `handlers/` | Incoming message processing and delayed attachment recovery. |
| `ipc/` | Local JSON-RPC server, methods, schemas, rate limiting, and runtime stats. |
| `media/` | MAX media uploads and attachment download URL resolution. |
| `protocol/` | Unofficial MAX WebSocket transport, RPC, and protocol errors. |
| `telegram/` | Outbound forwarding, control bot, polling lease, and Telegram configuration. |
| `tui/` | Textual app and screens, plus local account and active-session state. |
| `utils/` | Shared types, opcode constants, and logging/redaction. |

`cli/tests/` contains pytest coverage. `cli/deploy/` contains the local installers and
systemd units. `cli/config/` holds the local YAML override (`local.yaml`); packaged defaults
are in `cli/src/maxbridge/data/default.yaml`.

## Core Invariants

- **One MAX producer per identity.** `AccountManager` arbitrates using the verified,
  normalized MAX contact ID, not the configured account alias. Only the canonical account
  gets a packet callback; duplicate or unverified identities cannot publish events.
- **One Telegram poller per bot.** The daemon holds a `TelegramPollingLease` via a Linux
  abstract `AF_UNIX` socket scoped to the local network namespace. A `getUpdates` HTTP 409
  latches `external_conflict`; stop the competing poller and restart the daemon. MAX and
  outbound forwarding stay up. Commander and TUI do not own a poller.
- **One daemon supervisor.** Run the daemon under PM2 or the `maxbridge.service` systemd
  unit, never both. Run it manually only with both stopped. The PM2 user unit resurrects
  PM2's process list rather than starting a second daemon directly. The application PID
  lock is separate from supervisor state.
- **Private runtime state.** Session files, the encryption key, and `data/telegram.json`
  are written with mode `0o600`. The durable `logs/maxbridge-errors.log` under the runtime
  root is private and redacts credentials, including those in exception output. It is
  distinct from PM2's stdout and stderr logs.

## Commands

Create the venv and install the local checkout with dev dependencies (from the repo root):

```bash
python3 -m venv cli/.venv
cd cli
.venv/bin/python -m pip install -e '.[dev]'
.venv/bin/pytest -q -W default
.venv/bin/ruff check src tests
```

For a non-editable local install, run `./cli/deploy/install.sh` from the repo root. It
installs into `cli/.venv` and creates local runtime directories and config if missing.
Do not install `maxbridge` by name from PyPI; that is an unrelated package.

Run the PM2 scripts from `cli/`, with the direct systemd daemon stopped:

```bash
npm run pm2:prod
npm run pm2:status
npm run pm2:logs
npm run pm2:restart
npm run pm2:save
```

To remove the PM2-managed daemon before switching supervisors, run `npm run pm2:delete`
and then `npm run pm2:save` so PM2 does not resurrect it.
