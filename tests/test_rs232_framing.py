"""MIB/RS232 framing (PIPG rev. G.0, printed pages 30-31)."""

import random
import struct

import pytest

from intellipy.Sockets.RS232 import (
    BOF,
    EOF,
    Deframer,
    _escape,
    encode_frame,
    fcs16,
)


def _raw_frame(data):
    """Frame raw bytes the way the guide's examples do: no FrameHdr."""
    body = bytes(data) + struct.pack("<H", fcs16(data))
    return bytes((BOF,)) + bytes(_escape(body)) + bytes((EOF,))


@pytest.mark.parametrize(
    "data, wire",
    [
        ("3a71", "c03a719b26c1"),
        # The FCS contains 0xC1, which has to be escaped.
        ("3a91", "c03a91957de1c1"),
    ],
)
def test_guide_examples(data, wire):
    assert _raw_frame(bytes.fromhex(data)) == bytes.fromhex(wire)


def test_escapes_every_special_byte():
    """Each special byte is escaped, wherever it falls in the frame.

    The previous implementation iterated over a range computed before it
    inserted escapes, so bytes near the end were left unescaped.
    """
    message = bytes([0x7D, 0x7D, 0x01, 0xC1, 0xC0, 0x7D])
    frame = encode_frame(message)
    inner = frame[1:-1]
    assert BOF not in inner and EOF not in inner
    assert Deframer().feed(frame) == [message]


def test_round_trip_random_payloads():
    rng = random.Random(0)
    deframer = Deframer()
    for _ in range(200):
        message = bytes(rng.choice((0xC0, 0xC1, 0x7D, rng.randrange(256)))
                        for _ in range(rng.randrange(1, 300)))
        assert deframer.feed(encode_frame(message)) == [message]
    assert deframer.errors == 0


def test_chunked_input_and_noise():
    messages = [b"\x0e\x01\x02", b"\xe1\x00\xc0\xc1\x7d", b"abc"]
    stream = b"\x55\xaa" + b"".join(encode_frame(m) + b"\x00" for m in messages)
    deframer = Deframer()
    out = []
    for i in range(len(stream)):
        out += deframer.feed(stream[i : i + 1])
    assert out == messages
    assert deframer.errors == 0


def test_bad_fcs_is_rejected():
    frame = bytearray(encode_frame(b"hello"))
    frame[6] ^= 0x01  # inside the message
    deframer = Deframer()
    assert deframer.feed(bytes(frame)) == []
    assert deframer.errors == 1
    assert "FCS" in deframer.last_error


def test_frame_abort():
    deframer = Deframer()
    aborted = encode_frame(b"hello")[:-1] + bytes((0x7D, EOF))
    assert deframer.feed(aborted + encode_frame(b"next")) == [b"next"]
    assert deframer.errors == 1


def test_unterminated_frame_is_dropped_on_next_bof():
    deframer = Deframer()
    truncated = encode_frame(b"lost")[:-1]
    assert deframer.feed(truncated + encode_frame(b"kept")) == [b"kept"]
    assert deframer.errors == 1


def test_unknown_protocol_is_ignored_not_an_error():
    body = struct.pack(">BBH", 0x22, 0x01, 3) + b"abc"
    body += struct.pack("<H", fcs16(body))
    frame = bytes((BOF,)) + bytes(_escape(body)) + bytes((EOF,))
    deframer = Deframer()
    assert deframer.feed(frame) == []
    assert deframer.ignored == 1
    assert deframer.errors == 0


def test_oversized_frame_is_rejected():
    deframer = Deframer()
    assert deframer.feed(bytes((BOF,)) + b"\x00" * 5000 + bytes((EOF,))) == []
    assert deframer.errors == 1


def test_length_mismatch_is_rejected():
    body = struct.pack(">BBH", 0x11, 0x01, 9) + b"abc"
    body += struct.pack("<H", fcs16(body))
    deframer = Deframer()
    assert deframer.feed(bytes((BOF,)) + bytes(_escape(body)) + bytes((EOF,))) == []
    assert deframer.errors == 1


class _FakeSerial:
    """Stands in for ``serial.Serial``: serves preset bytes, records writes."""

    def __init__(self, incoming=b""):
        self.incoming = bytearray(incoming)
        self.written = []
        self.is_open = True

    @property
    def in_waiting(self):
        return len(self.incoming)

    def read(self, size):
        chunk = bytes(self.incoming[:size])
        del self.incoming[:size]
        return chunk

    def write(self, data):
        self.written.append(bytes(data))

    def close(self):
        self.is_open = False


def _socket(incoming=b"", timeout=0.2):
    from intellipy.Sockets.RS232 import RS232

    sock = RS232.__new__(RS232)
    sock.timeout = timeout
    sock.deframer = Deframer()
    from collections import deque

    sock._pending = deque()
    sock._sent_at = deque(maxlen=4)
    sock.socket = _FakeSerial(incoming)
    return sock


def test_receive_returns_empty_on_silence():
    """A silent port times out instead of looping forever."""
    assert _socket(timeout=0.1).receive() == b""


def test_receive_yields_messages_one_by_one():
    sock = _socket(encode_frame(b"one") + b"\x00garbage" + encode_frame(b"two"))
    assert sock.receive() == b"one"
    assert sock.receive() == b"two"
    assert sock.receive() == b""


def test_send_frames_message():
    sock = _socket()
    sock.send(b"\x0d\xc0")
    assert Deframer().feed(sock.socket.written[0]) == [b"\x0d\xc0"]
