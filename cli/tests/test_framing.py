"""Wire-level tests for MAX binary packets."""

import math
import struct

import lz4.block
import msgpack
import pytest

from maxbridge.protocol.framing import FRAME_HEADER_SIZE, decode_frame, encode_frame
from maxbridge.utils.constants import Opcode


def test_small_frame_has_exact_big_endian_header_and_msgpack_body():
    frame = encode_frame(0, -2, Opcode.HELLO, {"x": Opcode.HELLO})
    assert frame == bytes.fromhex("0a 00 ff fe 00 06 00 00 00 04 81 a1 78 06")
    assert decode_frame(memoryview(frame)) == {
        "ver": 10, "cmd": 0, "seq": -2, "opcode": 6, "payload": {"x": 6},
    }


def test_compressed_frame_uses_raw_lz4_and_ceiling_ratio():
    payload = {"text": "Привет!" * 1000}
    body = msgpack.packb(payload, use_bin_type=True)
    compressed = lz4.block.compress(body, store_size=False)
    frame = encode_frame(1, 32767, 288, payload)

    assert frame[6] == math.ceil(len(body) / len(compressed)) > 1
    assert int.from_bytes(frame[7:10], "big") == len(compressed)
    assert frame[FRAME_HEADER_SIZE:] == compressed
    assert decode_frame(bytearray(frame))["payload"] == payload


def test_incompressible_body_remains_uncompressed():
    payload = {"data": bytes(range(128))}
    frame = encode_frame(0, 0, 64, payload)
    assert frame[6] == 0
    assert decode_frame(frame)["payload"] == payload


@pytest.mark.parametrize("body", [b"", b"\xc0", b"\x80"])
def test_empty_nil_and_empty_map_payloads(body):
    frame = struct.pack(">BBhhI", 10, 0, 1, 6, len(body)) + body
    assert decode_frame(frame)["payload"] == {}


@pytest.mark.parametrize("value", [2**64, -(2**63) - 1, 2**120 + 1])
def test_bigint_ext_type_one_round_trip(value):
    frame = encode_frame(0, 1, 64, {"id": value})
    body = frame[FRAME_HEADER_SIZE:]
    if frame[6]:
        body = lz4.block.decompress(body, uncompressed_size=len(body) * frame[6])
    encoded = msgpack.unpackb(body)["id"]
    assert isinstance(encoded, msgpack.ExtType) and encoded.code == 1
    assert decode_frame(frame)["payload"] == {"id": value}


def test_recursive_ext_and_map_keys_inside_lists():
    nested = msgpack.ExtType(1, msgpack.packb({
        42: msgpack.ExtType(1, msgpack.packb(123)),
        43: msgpack.ExtType(1, msgpack.packb("00123")),
    }))
    other = msgpack.ExtType(99, b"opaque")
    frame = encode_frame(0, 1, 6, {1: [{2: nested, 3: other}], "flag": True})
    assert decode_frame(frame)["payload"] == {
        "1": [{"2": {"42": 123, "43": "00123"}, "3": other}], "flag": True,
    }


@pytest.mark.parametrize("number", [-32768, 32767])
def test_signed_header_boundaries(number):
    packet = decode_frame(encode_frame(3, number, number, {}))
    assert (packet["seq"], packet["opcode"]) == (number, number)


@pytest.mark.parametrize(
    "key, value",
    [("proto", -1), ("cmd", 256), ("seq", 32768), ("seq", -32769),
     ("opcode", 32768), ("opcode", -32769)],
)
def test_invalid_header_fields(key, value):
    fields = {"cmd": 0, "seq": 0, "opcode": 1, "proto": 10, key: value}
    with pytest.raises(ValueError, match=key):
        encode_frame(**fields, payload={})


def test_proto_override_requires_matching_decoder():
    frame = encode_frame(1, 1, 6, {}, proto=11)
    with pytest.raises(ValueError, match="protocol"):
        decode_frame(frame)
    assert decode_frame(frame, expected_proto=11)["ver"] == 11
    assert decode_frame(frame, expected_proto=None)["ver"] == 11


@pytest.mark.parametrize("bad_frame", [
    b"short",
    encode_frame(1, 1, 6, {})[:-1],
    encode_frame(1, 1, 6, {}) + b"\x00",
    struct.pack(">BBhhI", 10, 0, 0, 6, 1) + b"\x90",  # non-map
    struct.pack(">BBhhI", 10, 0, 0, 6, 0x02000001) + b"\xff",  # corrupt LZ4
    encode_frame(1, 1, 6, {"bad": msgpack.ExtType(1, b"\xc1")}),
])
def test_malformed_frames_rejected(bad_frame):
    with pytest.raises(ValueError):
        decode_frame(bad_frame)
