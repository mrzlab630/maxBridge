"""Tests for configuration loading."""

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from maxbridge.commander import Commander
from maxbridge.config import (
    _apply_env_overrides,
    _deep_merge,
    get_nested,
    load_config,
    runtime_root_for_config,
)
from maxbridge.main import MaxBridgeDaemon, TerminalAuthenticator
from maxbridge.protocol.max_client import MaxClient
from maxbridge.tui.helpers import connect_and_login


def test_packaged_and_client_defaults_match_web_fingerprint(tmp_path):
    defaults = load_config(tmp_path / "absent.yaml")
    for config in (defaults, {}):
        client = MaxClient(config=config)
        assert client._ws_host == "wss://api.oneme.ru/websocket"
        assert client._rpc_version == 10
        assert client.http_headers["Origin"] == "https://web.max.ru"
        user_agent = client.http_headers["User-Agent"]
        assert "Chrome/152.0.0.0" in user_agent
        assert client._hello == {
            "deviceType": "WEB", "pushDeviceType": "WEBPUSH",
            "locale": "ru", "deviceLocale": "ru", "osVersion": "Linux",
            "deviceName": "Google Chrome 152.0", "headerUserAgent": user_agent,
            "isPwa": False, "appVersion": "26.11.9", "screen": "1920x1080 1.0x",
            "timezone": "Europe/Moscow",
        }


@pytest.mark.parametrize("entry_point", [TerminalAuthenticator, MaxBridgeDaemon])
async def test_selected_config_reaches_managed_account(entry_point, tmp_path, monkeypatch):
    path = tmp_path / "custom.yaml"
    path.write_text(
        "max_client:\n  ws_host: wss://custom.test/ws\n  hello:\n    locale: en\n",
        encoding="utf-8",
    )
    config = load_config(path)
    config["security"]["key_file"] = str(tmp_path / "master.key")
    config["accounts"]["default"]["session_file"] = str(tmp_path / "test.session")
    monkeypatch.setattr(MaxClient, "connect", AsyncMock())

    account = entry_point(config)._manager.require("default")
    client = await account.connection.create_raw_client()
    assert client._ws_host == "wss://custom.test/ws"
    assert client._hello["locale"] == "en"
    assert client._hello["deviceType"] == "WEB"
    await account.connection.release_raw_client()


async def test_commander_and_tui_pass_selected_config(tmp_path, monkeypatch):
    config = {
        "security": {"key_file": str(tmp_path / "master.key")},
        "accounts": {"work": {"session_file": str(tmp_path / "work.session")}},
        "max_client": {"app_version": "test-version"},
    }
    commander = Commander(config)
    monkeypatch.setattr("maxbridge.commander.Session.load", lambda self: True)
    monkeypatch.setattr(MaxClient, "connect", AsyncMock())
    qr_auth = AsyncMock()
    monkeypatch.setattr("maxbridge.commander.authenticate_qr", qr_auth)
    monkeypatch.setattr("maxbridge.tui.helpers.login_with_token", AsyncMock())

    client, session = commander._connect_account("work")
    await commander._do_qr_auth(session)
    tui_client, _ = await connect_and_login(MagicMock(), config=config)
    for selected in (client, qr_auth.await_args.args[0], tui_client):
        assert selected._hello["appVersion"] == "test-version"


class TestDeepMerge:
    def test_simple(self):
        assert _deep_merge({"a": 1}, {"b": 2}) == {"a": 1, "b": 2}

    def test_override(self):
        assert _deep_merge({"a": 1}, {"a": 2}) == {"a": 2}

    def test_nested(self):
        base = {"x": {"a": 1, "b": 2}}
        override = {"x": {"b": 3, "c": 4}}
        result = _deep_merge(base, override)
        assert result == {"x": {"a": 1, "b": 3, "c": 4}}


class TestGetNested:
    def test_simple(self):
        cfg = {"a": {"b": {"c": 42}}}
        assert get_nested(cfg, "a.b.c") == 42

    def test_default(self):
        assert get_nested({}, "a.b", "fallback") == "fallback"

    def test_partial_path(self):
        cfg = {"a": 1}
        assert get_nested(cfg, "a.b.c", "nope") == "nope"


class TestLoadConfig:
    def test_loads_defaults(self):
        cfg = load_config()
        assert "accounts" in cfg or "max" in cfg
        assert "ipc" in cfg
        assert "logging" in cfg

    def test_checkout_config_resolves_stable_checkout_state_root(
        self, tmp_path, monkeypatch
    ):
        checkout = tmp_path / "checkout" / "cli"
        config_path = checkout / "config" / "local.yaml"
        config_path.parent.mkdir(parents=True)
        config_path.write_text("logging:\n  level: DEBUG\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        cfg = load_config(config_path.relative_to(tmp_path))
        monkeypatch.chdir(tmp_path.parent)

        assert cfg.source_path == config_path
        assert cfg.runtime_root == checkout
        assert cfg.telegram_config_path == checkout / "data" / "telegram.json"
        assert cfg["logging"]["level"] == "DEBUG"

    def test_discovered_checkout_config_uses_same_state_root(self, tmp_path, monkeypatch):
        config_path = tmp_path / "config" / "local.yaml"
        config_path.parent.mkdir()
        config_path.write_text("{}\n", encoding="utf-8")
        monkeypatch.chdir(tmp_path)

        cfg = load_config()

        assert cfg.source_path == config_path
        assert cfg.runtime_root == tmp_path
        assert cfg.telegram_config_path == tmp_path / "data" / "telegram.json"

    def test_system_config_uses_systemd_state_directory(self):
        assert runtime_root_for_config(Path("/etc/maxbridge/config.yaml")) == Path(
            "/var/lib/maxbridge"
        )


class TestEnvironmentOverrides:
    def test_daemon_pid_file_uses_exact_nested_mapping(self, monkeypatch):
        config = {"daemon": {"pid_file": "/tmp/original.pid"}}
        monkeypatch.setenv("MAXBRIDGE_DAEMON_PID_FILE", "/run/maxbridge/maxbridge.pid")

        _apply_env_overrides(config)

        assert config["daemon"]["pid_file"] == "/run/maxbridge/maxbridge.pid"
        assert "pid" not in config["daemon"]

    def test_missing_daemon_pid_override_preserves_config(self, monkeypatch):
        config = {"daemon": {"pid_file": "/tmp/original.pid"}}
        monkeypatch.delenv("MAXBRIDGE_DAEMON_PID_FILE", raising=False)

        _apply_env_overrides(config)

        assert config["daemon"]["pid_file"] == "/tmp/original.pid"

    def test_similar_unapproved_environment_name_is_ignored(self, monkeypatch):
        config = {"daemon": {"pid_file": "/tmp/original.pid"}}
        monkeypatch.setenv("MAXBRIDGE_DAEMON_PID_FILE_EXTRA", "/tmp/unapproved.pid")

        _apply_env_overrides(config)

        assert config == {"daemon": {"pid_file": "/tmp/original.pid"}}
