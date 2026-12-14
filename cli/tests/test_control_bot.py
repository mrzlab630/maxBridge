"""Tests for the Telegram control bot."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

import maxbridge.telegram.control_bot as control_bot_module
from maxbridge.ipc.stats import StatsCollector
from maxbridge.telegram.config import TelegramConfig, save_telegram_config
from maxbridge.telegram.control_bot import (
    TelegramControlBot,
    TelegramPollingExternalConflict,
    _normalize_secret_text,
    _NormalizedSecret,
    _PendingSecretPrompt,
)


class TestTelegramControlBot:
    def test_normalize_secret_text_trims_and_removes_zero_width(self):
        normalized = _normalize_secret_text("  se\u200bcret  ")

        assert normalized == _NormalizedSecret(
            value="secret",
            raw_length=11,
            clean_length=6,
            trimmed=True,
            zero_width_removed=1,
        )

    def test_normalize_secret_text_rejects_hidden_control_chars(self):
        with pytest.raises(ValueError, match="скрытые символы"):
            _normalize_secret_text("secret\nline")

    def _make_bot(self):
        manager = MagicMock()
        manager.account_ids = ["default"]
        manager.status.return_value = {
            "default": {
                "connected": False,
                "phone": "+79990000000",
                "has_session": True,
            }
        }
        stats = StatsCollector()
        stats.record_message_received("default")
        stats.record_message_delivered("default")
        stats.record_rpc_error("send_message", "default", "temporary failure")

        bot = TelegramControlBot(manager, stats)
        bot._config = TelegramConfig(
            enabled=True,
            bot_token="123:ABC",
            chat_id="-1000000000001",
            allowed_chat_ids=["-1000000000001", "1000000001"],
        )
        bot.set_status_provider(lambda: {
            "daemon": {"running": True, "shutdown_requested": False},
            "telegram": {
                "control_bot_ready": True,
                "forwarder_ready": True,
                "alerts_enabled": True,
            },
            "bridge": {
                "ipc_running": True,
                "ipc_clients": 2,
                "subscribers": 3,
            },
        })
        return bot, manager

    @pytest.mark.asyncio
    async def test_auth_command_starts_qr_flow(self):
        bot, _manager = self._make_bot()
        bot._send_message = AsyncMock()
        bot._start_auth_task = MagicMock(return_value=True)

        await bot._handle_message({
            "chat": {"id": -1000000000001},
            "text": "/auth@msgMaxBridge_bot",
        })

        bot._start_auth_task.assert_called_once_with(
            "default",
            "Manual Telegram /auth request",
            requested_by="manual",
            target_chat_id="-1000000000001",
        )
        bot._send_message.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auth_command_ignores_foreign_chat(self):
        bot, _manager = self._make_bot()
        bot._send_message = AsyncMock()
        bot._start_auth_task = MagicMock(return_value=True)

        await bot._handle_message({
            "chat": {"id": 777},
            "text": "/auth",
        })

        bot._start_auth_task.assert_not_called()
        bot._send_message.assert_not_called()

    @pytest.mark.asyncio
    async def test_status_command_replies_to_private_chat(self):
        bot, _manager = self._make_bot()
        bot._send_message = AsyncMock()

        await bot._handle_message({
            "chat": {"id": 1000000001},
            "text": "/status",
        })

        bot._send_message.assert_awaited_once()
        assert bot._send_message.await_args.kwargs["chat_id"] == "1000000001"

    @pytest.mark.asyncio
    async def test_update_command_sends_runtime_summary(self):
        bot, _manager = self._make_bot()
        bot._send_message = AsyncMock()

        await bot._handle_message({
            "chat": {"id": -1000000000001},
            "text": "/update",
        })

        bot._send_message.assert_awaited_once()
        text = bot._send_message.await_args.args[0]
        assert "Сводка maxBridge" in text
        assert "default" in text
        assert "temporary failure" in text

    @pytest.mark.asyncio
    async def test_status_command_sends_health_summary(self):
        bot, _manager = self._make_bot()
        bot._send_message = AsyncMock()

        await bot._handle_message({
            "chat": {"id": -1000000000001},
            "text": "/status@msgMaxBridge_bot",
        })

        bot._send_message.assert_awaited_once()
        text = bot._send_message.await_args.args[0]
        assert "maxBridge не подключён к MAX" in text
        assert "🧭 Общая картина" in text
        assert "🤖 Telegram" in text
        assert "Бот управления: ✅ работает" in text
        assert "Форвардер: ✅ работает" in text
        assert "IPC-сервер: ✅ работает" in text
        assert "📎 Вложения" in text
        assert "RPC-ошибок: 1" in text
        assert "📡 RPC" in text

    @pytest.mark.asyncio
    async def test_request_auth_nowait_schedules_auto_flow(self):
        bot, _manager = self._make_bot()
        bot._loop = MagicMock()
        bot._loop.is_closed.return_value = False
        bot._loop.call_soon_threadsafe = lambda fn: fn()
        bot._http = MagicMock()
        bot._start_auth_task = MagicMock(return_value=True)

        bot.request_auth_nowait("default", RuntimeError("token expired"))

        bot._start_auth_task.assert_called_once_with(
            "default",
            "token expired",
            requested_by="auto",
        )

    @pytest.mark.asyncio
    async def test_non_command_message_fulfills_pending_secret_prompt(self):
        bot, _manager = self._make_bot()
        future = asyncio.get_running_loop().create_future()
        bot._pending_secret_prompts["1000000001"] = _PendingSecretPrompt(
            future=future,
            account_id="default",
            prompt_message_id=11,
            kind="max-password",
        )

        await bot._handle_message({
            "chat": {"id": 1000000001},
            "message_id": 77,
            "text": "secret-password",
        })

        assert future.done() is True
        reply = future.result()
        assert reply.text == "secret-password"
        assert reply.message_id == 77

    @pytest.mark.asyncio
    async def test_send_qr_message_prefers_photo(self, monkeypatch):
        bot, _manager = self._make_bot()
        bot._send_photo = AsyncMock(return_value={"result": {"message_id": 5}})
        bot._send_message = AsyncMock()
        monkeypatch.setattr(control_bot_module, "render_qr_png", lambda _url: b"png")

        response = await bot._send_qr_message(
            "default",
            "https://example.com/qr",
            "Manual Telegram /auth request",
            chat_id="1000000001",
        )

        assert response == {"result": {"message_id": 5}}
        bot._send_photo.assert_awaited_once()
        bot._send_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_send_qr_message_falls_back_to_text(self, monkeypatch):
        bot, _manager = self._make_bot()
        bot._send_photo = AsyncMock(return_value=None)
        bot._send_message = AsyncMock(return_value={"result": {"message_id": 6}})
        monkeypatch.setattr(control_bot_module, "render_qr_png", lambda _url: b"png")

        response = await bot._send_qr_message(
            "default",
            "https://example.com/qr",
            "Manual Telegram /auth request",
            chat_id="1000000001",
        )

        assert response == {"result": {"message_id": 6}}
        bot._send_photo.assert_awaited_once()
        bot._send_message.assert_awaited_once()

    async def test_qr_flow_releases_raw_client_and_activates_manager_producer(self, monkeypatch):
        bot, manager = self._make_bot()
        account = manager.require.return_value
        account.is_connected = False
        account.connect = AsyncMock()
        account.connection.create_raw_client = AsyncMock()
        account.connection.release_raw_client = AsyncMock()

        async def activate(account_id):
            assert account_id == "default"
            account.connection.release_raw_client.assert_awaited_once_with()

        manager.activate_reauthenticated_account = AsyncMock(side_effect=activate)
        bot._send_qr_message = AsyncMock(return_value={"result": {"message_id": 5}})
        bot._delete_message = AsyncMock()
        bot._send_message = AsyncMock()
        monkeypatch.setattr(control_bot_module, "request_qr_session", AsyncMock(
            return_value=SimpleNamespace(qr_link="https://example.test/qr"),
        ))
        monkeypatch.setattr(control_bot_module, "poll_qr_until_scanned", AsyncMock(
            return_value=True,
        ))
        monkeypatch.setattr(control_bot_module, "complete_qr_auth", AsyncMock())

        await bot._run_auth_flow("default", "manual", "manual", "1000000001")

        manager.activate_reauthenticated_account.assert_awaited_once_with("default")
        account.connect.assert_not_awaited()
        bot._delete_message.assert_awaited_once_with(5, chat_id="1000000001")
        assert "Авторизация восстановлена" in bot._send_message.await_args.args[0]

    async def test_send_message_uses_balanced_html_and_modern_preview_options(self):
        bot, _manager = self._make_bot()
        bot._call = AsyncMock()
        text = "<b>" + ("x" * 4087) + "&amp;tail</b>"

        await bot._send_message(text)

        method, payload = bot._call.await_args.args
        assert method == "sendMessage"
        assert payload["text"] == "<b>" + ("x" * 4087) + "</b>"
        assert payload["link_preview_options"] == {"is_disabled": True}
        assert "disable_web_page_preview" not in payload

    @pytest.mark.asyncio
    async def test_call_logs_transient_disconnect_as_warning(self, caplog):
        bot, _manager = self._make_bot()
        bot._http = _FailingHttp(
            aiohttp.ServerDisconnectedError("Server disconnected"),
        )

        with caplog.at_level(logging.WARNING, logger="maxbridge.telegram.control_bot"):
            result = await bot._call("getUpdates", {"timeout": 30})

        assert result is None
        assert "transient request error" in caplog.text
        assert "ServerDisconnectedError" in caplog.text
        assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.fixture
def reloadable_bot(tmp_path, monkeypatch):
    path = tmp_path / "custom-telegram.json"
    bot = TelegramControlBot(MagicMock(), StatsCollector(), bot_username="Fallback_bot",
                             config_path=path)
    lease_factory = MagicMock()
    session_factory = MagicMock(side_effect=lambda **_: MagicMock(
        closed=False, close=AsyncMock(),
    ))
    monkeypatch.setattr(control_bot_module, "TelegramPollingLease", lease_factory)
    monkeypatch.setattr(control_bot_module.aiohttp, "ClientSession", session_factory)
    bot._bootstrap_offset = AsyncMock(return_value=123)
    bot._poll_loop = AsyncMock(side_effect=asyncio.Event().wait)
    return bot, path, lease_factory, session_factory


async def test_custom_path_reload_restarts_polling_and_discovers_bot_username(reloadable_bot):
    bot, path, lease_factory, session_factory = reloadable_bot
    config = TelegramConfig(enabled=True, bot_token="old", chat_id="1")
    save_telegram_config(config, path)
    bot._call = AsyncMock(side_effect=[{"result": {"username": "ActualBot"}}, None, None])

    try:
        await bot.start()
        initial_poll = bot._poll_task
        initial_http = bot._http
        assert bot.is_ready
        assert bot._parse_command("/status@ActualBot") == ("status", "")
        assert bot._parse_command("/status@Fallback_bot") == ("", "")
        bot._call.assert_awaited_once_with("getMe", {})

        path.write_text("{", encoding="utf-8")
        assert not await bot.reload()
        assert bot._poll_task is initial_poll

        save_telegram_config(TelegramConfig(True, "old", "1", ["3"]), path)
        assert await bot.reload()
        assert initial_poll.cancelled()
        initial_http.close.assert_awaited_once_with()
        assert bot._allowed_chat_ids == {"3"}
        assert bot._parse_command("/status@Fallback_bot") == ("status", "")

        save_telegram_config(TelegramConfig(True, "new", "2", ["2"]), path)
        assert await bot.reload()
        assert bot._default_chat_id == "2"
        assert bot.is_ready
        assert not await bot.reload()
        lease_factory.assert_called_with("new")
        assert session_factory.call_count == 3

        save_telegram_config(TelegramConfig(), path)
        assert await bot.reload()
        assert not bot.is_ready
        assert bot.polling_health["conflict_state"] == "disabled"
    finally:
        await bot.stop()


@pytest.mark.parametrize("at_startup", [True, False])
async def test_reload_never_reopens_latched_external_conflict(reloadable_bot, at_startup):
    bot, path, lease_factory, session_factory = reloadable_bot
    save_telegram_config(TelegramConfig(True, "original", "1"), path)
    conflict = TelegramPollingExternalConflict()
    bot._call = AsyncMock(return_value=None)
    if at_startup:
        bot._bootstrap_offset.side_effect = conflict
    else:
        del bot._poll_loop
        bot._get_updates = AsyncMock(side_effect=conflict)

    await bot.start()
    if not at_startup:
        await asyncio.wait_for(bot._poll_task, timeout=1)
    for config in [TelegramConfig(), TelegramConfig(True, "replacement", "2", ["2"])]:
        save_telegram_config(config, path)
        assert not await bot.reload()
        await bot.start()
        await bot.stop()

    assert bot.polling_health == {
        "polling_enabled": False,
        "lease_held": False,
        "conflict_state": "external_conflict",
        "consecutive_conflicts": 1,
    }
    lease_factory.assert_called_once_with("original")
    lease_factory.return_value.release.assert_called_once_with()
    session_factory.assert_called_once()
    assert bot._call.await_count == (0 if at_startup else 1)


class _FailingHttp:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def post(self, *_args, **_kwargs):
        return _FailingContext(self._exc)


class _FailingContext:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *_args):
        return False
