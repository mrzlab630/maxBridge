"""MAX transport, server pushes, and configuration overrides."""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from maxbridge.protocol.errors import MaxConnectionError
from maxbridge.protocol.framing import decode_frame, encode_frame
from maxbridge.protocol.max_client import MaxClient


class _DummyConnection:
    async def send(self, data):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        raise StopAsyncIteration

    async def close(self):
        return None


class _SlowSendConnection(_DummyConnection):
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def send(self, data):
        self.started.set()
        await self.release.wait()


class _QueueConnection(_DummyConnection):
    def __init__(self):
        self.sent = asyncio.Queue()
        self.incoming = asyncio.Queue()
        self.resume_send = asyncio.Event()
        self.resume_send.set()

    async def send(self, data):
        self.sent.put_nowait(data)
        await self.resume_send.wait()

    async def __anext__(self):
        return await self.incoming.get()


@pytest.fixture
async def connected(monkeypatch):
    ws = _QueueConnection()
    monkeypatch.setattr("maxbridge.protocol.max_client.websockets.connect", AsyncMock(
        return_value=ws,
    ))
    client = MaxClient(config={})
    await client.connect()
    try:
        yield client, ws
    finally:
        await client.disconnect()


async def test_binary_hello_uses_configured_protocol_in_both_directions(monkeypatch):
    ws = _QueueConnection()
    monkeypatch.setattr("maxbridge.protocol.max_client.websockets.connect", AsyncMock(
        return_value=ws,
    ))
    client = MaxClient(config={"max_client": {"rpc_version": 12}})
    await client.connect()
    try:
        hello = asyncio.create_task(client.send_hello("device-id"))
        raw = await asyncio.wait_for(ws.sent.get(), 1)
        request = decode_frame(raw, expected_proto=12)
        assert request["opcode"] == 6 and request["cmd"] == 0
        assert request["payload"]["deviceId"] == "device-id"
        assert request["payload"]["userAgent"]["headerUserAgent"] == client.http_headers[
            "User-Agent"
        ]
        assert request["payload"]["clientSessionId"] == client._client_session_id
        ws.incoming.put_nowait(encode_frame(1, request["seq"], 6, {"location": "wrong"}))
        ws.incoming.put_nowait(encode_frame(1, request["seq"], 6, {"location": "ok"}, proto=12))
        assert (await asyncio.wait_for(hello, 1))["payload"] == {"location": "ok"}
    finally:
        await client.disconnect()


@pytest.mark.parametrize("cmd, payload", [(1, {"ok": True}), (3, {"error": "bad.request"})])
async def test_binary_rpc_matches_success_and_error_after_malformed_packets(
    connected, cmd, payload, caplog,
):
    client, ws = connected
    rpc = asyncio.create_task(client.invoke_method(64, {"chatId": -123}, timeout=1))
    data = await asyncio.wait_for(ws.sent.get(), 1)
    assert isinstance(data, bytes)
    request = decode_frame(data)
    assert request == {
        "cmd": 0, "ver": 10, "seq": 1, "opcode": 64, "payload": {"chatId": -123},
    }

    ws.incoming.put_nowait(b"truncated")
    ws.incoming.put_nowait(encode_frame(1, 1, 64, {})[:-1] + b"\xc1")
    ws.incoming.put_nowait(b"\x0a\x01\x00\x01\x00\x40\x02\x00\x00\x01\xff")
    ws.incoming.put_nowait("invalid JSON")
    ws.incoming.put_nowait(encode_frame(cmd, 1, 64, payload))
    response = await rpc
    assert response == {**request, "cmd": cmd, "payload": payload}
    assert caplog.text.count("Skipping malformed MAX frame") == 4
    assert client._pending == {}


async def test_server_heartbeat_ack_does_not_consume_or_block_pending_rpc(connected):
    client, ws = connected
    rpc = asyncio.create_task(client.invoke_method(6, {}, timeout=1))
    seq = decode_frame(await asyncio.wait_for(ws.sent.get(), 1))["seq"]
    ws.resume_send.clear()
    ws.incoming.put_nowait(encode_frame(0, seq, 1, {}))
    ack = decode_frame(await asyncio.wait_for(ws.sent.get(), 1))
    assert ack == {
        "cmd": 1, "ver": 10, "seq": seq, "opcode": 1, "payload": {"interactive": True},
    }
    assert not rpc.done()
    ws.incoming.put_nowait(encode_frame(1, seq, 6, {"location": "test"}))
    assert (await rpc)["payload"] == {"location": "test"}
    assert client._pending == {}
    ws.resume_send.set()


