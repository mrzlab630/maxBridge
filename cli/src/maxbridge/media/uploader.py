"""Media upload orchestrator for MAX messenger — native protocol."""

import asyncio
import logging
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import aiohttp

from maxbridge.client.connection import MaxConnection
from maxbridge.protocol.errors import raise_for_payload
from maxbridge.utils.constants import MAX_UPLOAD_SIZE, Opcode

logger = logging.getLogger("maxbridge.media.uploader")

_DEFAULT_ALLOWED_DIRS: list[Path] | None = None
ATTACH_READY_TIMEOUT_SEC = 60


def _upload_url(slot: dict[str, Any]) -> str:
    url = slot.get("url") or slot.get("uploadUrl")
    if not isinstance(url, str) or not url:
        raise RuntimeError("MAX did not return an upload URL")
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Invalid MAX upload URL")
    return url


async def _post_upload(
    path: Path, url: str, headers: dict[str, str], *, photo: bool,
) -> dict[str, Any]:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=300)) as session:
        with path.open("rb") as f:
            data = aiohttp.FormData()
            data.add_field("file", f, filename=path.name)
            async with session.post(url, data=data, headers=headers) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"MAX upload failed: HTTP {resp.status}")
                if not photo:
                    return {}
                result = await resp.json(content_type=None)
                if not isinstance(result, dict) or result.get("error_msg"):
                    raise RuntimeError("MAX photo upload failed")
                return result


def _photo_token(result: dict[str, Any], url: str) -> str:
    query = parse_qs(urlsplit(url).query)
    ids = query.get("photos") or query.get("photoIds")
    photos = result.get("photos")
    if isinstance(photos, dict):
        entry = photos.get(ids[0]) if ids else None
        if entry is None and len(photos) == 1:
            entry = next(iter(photos.values()))
        if isinstance(entry, dict):
            if entry.get("error_msg"):
                raise RuntimeError("MAX photo upload failed")
            if entry.get("token"):
                return entry["token"]
    token = result.get("photoToken") or result.get("token")
    if not token:
        raise RuntimeError("MAX did not return a photo token")
    return token


async def upload_and_send_photo(conn: MaxConnection, chat_id: int,
                                file_path: str,
                                caption: str = "") -> dict[str, Any]:
    """Upload photo via MAX upload flow and send as message."""
    _validate_file(file_path)
    p = Path(file_path)

    client = conn.client
    slot = await client.invoke_method(
        opcode=Opcode.UPLOAD_PHOTO,
        payload={"count": 1, "profile": False},
    )
    payload = slot.get("payload", {})
    raise_for_payload(payload, context="Photo upload")
    upload_url = _upload_url(payload)
    upload_result = await _post_upload(p, upload_url, client.http_headers, photo=True)
    photo_token = _photo_token(upload_result, upload_url)
    result = await conn.send_message(chat_id, caption, attaches=[
        {"_type": "PHOTO", "photoToken": photo_token},
    ])
    logger.info("Photo sent to chat %d", chat_id)
    return {"sent": True, "type": "photo", "result": str(result)}


async def upload_and_send_file(conn: MaxConnection, chat_id: int,
                               file_path: str,
                               caption: str = "") -> dict[str, Any]:
    """Upload file via MAX upload flow and send as message."""
    _validate_file(file_path)
    p = Path(file_path)

    size = p.stat().st_size
    ext = p.suffix.lstrip(".").lower()
    client = conn.client
    slot = await client.invoke_method(
        opcode=Opcode.UPLOAD_FILE,
        payload={"name": p.name, "size": size, "ext": ext, "count": 1},
    )
    payload = slot.get("payload", {})
    raise_for_payload(payload, context="File upload")
    info = payload.get("info")
    entry = info[0] if isinstance(info, list) and info else payload
    if not isinstance(entry, dict):
        raise RuntimeError("Invalid MAX file upload slot")
    upload_url = _upload_url(entry)
    file_id = entry.get("fileId")
    token = entry.get("token")
    slot_name = entry.get("name") or p.name
    if not file_id or not token:
        raise RuntimeError("MAX file upload slot is missing fileId or token")

    # A fast upload can trigger NOTIF_ATTACH before the HTTP response arrives.
    ready_fut = None
    if hasattr(client, "register_attachment_waiter"):
        ready_fut = client.register_attachment_waiter(file_id)
    try:
        await _post_upload(p, upload_url, client.http_headers, photo=False)
        if ready_fut is not None:
            try:
                await asyncio.wait_for(ready_fut, timeout=ATTACH_READY_TIMEOUT_SEC)
            except asyncio.TimeoutError:
                logger.warning("Timed out waiting for NOTIF_ATTACH for file %s", file_id)
    finally:
        if ready_fut is not None:
            client.clear_attachment_waiter(file_id)

    result = await conn.send_message(chat_id, caption, attaches=[
        {"_type": "FILE", "fileId": file_id, "token": token, "name": slot_name, "size": size},
    ])
    logger.info("File sent to chat %d", chat_id)
    return {"sent": True, "type": "file", "result": str(result)}


async def get_download_url(conn: MaxConnection, chat_id: int,
                           message_id: str, file_id: int,
                           media_type: str = "file") -> str:
    """Get direct download URL for a media attachment."""
    if media_type not in ("file", "video"):
        raise ValueError(f"Invalid media_type: {media_type}")
    opcode = Opcode.DOWNLOAD_VIDEO if media_type == "video" else Opcode.DOWNLOAD_FILE
    id_key = "videoId" if media_type == "video" else "fileId"
    result = await conn.client.invoke_method(
        opcode=opcode,
        payload={"chatId": chat_id, "messageId": message_id, id_key: file_id},
    )
    payload = result.get("payload", {})
    if not isinstance(payload, dict):
        return ""
    url = payload.get("url")
    if isinstance(url, str) and url:
        return url
    if media_type == "video":
        for key, value in payload.items():
            if key in {"cache", "EXTERNAL"}:
                continue
            if isinstance(value, str) and value:
                return value
    return ""


def _validate_file(file_path: str) -> None:
    """Validate: exists, regular file, no symlink, allowed dir, size limit."""
    p = Path(file_path).absolute()
    if any(component.is_symlink() for component in (p, *p.parents)):
        raise ValueError(f"Symlinks not allowed: {file_path}")
    if not p.exists():
        raise FileNotFoundError(f"File not found: {file_path}")
    if not p.is_file():
        raise ValueError(f"Not a regular file: {file_path}")
    resolved = p.resolve()
    allowed_dirs = _DEFAULT_ALLOWED_DIRS
    if allowed_dirs is None:
        allowed_dirs = [Path.cwd().resolve() / "uploads"]
    if not any(resolved.is_relative_to(directory.resolve()) for directory in allowed_dirs):
        raise ValueError(f"File outside allowed directories: {file_path}")
    size = p.stat().st_size
    if size > MAX_UPLOAD_SIZE:
        raise ValueError(f"File too large: {size} bytes (max {MAX_UPLOAD_SIZE})")
    if size == 0:
        raise ValueError("File is empty")
