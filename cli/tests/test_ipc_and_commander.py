"""Regression tests for IPC methods, Unix socket setup, and Commander."""

import asyncio
import json
import stat
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from maxbridge import commander
from maxbridge.bridge.event_bus import EventBus
from maxbridge.ipc.methods import RpcMethods
from maxbridge.ipc.protocol import JsonRpcError
from maxbridge.ipc.server import IpcServer
from maxbridge.ipc.stats import StatsCollector
from maxbridge.tui import app as tui_app
from maxbridge.utils.constants import Opcode


@pytest.fixture
def rpc():
    connection = SimpleNamespace(send_message=AsyncMock(), get_chat_history=AsyncMock())
    manager = SimpleNamespace(
        account_ids=["work"],
        require=MagicMock(return_value=SimpleNamespace(connection=connection)),
    )
    bus = EventBus()
    stats = StatsCollector()
    return RpcMethods(manager, bus, stats), bus, stats, connection


async def test_unix_socket_is_private_without_changing_umask(tmp_path, monkeypatch, rpc):
    methods, bus, stats, _ = rpc
    path = tmp_path / "ipc.sock"
    server = IpcServer(methods, bus, {"unix_socket": str(path)}, stats)

    def reject_umask(_mask):
        pytest.fail("IPC startup must not change the process umask")

    async def start_serving():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    socket_server = MagicMock(start_serving=AsyncMock(side_effect=start_serving),
                              wait_closed=AsyncMock())

    async def bind(_handler, *, path, limit, start_serving):
        assert path == str(socket_path)
        assert not start_serving
        socket_path.touch(mode=0o666)
        return socket_server

    socket_path = path
    monkeypatch.setattr("maxbridge.ipc.server.asyncio.start_unix_server", bind)
    monkeypatch.setattr("maxbridge.ipc.server.os.umask", reject_umask)
    await server.start()
    try:
        socket_server.start_serving.assert_awaited_once()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        await server.stop()
    assert not path.exists()


@pytest.mark.parametrize(("method", "params"), [
    ("errors", {"limit": True}),
    ("send_message", {"chat_id": True, "text": "hello"}),
    ("send_photo", {"chat_id": True, "file_path": "p"}),
    ("send_file", {"chat_id": True, "file_path": "p"}),
    ("get_history", {"chat_id": True}),
    ("get_history", {"chat_id": -42, "count": False}),
    ("get_chat_info", {"chat_id": True}),
    ("get_user_info", {"user_ids": [1, True]}),
    ("get_download_url", {"chat_id": -42, "message_id": "m", "file_id": True}),
    ("get_download_url", {"chat_id": True, "message_id": "m", "file_id": 1}),
    ("subscribe", {"chat_ids": [True]}),
])
async def test_rpc_rejects_bool_where_integer_is_required(rpc, method, params):
    methods, _, _, _ = rpc
    with pytest.raises((ValueError, TypeError)):
        await methods.get(method)(**params)
    methods._manager.require.assert_not_called()


async def test_send_message_keeps_legacy_result_and_returns_structured_payload(rpc):
    methods, _, _, connection = rpc
    payload = {"message": {"id": "m1"}}
    envelope = {"opcode": Opcode.SEND_MESSAGE, "payload": payload}
    connection.send_message.return_value = envelope

    assert await methods.send_message(chat_id=-42, text="hello") == {
        "sent": True, "account_id": "work", "result": str(envelope), "payload": payload,
    }