async def test_upload_complete_resolves_waiter_and_still_dispatches(connected):
    client, ws = connected
    received = asyncio.Queue()

    async def callback(sender, packet):
        assert sender is client
        received.put_nowait(packet)

    client.set_packet_callback(callback)
    waiter = client.register_attachment_waiter("42")
    other = client.register_attachment_waiter(43)
    ws.incoming.put_nowait(encode_frame(0, 0, 136, {"fileId": 42}))
    assert await asyncio.wait_for(waiter, 1) is True
    assert not other.done()
    assert (await asyncio.wait_for(received.get(), 1))["payload"] == {"fileId": 42}
    ws.incoming.put_nowait('{"cmd":0,"opcode":136,"payload":{"fileId":"43"}}')
    assert await asyncio.wait_for(other, 1) is True
    assert (await asyncio.wait_for(received.get(), 1))["payload"] == {"fileId": "43"}
    assert not client._attachment_waiters


async def test_disconnect_cancels_running_packet_callback(connected):
    client, ws = connected
    started = asyncio.Event()
    cleaned_up = asyncio.Event()

    async def callback(_client, _packet):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cleaned_up.set()

    client.set_packet_callback(callback)
    ws.incoming.put_nowait(encode_frame(cmd=0, seq=1, opcode=42, payload={}))
    await asyncio.wait_for(started.wait(), timeout=1)

    assert len(client._callback_tasks) == 1
    await client.disconnect()
    assert cleaned_up.is_set()
    assert not client._callback_tasks


@pytest.mark.parametrize("failure_source", ["receive", "keepalive"])
async def test_transport_failure_schedules_tracked_reconnect(failure_source):
    class FailedConnection(_DummyConnection):
        async def __anext__(self):
            raise OSError("connection lost")

    client = MaxClient(config={})
    client._connection = FailedConnection()
    client._is_logged_in = True
    client.invoke_method = AsyncMock(side_effect=OSError("connection lost"))
    reconnect = AsyncMock()
    client.set_reconnect_callback(reconnect)

    if failure_source == "receive":
        await client._recv_loop()
    else:
        await client._keepalive_loop()

    assert len(client._reconnect_tasks) == 1
    await next(iter(client._reconnect_tasks))
    reconnect.assert_awaited_once_with()
    assert not client._reconnect_tasks
    await client.disconnect()


async def test_qr_password_challenge_keeps_client_unauthenticated():
    client = MaxClient(config={})
    response = {"payload": {"passwordChallenge": {"trackId": "challenge"}}}
    client.invoke_method = AsyncMock(side_effect=[response, {"payload": {}}])

    assert await client.login_by_qr("qr") == response
    assert not client._is_logged_in
    assert client._keepalive_task is None

    await client.check_password("challenge", "password")
    assert client._is_logged_in
    assert client._keepalive_task is not None
    await client.disconnect()


async def test_attachment_waiter_cancellation_and_disconnect(connected):
    client, _ = connected
    task = asyncio.create_task(client.wait_for_attachment(7))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not client._attachment_waiters
    waiter = client.register_attachment_waiter(42)
    await client.disconnect()
    assert waiter.cancelled()
    assert not client._attachment_waiters


async def test_sequence_wraps_and_skips_still_pending_requests(connected):
    client, _ = connected
    client._seq = 32766
    assert client._next_seq() == 32767
    assert client._next_seq() == -32768
    client._pending[-32767] = asyncio.get_running_loop().create_future()
    assert client._next_seq() == -32766


