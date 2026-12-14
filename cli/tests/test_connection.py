"""Tests for MAX connection auth-failure handling."""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from maxbridge.auth.session import Session
from maxbridge.client.connection import MaxConnection
from maxbridge.protocol.errors import MaxAuthRequiredError
from maxbridge.protocol.max_client import MaxClient
from maxbridge.utils.constants import Opcode


class TestMaxConnection:
    async def test_config_preserved_for_raw_login_and_reconnect(self, monkeypatch):
        config = {"max_client": {"ws_host": "wss://override.test/ws", "rpc_version": 12}}
        monkeypatch.setattr(MaxClient, "connect", AsyncMock())
        monkeypatch.setattr("maxbridge.client.connection.login_with_token", AsyncMock())
        conn = MaxConnection(MagicMock(), reconnect_delay=0, max_retries=1, config=config)
        raw = await conn.create_raw_client()
        await conn.release_raw_client()
        initial = await conn.connect()
        await conn._run_reconnect()
        reconnected = conn.client
        assert reconnected is not initial
        for client in (raw, initial, reconnected):
            assert client._ws_host == "wss://override.test/ws"
            assert client._rpc_version == 12
        await conn.disconnect()

    async def test_send_message_includes_client_id_elements_and_notify(self, monkeypatch):
        conn = MaxConnection(MagicMock())
        conn._client = MagicMock()
        conn.client.invoke_method = AsyncMock()
        monkeypatch.setattr("maxbridge.client.connection.time.time", lambda: 1700000000.5)
        attaches = [{"_type": "PHOTO", "photoToken": "token"}]

        await conn.send_message(123, "caption", attaches=attaches)

        args = conn.client.invoke_method.await_args.kwargs
        assert args["opcode"] == Opcode.SEND_MESSAGE
        message = args["payload"]["message"]
        assert 1700000000500000 <= message["cid"] <= 1700000000500999
        assert args["payload"] == {
            "chatId": 123,
            "notify": True,
            "message": {
                "text": "caption", "elements": [], "cid": message["cid"], "attaches": attaches,
            },
        }

    @pytest.mark.asyncio
    async def test_connect_notifies_auth_required(self, monkeypatch, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "auth.session"), encryptor)
        session.save("dev123", "tok123")

        fake_client = MagicMock()
        fake_client.connect = AsyncMock()
        fake_client.disconnect = AsyncMock()
        fake_client.set_reconnect_callback = MagicMock()
        fake_client.set_packet_callback = MagicMock()

        login = AsyncMock(side_effect=MaxAuthRequiredError("token expired"))
        monkeypatch.setattr("maxbridge.client.connection.MaxClient", lambda: fake_client)
        monkeypatch.setattr("maxbridge.client.connection.login_with_token", login)

        conn = MaxConnection(session)
        callback = MagicMock()
        conn.set_on_auth_required(callback)

        with pytest.raises(MaxAuthRequiredError):
            await conn.connect()

        fake_client.disconnect.assert_awaited_once()
        callback.assert_called_once()
        assert conn.is_connected is False

    @pytest.mark.asyncio
    async def test_connect_cleans_failed_client(self, monkeypatch, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "connect.session"), encryptor)
        session.save("dev123", "tok123")

        fake_client = MagicMock()
        fake_client.connect = AsyncMock(side_effect=TimeoutError("handshake timeout"))
        fake_client.disconnect = AsyncMock()

        monkeypatch.setattr("maxbridge.client.connection.MaxClient", lambda: fake_client)

        conn = MaxConnection(session)

        with pytest.raises(TimeoutError, match="handshake timeout"):
            await conn.connect()

        fake_client.disconnect.assert_awaited_once()
        assert conn._client is None
        assert conn.is_connected is False

    @pytest.mark.asyncio
    async def test_disconnect_cancels_pending_reconnect_task(
        self,
        tmp_dir,
        encryptor,
    ):
        session = Session(os.path.join(tmp_dir, "auth.session"), encryptor)
        conn = MaxConnection(session)

        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def fake_run_reconnect():
            started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        conn._run_reconnect = fake_run_reconnect  # type: ignore[method-assign]

        await conn._request_reconnect()
        await started.wait()
        await conn.disconnect()

        assert cancelled.is_set()
        assert conn._reconnect_task is None
        assert conn.is_connected is False

    @pytest.mark.asyncio
    async def test_request_reconnect_ignored_during_shutdown(self, tmp_dir, encryptor):
        session = Session(os.path.join(tmp_dir, "auth.session"), encryptor)
        conn = MaxConnection(session)
        conn._shutdown_requested = True

        await conn._request_reconnect()

        assert conn._reconnect_task is None