async def test_failed_max_send_returns_rpc_error_and_redacts_error_log(rpc):
    methods, bus, stats, connection = rpc
    connection.send_message.return_value = {"payload": {"error": "token=test-secret"}}
    server = IpcServer(methods, bus, {}, stats)
    reader = asyncio.StreamReader()
    reader.feed_data(
        b'{"method":"send_message","params":{"chat_id":-42,"text":"hello"},"id":1}\n'
        b'{"method":"errors","id":2}\n'
    )
    reader.feed_eof()
    writer = MagicMock(drain=AsyncMock())

    await server._read_loop(reader, writer, "client")

    failure, errors = [json.loads(call.args[0]) for call in writer.write.call_args_list]
    assert failure["error"]["code"] == JsonRpcError.INTERNAL_ERROR
    assert "result" not in failure
    assert "MAX API error" in failure["error"]["message"]
    assert "token=[REDACTED]" in errors["result"]["errors"][0]["error"]
    assert "test-secret" not in str([failure, errors])


async def test_subscribe_rejects_invalid_filter_before_installing_it(rpc):
    methods, bus, stats, _ = rpc
    server = IpcServer(methods, bus, {}, stats)
    reader = asyncio.StreamReader()
    reader.feed_data(
        b'{"method":"subscribe","params":{"account_ids":["work"],"chat_ids":[-42]},"id":1}\n'
        b'{"method":"subscribe","params":{"chat_ids":[true]},"id":2}\n'
    )
    reader.feed_eof()
    writer = MagicMock(drain=AsyncMock())

    await server._read_loop(reader, writer, "client")

    success, failure = [json.loads(call.args[0]) for call in writer.write.call_args_list]
    assert success["result"]["filter"] == {"account_ids": ["work"], "chat_ids": [-42]}
    assert failure["error"]["code"] == JsonRpcError.INVALID_PARAMS
    assert bus.get_filter("client").to_dict() == success["result"]["filter"]


async def test_schema_matches_registered_methods_and_stats(rpc):
    methods, _, stats, _ = rpc
    schema = {item["name"]: item for item in (await methods.schema())["methods"]}
    assert set(schema) == set((await methods.list_methods())["methods"]) | {"auth"}
    assert {param["name"] for param in schema["subscribe"]["params"]} == {
        "account_ids", "chat_ids",
    }
    stats_schema = schema["stats"]["returns"]["properties"]
    snapshot = stats.get_stats()
    assert stats_schema.keys() == snapshot.keys()
    for section in ("attachments", "errors", "connections"):
        assert stats_schema[section]["properties"].keys() == snapshot[section].keys()
    stats.record_rpc_error("send_message", "work", "failed")
    errors = schema["errors"]["returns"]
    assert errors["type"] == "object"
    error_fields = errors["properties"]["errors"]["items"]["properties"]
    assert error_fields.keys() == stats.get_errors()[0].keys()
    accounts = schema["accounts"]["returns"]
    assert schema["status"]["returns"]["properties"]["accounts"] == accounts
    account_fields = accounts["additionalProperties"]["properties"]
    assert {"canonical", "duplicate_of", "reason"} <= account_fields.keys()


def test_commander_loads_dynamic_accounts_and_preserves_static_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "data"
    data.mkdir()
    (data / "accounts.json").write_text(
        '{"dynamic":{"session_file":"d.session"},"work":{"phone":"stored"}}'
    )
    cli = commander.Commander({"accounts": {"work": {"phone": "configured"}}})
    assert cli._accounts_cfg == {
        "work": {"phone": "configured"}, "dynamic": {"session_file": "d.session"},
    }


def test_commander_checks_pm2_pid_when_configured_pid_is_invalid(tmp_path, monkeypatch):
    monkeypatch.setattr(tui_app, "_runtime_root", lambda: tmp_path)
    configured = tmp_path / "configured.pid"
    configured.write_text("-1")
    pm2_pid = tmp_path / "data/maxbridge.pid"
    pm2_pid.parent.mkdir()
    pm2_pid.write_text("555")
    kill = MagicMock()
    monkeypatch.setattr(commander.os, "kill", kill)

    assert commander.Commander._daemon_pid(SimpleNamespace(_pid_file=configured)) == 555
    kill.assert_called_once_with(555, 0)