class TestMaxClientConfig:
    @pytest.mark.asyncio
    async def test_connect_uses_configured_transport(self, monkeypatch):
        captured = {}

        async def fake_connect(url, additional_headers):
            captured["url"] = url
            captured["headers"] = dict(additional_headers)
            return _DummyConnection()

        monkeypatch.setattr("maxbridge.protocol.max_client.websockets.connect", fake_connect)

        client = MaxClient(config={
            "max_client": {
                "ws_host": "wss://example.test/socket",
                "ws_origin": "https://origin.example.test",
                "user_agent": "TestAgent/1.0",
            },
        })

        await client.connect()
        await client.disconnect()

        assert captured["url"] == "wss://example.test/socket"
        headers = captured["headers"]
        assert headers == client.http_headers
        assert headers["Origin"] == "https://origin.example.test"
        assert headers["User-Agent"] == "TestAgent/1.0"
        assert headers["Accept-Language"].startswith("ru")
        assert "152" in headers["sec-ch-ua"]
        assert headers["sec-ch-ua-mobile"] == "?0"
        assert headers["sec-ch-ua-platform"] == '"Linux"'
        assert headers["Cache-Control"] == headers["Pragma"] == "no-cache"

    @pytest.mark.asyncio
    async def test_send_hello_uses_configured_client_fingerprint(self):
        start = int(time.time() * 1000)
        client = MaxClient(config={
            "max_client": {
                "app_version": "99.1.2",
                "user_agent": "BridgeTest/9.9",
                "hello": {
                    "device_type": "DESKTOP",
                    "push_device_type": "TEST",
                    "is_pwa": True,
                    "locale": "ru",
                    "device_locale": "ru",
                    "os_version": "Ubuntu 24.04",
                    "device_name": "Bridge QA",
                    "screen": "2560x1440 1.0x",
                    "timezone": "UTC",
                },
            },
        })
        client.invoke_method = AsyncMock(return_value={"payload": {}})

        await client.send_hello("device-123")

        assert start <= client._client_session_id <= int(time.time() * 1000)
        client.invoke_method.assert_awaited_once_with(
            opcode=6,
            payload={
                "userAgent": {
                    "deviceType": "DESKTOP",
                    "pushDeviceType": "TEST",
                    "isPwa": True,
                    "locale": "ru",
                    "osVersion": "Ubuntu 24.04",
                    "deviceName": "Bridge QA",
                    "headerUserAgent": "BridgeTest/9.9",
                    "deviceLocale": "ru",
                    "appVersion": "99.1.2",
                    "screen": "2560x1440 1.0x",
                    "timezone": "UTC",
                },
                "deviceId": "device-123",
                "clientSessionId": client._client_session_id,
            },
        )
        assert client.device_id == "device-123"

    @pytest.mark.asyncio
    async def test_invoke_method_disconnect_raises_max_connection_error(self):
        client = MaxClient(config={"max_client": {}})
        client._connection = _DummyConnection()

        task = asyncio.create_task(client.invoke_method(1, {}, timeout=30))
        await asyncio.sleep(0)
        await client.disconnect()

        with pytest.raises(MaxConnectionError, match="Disconnected"):
            await task
        assert client._pending == {}

    @pytest.mark.asyncio
    async def test_invoke_method_preserves_cancellation_during_disconnect(self):
        client = MaxClient(config={"max_client": {}})
        client._connection = _DummyConnection()

        task = asyncio.create_task(client.invoke_method(1, {}, timeout=30))
        await asyncio.sleep(0)
        task.cancel()
        await client.disconnect()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._pending == {}

    @pytest.mark.asyncio
    async def test_invoke_method_cleans_pending_when_cancelled_during_send(self):
        client = MaxClient(config={"max_client": {}})
        client._connection = _SlowSendConnection()

        task = asyncio.create_task(client.invoke_method(1, {}, timeout=30))
        await client._connection.started.wait()
        assert client._pending

        task.cancel()
        client._connection.release.set()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._pending == {}

    @pytest.mark.asyncio
    async def test_disconnect_waits_for_background_tasks(self):
        client = MaxClient(config={"max_client": {}})
        client._connection = _DummyConnection()

        recv_cancelled = asyncio.Event()
        keepalive_cancelled = asyncio.Event()

        async def _background(cancelled: asyncio.Event) -> None:
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        client._recv_task = asyncio.create_task(_background(recv_cancelled))
        client._keepalive_task = asyncio.create_task(_background(keepalive_cancelled))
        await asyncio.sleep(0)

        await client.disconnect()

        assert recv_cancelled.is_set()
        assert keepalive_cancelled.is_set()
        assert client._recv_task is None
        assert client._keepalive_task is None
