"""MAX media slots, multipart uploads, attachment notifications and downloads."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from maxbridge.media import uploader
from maxbridge.media.uploader import (
    get_download_url,
    upload_and_send_file,
    upload_and_send_photo,
)
from maxbridge.protocol.errors import MaxApiError
from maxbridge.protocol.max_client import MaxClient
from maxbridge.utils.constants import Opcode


def test_upload_default_follows_working_directory(tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    file = uploads / "photo.jpg"
    file.write_bytes(b"photo")
    other_root = tmp_path / "other"
    other_root.mkdir()

    monkeypatch.chdir(tmp_path)
    uploader._validate_file("uploads/photo.jpg")
    monkeypatch.chdir(other_root)
    with pytest.raises(ValueError, match="outside allowed directories"):
        uploader._validate_file(str(file))


def test_resolved_allowed_dir_does_not_allow_symlink_components(tmp_path, monkeypatch):
    uploads = tmp_path / "uploads"
    uploads.mkdir()
    file = uploads / "photo.jpg"
    file.write_bytes(b"photo")
    dir_link = tmp_path / "uploads-link"
    dir_link.symlink_to(uploads, target_is_directory=True)
    file_link = uploads / "photo-link.jpg"
    file_link.symlink_to(file)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(uploader, "_DEFAULT_ALLOWED_DIRS", [Path("uploads-link")])
    uploader._validate_file(str(file))
    for path in (file_link, dir_link / file.name):
        with pytest.raises(ValueError, match="Symlinks not allowed"):
            uploader._validate_file(str(path))


@pytest.fixture
def upload(tmp_path, monkeypatch):
    path = tmp_path / "report.PDF"
    path.write_bytes(b"contents")
    monkeypatch.setattr(uploader, "_DEFAULT_ALLOWED_DIRS", [tmp_path])
    conn = MagicMock()
    conn.client = MaxClient(config={"max_client": {"user_agent": "TestBrowser"}})
    conn.client.invoke_method = AsyncMock()
    conn.send_message = AsyncMock(return_value={"ok": True})
    session_factory = MagicMock()
    monkeypatch.setattr(uploader.aiohttp, "ClientSession", session_factory)
    session = session_factory.return_value.__aenter__.return_value
    session.post = MagicMock()
    response = session.post.return_value.__aenter__.return_value
    response.status = 200
    response.json = AsyncMock()
    return conn, str(path), session_factory, session.post, response


@pytest.mark.parametrize("key, query, result", [
    ("url", "?photos=42", {"photos": {"41": {"token": "wrong"}, "42": {"token": "ok"}}}),
    ("url", "?photoIds=42", {"photos": {"42": {"token": "ok"}, "43": {"token": "wrong"}}}),
    ("url", "", {"photos": {"only": {"token": "ok"}}}),
    ("uploadUrl", "", {"photoToken": "ok"}),
    ("url", "", {"token": "ok"}),
])
async def test_photo_slot_multipart_and_token_selection(upload, key, query, result):
    conn, path, session_factory, post, response = upload
    url = "https://upload.test/photo" + query
    conn.client.invoke_method.return_value = {"payload": {key: url}}
    response.json.return_value = result

    sent = await upload_and_send_photo(conn, 123, path, "caption")

    conn.client.invoke_method.assert_awaited_once_with(
        opcode=Opcode.UPLOAD_PHOTO, payload={"count": 1, "profile": False},
    )
    assert session_factory.call_args.kwargs["timeout"].total == 300
    assert post.call_args.args == (url,)
    assert post.call_args.kwargs["headers"] == conn.client.http_headers
    form = post.call_args.kwargs["data"]
    assert isinstance(form, aiohttp.FormData) and form.is_multipart
    response.json.assert_awaited_once_with(content_type=None)
    conn.send_message.assert_awaited_once_with(
        123, "caption", attaches=[{"_type": "PHOTO", "photoToken": "ok"}],
    )
    assert sent["sent"] and sent["type"] == "photo"


@pytest.mark.parametrize("result", [
    {}, {"photos": {"1": {}, "2": {}}}, {"error_msg": "failed", "token": "ignore"},
])
async def test_photo_does_not_send_without_successful_token(upload, result):
    conn, path, _, _, response = upload
    conn.client.invoke_method.return_value = {"payload": {"url": "https://upload.test/photo"}}
    response.json.return_value = result
    with pytest.raises(RuntimeError):
        await upload_and_send_photo(conn, 123, path)
    conn.send_message.assert_not_awaited()


FILE_SLOT = {
    "url": "https://upload.test/file", "fileId": 75, "token": "file-token", "name": "new.pdf",
}


async def test_file_registers_before_post_and_waits_for_notification(upload):
    conn, path, session_factory, post, response = upload
    conn.client.invoke_method.return_value = {"payload": {"info": [FILE_SLOT]}}
    posted = asyncio.Event()

    def on_post(*args, **kwargs):
        assert "75" in conn.client._attachment_waiters
        posted.set()
        return post.return_value

    post.side_effect = on_post
    task = asyncio.create_task(upload_and_send_file(conn, 123, path, "caption"))
    await asyncio.wait_for(posted.wait(), 1)
    conn.send_message.assert_not_awaited()
    conn.client._attachment_waiters["75"].set_result(True)
    sent = await asyncio.wait_for(task, 1)

    conn.client.invoke_method.assert_awaited_once_with(
        opcode=Opcode.UPLOAD_FILE,
        payload={"name": "report.PDF", "size": 8, "ext": "pdf", "count": 1},
    )
    assert session_factory.call_args.kwargs["timeout"].total == 300
    assert post.call_args.args == (FILE_SLOT["url"],)
    assert post.call_args.kwargs["headers"] == conn.client.http_headers
    assert post.call_args.kwargs["data"].is_multipart
    response.json.assert_not_awaited()
    conn.send_message.assert_awaited_once_with(123, "caption", attaches=[{
        "_type": "FILE", "fileId": 75, "token": "file-token", "name": "new.pdf", "size": 8,
    }])
    assert not conn.client._attachment_waiters
    assert sent["sent"] and sent["type"] == "file"


async def test_file_timeout_is_best_effort_and_uses_local_name(upload, monkeypatch, caplog):
    conn, path, *_ = upload
    conn.client.invoke_method.return_value = {"payload": {**FILE_SLOT, "name": ""}}
    monkeypatch.setattr(uploader, "ATTACH_READY_TIMEOUT_SEC", 0)
    await upload_and_send_file(conn, 123, path)
    assert "NOTIF_ATTACH" in caplog.text
    assert conn.send_message.await_args.kwargs["attaches"][0]["name"] == "report.PDF"
    assert not conn.client._attachment_waiters


async def test_file_disconnect_cancels_wait_without_sending(upload):
    conn, path, _, post, _ = upload
    conn.client.invoke_method.return_value = {"payload": {"info": [FILE_SLOT]}}

    async def disconnect(*args):
        await conn.client.disconnect()

    post.return_value.__aexit__.side_effect = disconnect
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(upload_and_send_file(conn, 123, path), 1)
    assert not conn.client._attachment_waiters
    conn.send_message.assert_not_awaited()


@pytest.mark.parametrize("send", [upload_and_send_photo, upload_and_send_file])
async def test_bad_slot_never_posts(upload, send):
    conn, path, _, post, _ = upload
    conn.client.invoke_method.return_value = {"payload": {"error": "upload.failed"}}
    with pytest.raises(MaxApiError):
        await send(conn, 123, path)
    for url in ("file://host/path", "https:///no-host"):
        conn.client.invoke_method.return_value = {"payload": {**FILE_SLOT, "url": url}}
        with pytest.raises(ValueError, match="upload URL"):
            await send(conn, 123, path)
    post.assert_not_called()
    conn.send_message.assert_not_awaited()


@pytest.mark.parametrize("send", [upload_and_send_photo, upload_and_send_file])
async def test_non_200_upload_aborts_and_cleans_waiter(upload, send):
    conn, path, _, _, response = upload
    conn.client.invoke_method.return_value = {"payload": FILE_SLOT}
    response.status = 500
    with pytest.raises(RuntimeError, match="HTTP 500"):
        await send(conn, 123, path)
    response.json.assert_not_awaited()
    assert not conn.client._attachment_waiters
    conn.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_download_url_file_uses_file_id_payload():
    conn = MagicMock()
    conn.client.invoke_method = AsyncMock(return_value={
        "payload": {"url": "https://cdn.example.com/doc.pdf"},
    })

    url = await get_download_url(conn, 123, "m1", 77, "file")

    assert url == "https://cdn.example.com/doc.pdf"
    conn.client.invoke_method.assert_awaited_once_with(
        opcode=Opcode.DOWNLOAD_FILE,
        payload={"chatId": 123, "messageId": "m1", "fileId": 77},
    )


@pytest.mark.asyncio
async def test_get_download_url_video_uses_video_id_and_format_url():
    conn = MagicMock()
    conn.client.invoke_method = AsyncMock(return_value={
        "payload": {
            "cache": "ignored-cache",
            "EXTERNAL": "ignored-external",
            "LOW": "https://cdn.example.com/video-low.mp4",
            "HIGH": "https://cdn.example.com/video-high.mp4",
        },
    })

    url = await get_download_url(conn, 123, "m-video", 42, "video")

    assert url == "https://cdn.example.com/video-low.mp4"
    conn.client.invoke_method.assert_awaited_once_with(
        opcode=Opcode.DOWNLOAD_VIDEO,
        payload={"chatId": 123, "messageId": "m-video", "videoId": 42},
    )


@pytest.mark.asyncio
async def test_get_download_url_video_prefers_direct_url_when_present():
    conn = MagicMock()
    conn.client.invoke_method = AsyncMock(return_value={
        "payload": {
            "url": "https://cdn.example.com/direct-video.mp4",
            "LOW": "https://cdn.example.com/video-low.mp4",
        },
    })

    url = await get_download_url(conn, 123, "m-video", 42, "video")

    assert url == "https://cdn.example.com/direct-video.mp4"