def test_cmd_open_accepts_signed_chat_id():
    cli = SimpleNamespace(_open_chat=AsyncMock())
    commander.Commander.cmd_open(cli, "-68123456789 work")
    cli._open_chat.assert_awaited_once_with("work", -68123456789)


async def test_commander_history_is_anchored_at_current_time(monkeypatch):
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), login_by_token=AsyncMock(),
        invoke_method=AsyncMock(return_value={"payload": {}}),
        set_packet_callback=MagicMock(),
    )
    listening = asyncio.Event()
    client.set_packet_callback.side_effect = lambda _: listening.set()
    session = SimpleNamespace(token="dummy", device_id="device")
    cli = SimpleNamespace(_connect_account=lambda _: (client, session))
    monkeypatch.setattr(commander.time, "time", lambda: 1700000000.125)
    task = asyncio.create_task(commander.Commander._open_chat(cli, "work", -42))
    try:
        await asyncio.wait_for(listening.wait(), timeout=1)
        assert client.invoke_method.await_args.kwargs == {
            "opcode": Opcode.GET_HISTORY,
            "payload": {
                "chatId": -42, "from": 1700000000125, "forward": 0,
                "backward": 20, "getMessages": True,
            },
        }
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    client.disconnect.assert_awaited_once()


async def test_commander_lists_login_chats_and_resolves_dialog_contacts(capsys):
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(), invoke_method=AsyncMock(),
        login_by_token=AsyncMock(return_value={"payload": {
            "profile": {"contact": {"id": 1}},
            "contacts": [{"id": 2, "names": [{"firstName": "Ada"}]}],
            "chats": [
                {"id": -42, "type": "CHANNEL", "title": "News", "lastEventTime": 1},
                {"chatId": -43, "type": "DIALOG", "participants": {"1": {}, "2": {}},
                 "lastEventTime": 2},
            ],
        }}),
    )
    session = SimpleNamespace(token="dummy", device_id="device")
    cli = SimpleNamespace(_connect_account=lambda _: (client, session))

    await commander.Commander._show_chats(cli, "work")

    output = capsys.readouterr().out
    assert "News" in output and "(CHANNEL) [id:-42]" in output
    assert "Ada" in output and "(DIALOG) [id:-43]" in output
    assert output.index("[id:-43]") < output.index("[id:-42]")
    client.invoke_method.assert_not_called()
    client.disconnect.assert_awaited_once()


async def test_commander_resolves_non_contact_dialogs(capsys):
    client = SimpleNamespace(
        connect=AsyncMock(), disconnect=AsyncMock(),
        invoke_method=AsyncMock(return_value={"payload": {
            "contacts": [{"userId": "-7", "nick": "Service"}, {"id": "8", "username": "Bot"}],
        }}),
        login_by_token=AsyncMock(return_value={"payload": {
            "profile": {"contact": {"id": "42"}},
            "chats": [
                {"id": -10, "type": "DIALOG", "participants": {42: {}, "-7": {}}},
                {"id": -11, "type": "DIALOG",
                 "participants": {"42": {}, "+8": {}, True: {}, 10: {}}},
                {"id": -12, "type": "DIALOG", "participants": {"42": {}}},
                {"id": -13, "type": "DIALOG", "name": "Named", "participants": {9: {}}},
            ],
        }}),
    )
    session = SimpleNamespace(token="dummy", device_id="device")
    cli = SimpleNamespace(_connect_account=lambda _: (client, session))

    await commander.Commander._show_chats(cli, "work")

    client.invoke_method.assert_awaited_once_with(
        opcode=Opcode.RESOLVE_USERS, payload={"contactIds": [-7, 8, 10]},
    )
    output = capsys.readouterr().out
    for chat_id, title in [(-10, "Service"), (-11, "Bot"), (-12, "Избранное"), (-13, "Named")]:
        assert f"{title}{commander.C_RESET} (DIALOG) [id:{chat_id}]" in output
    client.disconnect.assert_awaited_once()
