"""Session-screen regression coverage for duplicate authorization cleanup."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.text import Text

from maxbridge.tui.screens import sessions
from maxbridge.tui.screens.sessions import SessionDetailScreen, SessionScreen


def test_failed_duplicate_auth_does_not_persist_temporary_account():
    screen = SessionScreen.__new__(SessionScreen)
    screen._accounts_cfg = {
        "default": {"session_file": "data/default.session"},
        "account_2": {"session_file": "data/account_2.session"},
    }
    screen._config_accounts = {"default": {}}
    screen._refresh = MagicMock()
    screen._load_profile = MagicMock()
    session = MagicMock()
    session.exists.return_value = False

    with patch("maxbridge.tui.screens.sessions.add_account") as add_account:
        screen._finish_new_auth(
            "account_2",
            {"session_file": "data/account_2.session"},
            session,
            False,
        )

    add_account.assert_not_called()
    assert "account_2" not in screen._accounts_cfg
    screen._refresh.assert_called_once_with()


@pytest.mark.asyncio
async def test_duplicate_scan_preserves_declared_account_order():
    screen = SessionScreen.__new__(SessionScreen)
    screen._encryptor = MagicMock()
    screen._accounts_cfg = {
        "default": {"session_file": "data/default.session"},
        "account_2": {"session_file": "data/account_2.session"},
        "account_3": {"session_file": "data/account_3.session"},
    }
    manager = MagicMock()
    manager.find_duplicate_account = AsyncMock(return_value="default")

    with patch(
        "maxbridge.tui.screens.sessions.AccountManager",
        return_value=manager,
    ):
        result = await screen._find_duplicate_account("42", "account_3")

    assert result == "default"
    assert manager.add_account.call_args_list == [
        (("default", {"session_file": "data/default.session"}),),
        (("account_2", {"session_file": "data/account_2.session"}),),
    ]
    manager.find_duplicate_account.assert_awaited_once_with("42")


def test_session_options_escape_cached_profile_fields(tmp_path, monkeypatch):
    session_file = tmp_path / "work.session"
    session_file.write_text("session")
    accounts = {"work": {"session_file": str(session_file)}}
    screen = SessionScreen(accounts, accounts, MagicMock(), MagicMock())
    options = MagicMock()
    monkeypatch.setattr(screen, "query_one", lambda *_args: options)
    screen._sessions_cache["work"] = {
        "name": "[/bold] Ada", "phone": "[green]123", "id": "[/dim]7",
    }

    screen._refresh()

    prompt = options.add_option.call_args_list[0].args[0].prompt
    assert "[/bold] Ada" in prompt.plain
    assert "+[green]123" in prompt.plain
    assert "[/dim]7" in prompt.plain


async def test_session_profile_log_escapes_max_fields_and_errors(monkeypatch):
    contact = {
        "names": [{"type": "ONEME", "firstName": "[/bold] Ada"}],
        "country": "[green]XX",
        "options": ["[/red]option"],
    }
    client = SimpleNamespace(disconnect=AsyncMock())
    connect = AsyncMock(return_value=(client, {"payload": {"profile": {"contact": contact}}}))
    monkeypatch.setattr(sessions, "connect_and_login", connect)
    log = MagicMock()
    screen = SimpleNamespace(
        _session=SimpleNamespace(device_id="device", path="work.session"),
        _aid="work", app=SimpleNamespace(), query_one=lambda *_args: log,
    )

    await SessionDetailScreen._load_profile.__wrapped__(screen)

    profile = Text.from_markup(log.write.call_args.args[0]).plain
    assert profile.count("[/bold] Ada") == 2
    assert "[green]XX" in profile
    assert "[/red]option" in profile
    client.disconnect.assert_awaited_once()

    connect.side_effect = RuntimeError("token=secret [/red] failed")
    await SessionDetailScreen._load_profile.__wrapped__(screen)
    assert "token=[REDACTED] [/red] failed" in Text.from_markup(log.write.call_args.args[0]).plain
