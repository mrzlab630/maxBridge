"""Tests for JSON-RPC 2.0 and MAX API protocol handling."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from maxbridge.bridge.event_bus import EventBus
from maxbridge.ipc.methods import RpcMethods
from maxbridge.ipc.protocol import (
    JsonRpcError,
    make_error,
    make_notification,
    make_response,
    parse_request,
)
from maxbridge.ipc.server import IpcServer
from maxbridge.ipc.stats import StatsCollector
from maxbridge.protocol.errors import MaxApiError, raise_for_payload


def test_wrong_2fa_password_has_a_friendly_error_message():
    with pytest.raises(MaxApiError) as caught:
        raise_for_payload({"error": "password2fa.wrong"})

    assert caught.value.error_code == "password2fa.wrong"
    assert str(caught.value) == "Invalid 2FA password. Check keyboard layout and try again."


@pytest.mark.parametrize("continue_with_ping", [True, False])
async def test_ipc_reader_drains_oversized_line_across_multiple_chunks(continue_with_ping):
    bus = EventBus()
    stats = StatsCollector()
    server = IpcServer(RpcMethods(MagicMock(), bus, stats), bus, {}, stats)
    reader = asyncio.StreamReader(limit=64)
    reader.feed_data(b"x" * 200)
    reported = asyncio.Event()
    writer = MagicMock(drain=AsyncMock(side_effect=reported.set))
    task = asyncio.create_task(server._read_loop(reader, writer, "client"))

    try:
        await asyncio.wait_for(reported.wait(), timeout=1)
        reader.feed_data(b"x" * 200)
        if continue_with_ping:
            reader.feed_data(b'\n{"jsonrpc":"2.0","method":"ping","id":9}\n')
        reader.feed_eof()
        await asyncio.wait_for(task, timeout=1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    replies = [json.loads(call.args[0]) for call in writer.write.call_args_list]
    assert replies[0]["error"] == {"code": JsonRpcError.PARSE_ERROR, "message": "Request too large"}
    expected = [{"jsonrpc": "2.0", "result": {"pong": True}, "id": 9}]
    assert replies[1:] == (expected if continue_with_ping else [])


class TestParseRequest:
    def test_valid_request(self):
        raw = json.dumps({"jsonrpc": "2.0", "method": "ping", "id": 1})
        method, err, params, req_id = parse_request(raw)
        assert method == "ping"
        assert err is None
        assert params == {}
        assert req_id == 1

    def test_with_params(self):
        raw = json.dumps({"jsonrpc": "2.0", "method": "send", "params": {"a": 1}, "id": 2})
        method, err, params, req_id = parse_request(raw)
        assert method == "send"
        assert params == {"a": 1}

    def test_invalid_json(self):
        method, err, params, req_id = parse_request("{bad json")
        assert method is None
        assert "Parse error" in err

    def test_missing_method(self):
        raw = json.dumps({"jsonrpc": "2.0", "id": 1})
        method, err, params, req_id = parse_request(raw)
        assert method is None
        assert "missing method" in err

    def test_not_object(self):
        method, err, params, req_id = parse_request('"string"')
        assert method is None
        assert "not an object" in err

    def test_non_dict_params_ignored(self):
        raw = json.dumps({"jsonrpc": "2.0", "method": "x", "params": [1, 2], "id": 1})
        method, err, params, req_id = parse_request(raw)
        assert params == {}


class TestMakeResponse:
    def test_success(self):
        resp = make_response({"pong": True}, 1)
        data = json.loads(resp)
        assert data["jsonrpc"] == "2.0"
        assert data["result"]["pong"] is True
        assert data["id"] == 1


class TestMakeError:
    def test_error(self):
        resp = make_error(JsonRpcError.METHOD_NOT_FOUND, "Not found", 5)
        data = json.loads(resp)
        assert data["error"]["code"] == -32601
        assert data["error"]["message"] == "Not found"
        assert data["id"] == 5

    def test_error_with_data(self):
        resp = make_error(-1, "err", 1, data={"detail": "x"})
        data = json.loads(resp)
        assert data["error"]["data"]["detail"] == "x"


class TestMakeNotification:
    def test_notification(self):
        note = make_notification("message", {"chat_id": 1})
        data = json.loads(note)
        assert "id" not in data
        assert data["method"] == "message"
        assert data["params"]["chat_id"] == 1
