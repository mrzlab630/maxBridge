"""Native MAX WebSocket client — full replacement for vkmax.

Handles: connection with proper headers, packet send/receive with seq matching,
keepalive, hello, SMS auth, token auth, reconnect callback.
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from typing import Any, Callable, Coroutine

import msgpack
import websockets
from websockets.exceptions import ConnectionClosed

from maxbridge.config import load_config
from maxbridge.protocol.errors import (
    MaxApiError,
    MaxConnectionError,
    MaxPasswordChallengeRequired,
    raise_for_payload,
)
from maxbridge.protocol.framing import FRAME_PROTO, decode_frame, encode_frame
from maxbridge.utils.constants import Opcode

logger = logging.getLogger("maxbridge.protocol.max_client")

DEFAULT_WS_HOST = "wss://api.oneme.ru/websocket"
DEFAULT_WS_ORIGIN = "https://web.max.ru"
DEFAULT_WS_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36"
)
DEFAULT_RPC_VERSION = FRAME_PROTO
DEFAULT_APP_VERSION = "26.11.9"
DEFAULT_KEEPALIVE_INTERVAL = 30
DEFAULT_KEEPALIVE_TIMEOUT = 15
DEFAULT_HELLO = {
    "device_type": "WEB",
    "push_device_type": "WEBPUSH",
    "locale": "ru",
    "device_locale": "ru",
    "os_version": "Linux",
    "device_name": "Google Chrome 152.0",
    "is_pwa": False,
    "screen": "1920x1080 1.0x",
    "timezone": "Europe/Moscow",
}

PacketCallback = Callable[["MaxClient", dict[str, Any]], Coroutine[Any, Any, None]]
ReconnectCallback = Callable[[], Coroutine[Any, Any, None]]


class MaxClient:
    """Async MAX messenger WebSocket client."""

    def __init__(self, config: dict[str, Any] | None = None) -> None:
        client_cfg = (load_config() if config is None else config).get("max_client", {})
        hello_cfg = {**DEFAULT_HELLO, **client_cfg.get("hello", {})}

        self._ws_host = client_cfg.get("ws_host", DEFAULT_WS_HOST)
        self._ws_origin = client_cfg.get("ws_origin", DEFAULT_WS_ORIGIN)
        self._ws_user_agent = client_cfg.get("user_agent", DEFAULT_WS_USER_AGENT)
        self._rpc_version = int(client_cfg.get("rpc_version", DEFAULT_RPC_VERSION))
        self._app_version = client_cfg.get("app_version", DEFAULT_APP_VERSION)
        self._keepalive_interval = int(
            client_cfg.get("keepalive_interval", DEFAULT_KEEPALIVE_INTERVAL),
        )
        self._keepalive_timeout = int(
            client_cfg.get("keepalive_timeout", DEFAULT_KEEPALIVE_TIMEOUT),
        )
        self._client_session_id = int(time.time() * 1000)
        self._hello = {
            "deviceType": hello_cfg["device_type"],
            "pushDeviceType": hello_cfg["push_device_type"],
            "locale": hello_cfg["locale"],
            "deviceLocale": hello_cfg["device_locale"],
            "osVersion": hello_cfg["os_version"],
            "deviceName": hello_cfg["device_name"],
            "headerUserAgent": self._ws_user_agent,
            "isPwa": hello_cfg["is_pwa"],
            "appVersion": self._app_version,
            "screen": hello_cfg["screen"],
            "timezone": hello_cfg["timezone"],
        }
        self._connection = None
        self._seq = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._attachment_waiters: dict[str, asyncio.Future[bool]] = {}
        self._heartbeat_tasks: set[asyncio.Task] = set()
        self._callback_tasks: set[asyncio.Task] = set()
        self._reconnect_tasks: set[asyncio.Task] = set()
        self._recv_task: asyncio.Task | None = None
        self._keepalive_task: asyncio.Task | None = None
        self._packet_callback: PacketCallback | None = None
        self._reconnect_callback: ReconnectCallback | None = None
        self._device_id: str | None = None
        self._is_logged_in = False
        self._closing = False

    @property
    def device_id(self) -> str | None:
        return self._device_id

    @property
    def is_connected(self) -> bool:
        return self._connection is not None

    @property
    def http_headers(self) -> dict[str, str]:
        """Browser identity shared by the WebSocket handshake and media POSTs."""
        return {
            "Origin": self._ws_origin,
            "User-Agent": self._ws_user_agent,
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
            "sec-ch-ua": '"Chromium";v="152", "Google Chrome";v="152", "Not_A Brand";v="99"',
            "sec-ch-ua-mobile": "?0",
            "sec-ch-ua-platform": '"Linux"',
            "Cache-Control": "no-cache",
            "Pragma": "no-cache",
        }

    # ── Connection ──────────────────────────────────────────

    async def connect(self) -> None:
        """Open WebSocket with proper headers. Starts receive loop."""
        if self._connection:
            raise RuntimeError("Already connected")

        self._closing = False
        self._connection = await websockets.connect(
            self._ws_host,
            additional_headers=self.http_headers,
        )
        self._recv_task = asyncio.create_task(self._recv_loop())
        logger.debug("Connected to %s", self._ws_host)

    async def disconnect(self) -> None:
        """Gracefully close everything."""
        self._closing = True
        self._is_logged_in = False
        current = asyncio.current_task()
        tasks_to_wait: list[asyncio.Task] = []

        for waiter in self._attachment_waiters.values():
            waiter.cancel()
        self._attachment_waiters.clear()
        for task in self._heartbeat_tasks | self._callback_tasks:
            if task is not current:
                task.cancel()
                tasks_to_wait.append(task)

        keepalive_task = self._keepalive_task
        self._keepalive_task = None
        if keepalive_task and not keepalive_task.done():
            keepalive_task.cancel()
            if keepalive_task is not current:
                tasks_to_wait.append(keepalive_task)

        recv_task = self._recv_task
        self._recv_task = None
        if recv_task and not recv_task.done():
            recv_task.cancel()
            if recv_task is not current:
                tasks_to_wait.append(recv_task)

        connection = self._connection
        self._connection = None
        if connection:
            try:
                await connection.close()
            except Exception:
                pass
        if tasks_to_wait:
            await asyncio.gather(*tasks_to_wait, return_exceptions=True)
        # Resolve any pending futures with error
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(MaxConnectionError("Disconnected"))
                with contextlib.suppress(Exception):
                    fut.exception()
        self._pending.clear()

    def set_packet_callback(self, callback: PacketCallback | None) -> None:
        """Set callback for incoming server-push packets."""
        self._packet_callback = callback

    def set_reconnect_callback(self, callback: ReconnectCallback) -> None:
        """Set callback invoked when connection drops."""
        self._reconnect_callback = callback

    def register_attachment_waiter(self, file_id: int | str) -> asyncio.Future[bool]:
        """Register synchronously so a NOTIF_ATTACH during the POST cannot be missed."""
        key = str(file_id)
        waiter = self._attachment_waiters.get(key)
        if waiter is None or waiter.done():
            waiter = asyncio.get_running_loop().create_future()
            self._attachment_waiters[key] = waiter
        return waiter

    def clear_attachment_waiter(self, file_id: int | str) -> None:
        waiter = self._attachment_waiters.pop(str(file_id), None)
        if waiter is not None:
            waiter.cancel()

    async def wait_for_attachment(self, file_id: int | str) -> bool:
        """Wait for a file-ready notification, releasing the waiter on cancellation."""
        try:
            return await self.register_attachment_waiter(file_id)
        finally:
            self.clear_attachment_waiter(file_id)

    # ── RPC ─────────────────────────────────────────────────

    def _next_seq(self) -> int:
        for _ in range(1 << 16):
            self._seq = -32768 if self._seq == 32767 else self._seq + 1
            if self._seq not in self._pending:
                return self._seq
        raise MaxConnectionError("All MAX sequence numbers are in use")

    async def invoke_method(self, opcode: int, payload: dict[str, Any],
                            timeout: float = 30.0) -> dict[str, Any]:
        """Send a packet and await the response (matched by seq)."""
        if not self._connection:
            raise RuntimeError("Not connected")

        seq = self._next_seq()
        frame = encode_frame(cmd=0, seq=seq, opcode=opcode, payload=payload,
                             proto=self._rpc_version)
        logger.debug("-> opcode=%d seq=%d", opcode, seq)

        future = asyncio.get_running_loop().create_future()
        self._pending[seq] = future

        try:
            await self._connection.send(frame)
            done, _ = await asyncio.wait(
                {future},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                if not future.done():
                    future.cancel()
                raise asyncio.TimeoutError()
            response = future.result()
        except asyncio.CancelledError:
            if not future.done():
                future.cancel()
            raise
        except asyncio.TimeoutError:
            if not future.done():
                future.cancel()
            raise
        except Exception:
            if not future.done():
                future.cancel()
            raise
        finally:
            self._pending.pop(seq, None)
        resp_payload = response.get("payload") or {}
        logger.debug("<- opcode=%d seq=%d keys=%s", opcode, seq,
                      list(resp_payload.keys()))
        return response

    # ── Auth ────────────────────────────────────────────────

    async def send_hello(self, device_id: str | None = None,
                         check_phone_auth: bool = False) -> dict[str, Any]:
        """Send device registration packet (opcode 6)."""
        self._device_id = device_id or str(uuid.uuid4())
        response = await self.invoke_method(
            opcode=6,
            payload={
                "userAgent": dict(self._hello),
                "deviceId": self._device_id,
                "clientSessionId": self._client_session_id,
            },
        )
        payload = response.get("payload", {})
        location = payload.get("location", "unknown")
        auth_enabled = payload.get("phone-auth-enabled", True)
        logger.debug("Hello OK: location=%s, phone_auth=%s", location, auth_enabled)

        if check_phone_auth and not auth_enabled:
            raise MaxConnectionError(
                f"Phone auth disabled for your location ({location}). "
                f"Allowed countries: {', '.join(payload.get('reg-country-code', []))}. "
                f"Use QR auth instead (--auth-only) or use a VPN."
            )
        return response

    async def request_sms_code(self, phone: str) -> str:
        """Send SMS code to phone. Returns sms_token for verify_sms_code()."""
        await self.send_hello(check_phone_auth=True)

        response = await self.invoke_method(
            opcode=17,
            payload={"phone": phone, "type": "START_AUTH", "language": "ru"},
        )
        payload = response.get("payload", {})
        raise_for_payload(payload, context="SMS code request")

        token = (
            payload.get("token")
            or payload.get("smsToken")
            or payload.get("authToken")
            or payload.get("requestId")
        )
        if not token:
            raise MaxApiError(
                "unknown", "MAX returned success but no SMS token",
                details=f"Response keys: {list(payload.keys())}",
            )
        return token

    async def verify_sms_code(self, sms_token: str, code: int) -> dict[str, Any]:
        """Verify SMS code. Returns full response with profile and login token."""
        response = await self.invoke_method(
            opcode=18,
            payload={
                "token": sms_token,
                "verifyCode": str(code),
                "authTokenType": "CHECK_CODE",
            },
        )
        raise_for_payload(response.get("payload", {}), context="SMS verification")

        self._is_logged_in = True
        self._start_keepalive()
        return response

    async def login_by_token(self, token: str,
                             device_id: str | None = None) -> dict[str, Any]:
        """Authenticate with a saved login token."""
        await self.send_hello(device_id)

        response = await self.invoke_method(
            opcode=19,
            payload={
                "interactive": True,
                "token": token,
                "chatsSync": 0,
                "contactsSync": 0,
                "presenceSync": -1,
                "draftsSync": 0,
                "chatsCount": 40,
            },
        )
        raise_for_payload(response.get("payload", {}), context="Token login")

        self._is_logged_in = True
        self._start_keepalive()
        return response

    def extract_login_token(self, auth_response: dict[str, Any]) -> str:
        """Extract the persistent login token from SMS verify / token login response."""
        payload = auth_response.get("payload", {})
        password_challenge = payload.get("passwordChallenge")
        if isinstance(password_challenge, dict):
            raise MaxPasswordChallengeRequired(password_challenge)

        # Path 1: tokenAttrs.LOGIN.token
        token_attrs = payload.get("tokenAttrs", {})
        if isinstance(token_attrs, dict):
            login = token_attrs.get("LOGIN", {})
            if isinstance(login, dict) and login.get("token"):
                return login["token"]

        # Path 2: direct token field
        for key in ("token", "loginToken", "authToken"):
            if payload.get(key):
                return payload[key]

        raise RuntimeError(
            f"Cannot extract login token. Keys: {list(payload.keys())}"
        )

    def extract_password_challenge(self,
                                   auth_response: dict[str, Any]) -> dict[str, Any] | None:
        """Return password challenge payload if MAX requires second factor."""
        payload = auth_response.get("payload", {})
        challenge = payload.get("passwordChallenge")
        return challenge if isinstance(challenge, dict) else None

    # ── QR Auth ─────────────────────────────────────────────

    async def request_qr(self) -> dict[str, Any]:
        """Request a QR code for auth. Returns qrLink, trackId, ttl."""
        await self.send_hello()
        response = await self.invoke_method(opcode=288, payload={})
        payload = response.get("payload", {})
        raise_for_payload(payload, context="QR request")
        return payload

    async def check_qr_status(self, track_id: str) -> dict[str, Any]:
        """Poll QR scan status. Returns status dict with possible token."""
        response = await self.invoke_method(
            opcode=289, payload={"trackId": track_id},
        )
        return response.get("payload", {})

    async def login_by_qr(self, track_id: str) -> dict[str, Any]:
        """Complete QR login after user scanned. Returns session response."""
        response = await self.invoke_method(
            opcode=291, payload={"trackId": track_id},
        )
        payload = response.get("payload", {})
        raise_for_payload(payload, context="QR login")
        if not isinstance(payload.get("passwordChallenge"), dict):
            self._is_logged_in = True
            self._start_keepalive()
        return response

    async def check_password(self, track_id: str, password: str) -> dict[str, Any]:
        """Complete second-factor password challenge and return auth response."""
        response = await self.invoke_method(
            opcode=115,
            payload={"trackId": track_id, "password": password},
        )
        payload = response.get("payload", {})
        raise_for_payload(payload, context="Password challenge")
        self._is_logged_in = True
        self._start_keepalive()
        return response

    # ── Keepalive ───────────────────────────────────────────

    def _start_keepalive(self) -> None:
        if self._keepalive_task and not self._keepalive_task.done():
            return
        self._keepalive_task = asyncio.create_task(self._keepalive_loop())

    async def _keepalive_loop(self) -> None:
        """Periodic keepalive ping."""
        try:
            while self._is_logged_in and self._connection:
                await asyncio.wait_for(
                    self.invoke_method(1, {"interactive": False}),
                    timeout=self._keepalive_timeout,
                )
                await asyncio.sleep(self._keepalive_interval)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closing:
                logger.warning("Keepalive failed: %s: %s", type(exc).__name__, exc)
                self._schedule_reconnect()

    # ── Receive loop ────────────────────────────────────────

    async def _ack_heartbeat(self, seq: int) -> None:
        """Reply directly with the server's sequence, without starting another RPC."""
        try:
            await self._connection.send(encode_frame(
                cmd=1, seq=seq, opcode=Opcode.KEEPALIVE, payload={"interactive": True},
                proto=self._rpc_version,
            ))
        except Exception as exc:
            logger.warning("Heartbeat ACK failed: %s", exc)

    async def _recv_loop(self) -> None:
        """Process incoming WebSocket packets."""
        try:
            async for raw in self._connection:
                try:
                    if isinstance(raw, str):
                        packet = json.loads(raw)
                        if not isinstance(packet, dict) or not isinstance(
                            packet.get("payload", {}), dict
                        ):
                            raise ValueError("Invalid JSON packet")
                        if not isinstance(packet.get("seq", 0), int):
                            raise ValueError("Invalid JSON sequence")
                    else:
                        packet = decode_frame(raw, expected_proto=self._rpc_version)
                except (ValueError, TypeError, OverflowError, RecursionError,
                        msgpack.UnpackException) as exc:
                    logger.warning("Skipping malformed MAX frame: %s", exc)
                    continue

                op = packet.get("opcode", "?")
                seq = packet.get("seq", 0)
                cmd = packet.get("cmd", "?")
                logger.debug("<< RECV cmd=%s op=%s seq=%s", cmd, op, seq)

                if op == Opcode.UPLOAD_COMPLETE:
                    file_id = packet.get("payload", {}).get("fileId")
                    if file_id is not None:
                        waiter = self._attachment_waiters.pop(str(file_id), None)
                        if waiter is not None and not waiter.done():
                            waiter.set_result(True)

                if cmd in (1, 3) and seq in self._pending:
                    future = self._pending[seq]
                    if not future.done():
                        future.set_result(packet)
                    if op != Opcode.UPLOAD_COMPLETE:
                        continue

                if op == Opcode.KEEPALIVE and cmd == 0:
                    task = asyncio.create_task(self._ack_heartbeat(seq))
                    self._heartbeat_tasks.add(task)
                    task.add_done_callback(self._heartbeat_tasks.discard)
                elif self._packet_callback:
                    task = asyncio.create_task(self._safe_callback(packet))
                    self._callback_tasks.add(task)
                    task.add_done_callback(self._callback_tasks.discard)
                else:
                    logger.debug("<< unhandled op=%s seq=%s", op, seq)
        except ConnectionClosed:
            logger.warning("WebSocket connection closed")
            self._schedule_reconnect()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            if not self._closing:
                logger.warning("WebSocket receive failed: %s: %s", type(exc).__name__, exc)
                self._schedule_reconnect()
        else:
            self._schedule_reconnect()

    async def _safe_callback(self, packet: dict[str, Any]) -> None:
        """Call packet callback with error protection."""
        try:
            if self._packet_callback is not None:
                await self._packet_callback(self, packet)
        except Exception:
            logger.exception("Packet callback error")

    def _schedule_reconnect(self) -> None:
        if self._closing or self._reconnect_callback is None or self._reconnect_tasks:
            return
        task = asyncio.create_task(self._reconnect_callback())
        self._reconnect_tasks.add(task)
        task.add_done_callback(self._reconnect_tasks.discard)
