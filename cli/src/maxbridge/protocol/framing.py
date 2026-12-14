"""MAX binary WebSocket frames: fixed header and optionally compressed MsgPack."""

import math
import struct
from typing import Any

import lz4.block
import msgpack

FRAME_HEADER_SIZE = 10
FRAME_PROTO = 10
FRAME_LZ4_THRESHOLD = 32
MAX_BODY_LENGTH = 0xFFFFFF


def _msgpack_default(value: Any) -> msgpack.ExtType:
    if isinstance(value, int) and not isinstance(value, bool):
        # MsgPack has no wider integer tag. Packing the overflowing int again
        # without a decimal fallback would raise the very same OverflowError.
        return msgpack.ExtType(1, msgpack.packb(int(value), default=str, use_bin_type=True))
    raise TypeError(f"Cannot encode {type(value).__name__} as MsgPack")


def _msgpack_ext_hook(code: int, data: bytes) -> Any:
    if code != 1:
        return msgpack.ExtType(code, data)
    try:
        value = _unpack(data)
    except (ValueError, TypeError, msgpack.UnpackException, RecursionError) as exc:
        raise ValueError("Invalid MsgPack extension 1") from exc
    if isinstance(value, str) and value.removeprefix("-").isdecimal():
        number = int(value)
        if not -(1 << 63) <= number < (1 << 64):
            return number
    return value


def _unpack(body: bytes) -> Any:
    return msgpack.unpackb(body, raw=False, strict_map_key=False, ext_hook=_msgpack_ext_hook)


def _stringify_map_keys(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _stringify_map_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_stringify_map_keys(item) for item in value]
    return value


def encode_frame(
    cmd: int, seq: int, opcode: int, payload: dict[str, Any], *, proto: int = FRAME_PROTO,
) -> bytes:
    """Encode a single MAX request or response."""
    if not 0 <= proto <= 0xFF:
        raise ValueError("proto must fit in one byte")
    if not 0 <= cmd <= 0xFF:
        raise ValueError("cmd must fit in one byte")
    if not -32768 <= seq <= 32767:
        raise ValueError("seq must fit in a signed int16")
    if not -32768 <= int(opcode) <= 32767:
        raise ValueError("opcode must fit in a signed int16")

    body = msgpack.packb(payload, default=_msgpack_default, use_bin_type=True)
    compression = 0
    if len(body) > FRAME_LZ4_THRESHOLD:
        compressed = lz4.block.compress(body, store_size=False)
        if len(compressed) < len(body):
            compression = min(math.ceil(len(body) / len(compressed)), 0xFF)
            body = compressed
    if len(body) > MAX_BODY_LENGTH:
        raise ValueError("MAX frame body exceeds the 24-bit length field")

    header = struct.pack(">BBhhB", proto, cmd, seq, int(opcode), compression)
    return header + len(body).to_bytes(3, "big") + body


def decode_frame(
    frame: bytes | bytearray | memoryview, *, expected_proto: int | None = FRAME_PROTO,
) -> dict[str, Any]:
    """Decode and validate a frame, preserving the string-keyed packet contract."""
    frame = bytes(frame)
    if len(frame) < FRAME_HEADER_SIZE:
        raise ValueError("Truncated MAX frame header")
    proto, cmd, seq, opcode, compression = struct.unpack(">BBhhB", frame[:7])
    body_length = int.from_bytes(frame[7:FRAME_HEADER_SIZE], "big")
    if expected_proto is not None and proto != expected_proto:
        raise ValueError(f"Unexpected MAX protocol version: {proto}")
    if len(frame) - FRAME_HEADER_SIZE != body_length:
        raise ValueError("MAX frame body length mismatch")

    body = frame[FRAME_HEADER_SIZE:]
    if compression:
        try:
            body = lz4.block.decompress(body, uncompressed_size=body_length * compression)
        except (lz4.block.LZ4BlockError, OverflowError) as exc:
            raise ValueError("Invalid MAX LZ4 block") from exc
    payload = _unpack(body) if body else {}
    if payload is None:
        payload = {}
    if not isinstance(payload, dict):
        raise ValueError("Expected a map as the MAX frame payload")
    return {
        "ver": proto,
        "cmd": cmd,
        "seq": seq,
        "opcode": opcode,
        "payload": _stringify_map_keys(payload),
    }
