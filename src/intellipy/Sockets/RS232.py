"""
Copyright (c) 2015-2016, Uday Agrawal, Adewole Oyalowo, Asaad Lab under MIT License. See full license and associated
project at < https://bitbucket.org/asaadneurolab/pymind/ > .

author: uagrawal, 4/21/16

MIB/RS232 transport, "Fixed Baudrate Protocol" (Data Export Interface
Programming Guide rev. G.0, printed pages 30-31).

A frame on the wire is::

    BOF | protocol_id | msg_type | length (u16 BE) | message | FCS (u16 LE) | EOF

``length`` counts the message only, before transparency. The FCS is the
CRC-CCITT of IrLAP/PPP (reflected polynomial 0x8408, initial 0xFFFF, ones'
complement), computed over the header and the message and sent low byte first.
Transparency applies to everything between BOF and EOF, FCS included: each
``0xC0``, ``0xC1`` or ``0x7D`` becomes ``0x7D`` followed by the byte XOR
``0x20``. An escape byte directly followed by EOF aborts the frame.

The framing is split out of the socket (:func:`encode_frame`, :class:`Deframer`)
so it can be tested without a serial port.
"""

import struct
import time
from collections import deque

from intellipy.Sockets import Socket

BOF = 0xC0
EOF = 0xC1
ESCAPE = 0x7D
ESCAPE_XOR = 0x20
_ESCAPED = (BOF, EOF, ESCAPE)

#: FrameHdr.protocol_id for Data Export.
PROTOCOL_DATA_EXPORT = 0x11
#: FrameHdr.msg_type for association control and Data Export commands.
MSG_TYPE_DATA_EXPORT = 0x01

#: Largest MTU negotiable on MIB/RS232 (p. 71); 1364 on the LAN.
MAX_MTU = 1000

#: Past this many unescaped bytes we are reading noise, not a frame (an EOF
#: was probably lost).
MAX_FRAME_SIZE = 4096

#: The monitor processes at most 4 frames per 128 ms and silently ignores the
#: rest (p. 30). Sends are throttled to 4 frames per window, with the window
#: widened for margin.
FRAMES_PER_WINDOW = 4
WINDOW_SECONDS = 0.160


def fcs16(data):
    """Frame check sequence of `data`, as it goes on the wire.

    Parameters
    ----------
    data: bytes
        Frame header and message.

    Returns
    -------
    int
        The complemented CRC, to be packed little-endian.

    """
    fcs = 0xFFFF
    for byte in data:
        fcs ^= byte
        for _ in range(8):
            fcs = (fcs >> 1) ^ 0x8408 if fcs & 1 else fcs >> 1
    return fcs ^ 0xFFFF


def _escape(data):
    """Apply transparency to `data`."""
    out = bytearray()
    for byte in data:
        if byte in _ESCAPED:
            out += bytes((ESCAPE, byte ^ ESCAPE_XOR))
        else:
            out.append(byte)
    return out


def encode_frame(message):
    """Wrap a Data Export message in a serial frame.

    Parameters
    ----------
    message: bytes
        The message, as produced by the codec.

    Returns
    -------
    bytes
        The frame, BOF and EOF included, ready to write to the port.

    """
    body = struct.pack(">BBH", PROTOCOL_DATA_EXPORT, MSG_TYPE_DATA_EXPORT, len(message))
    body += bytes(message)
    body += struct.pack("<H", fcs16(body))
    return bytes((BOF,)) + bytes(_escape(body)) + bytes((EOF,))


class Deframer:
    """Turn a serial byte stream into Data Export messages.

    Feed it bytes as they arrive, in chunks of any size; it returns the
    complete, verified messages they finish. A damaged frame is never returned:
    it is counted in :attr:`errors` and dropped. An intact frame of another
    protocol or message type is counted in :attr:`ignored` and dropped too
    (p. 31: unknown frames are to be ignored).

    Attributes
    ----------
    frames: int
        Messages delivered.

    errors: int
        Frames rejected: bad FCS, wrong length, aborted, oversized, or cut
        short by a new BOF.

    ignored: int
        Intact frames whose protocol_id or msg_type is not Data Export.

    last_error: str
        Why the most recent frame was rejected.

    """

    def __init__(self):
        self._buffer = bytearray()
        self._in_frame = False
        self._escaped = False
        self.frames = 0
        self.errors = 0
        self.ignored = 0
        self.last_error = ""

    def _reject(self, reason):
        self.errors += 1
        self.last_error = reason

    def feed(self, data):
        """Consume `data`; return the list of messages it completed."""
        messages = []
        for byte in data:
            if byte == BOF:
                if self._in_frame and self._buffer:
                    self._reject("new frame before the end of the previous one")
                self._buffer.clear()
                self._in_frame, self._escaped = True, False
            elif not self._in_frame:
                continue  # noise between frames
            elif byte == EOF:
                self._in_frame = False
                if self._escaped:
                    self._reject("frame aborted by the sender")
                else:
                    message = self._check(bytes(self._buffer))
                    if message is not None:
                        self.frames += 1
                        messages.append(message)
                self._buffer.clear()
                self._escaped = False
            elif byte == ESCAPE:
                self._escaped = True
            else:
                self._buffer.append(byte ^ ESCAPE_XOR if self._escaped else byte)
                self._escaped = False
                if len(self._buffer) > MAX_FRAME_SIZE:
                    self._reject(f"frame longer than {MAX_FRAME_SIZE} bytes")
                    self._buffer.clear()
                    self._in_frame = False
        return messages

    def _check(self, body):
        """Verify an unescaped frame body; return its message or None."""
        if len(body) < 6:
            self._reject(f"frame too short ({len(body)} bytes)")
            return None

        received = struct.unpack_from("<H", body, len(body) - 2)[0]
        computed = fcs16(body[:-2])
        if received != computed:
            self._reject(f"bad FCS (received 0x{received:04X}, computed 0x{computed:04X})")
            return None

        protocol_id, msg_type, length = struct.unpack_from(">BBH", body, 0)
        message = body[4:-2]
        if protocol_id != PROTOCOL_DATA_EXPORT or msg_type != MSG_TYPE_DATA_EXPORT:
            self.ignored += 1
            return None
        if length != len(message):
            self._reject(f"length field says {length}, frame holds {len(message)}")
            return None
        return message


class RS232(Socket.Socket):
    """Methods to engage in RS232 connection with monitor

    The port is set to 8N1 without flow control (p. 30). The monitor must be
    configured for a fixed baud rate ("Fix 115200" or "Fix 19200"); AutoSpeed
    is not supported.

    Parameters
    ----------
    device: str
        Serial device name

    timeout: float
        Seconds `receive` waits for a complete message before returning ``b""``.

    baudrate: int
        115200 or 19200, matching the monitor's setting.

    """

    def __init__(self, device, timeout=5, baudrate=115200):
        super().__init__()
        import serial

        self.timeout = timeout
        self.deframer = Deframer()
        self._pending = deque()
        self._sent_at = deque(maxlen=FRAMES_PER_WINDOW)

        self.socket = serial.Serial(
            port=device,
            baudrate=baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
        )

    def bind(self):
        """Binds port to given address (not used in serial)"""
        pass

    def set_timeout(self, timeout):
        """Bound how long `receive` waits for a message.

        Parameters
        ----------
        timeout: float or None
            Seconds to wait, or None to wait indefinitely.

        """
        self.timeout = timeout

    def send(self, message):
        """Frame `message` and write it, throttled to the monitor's rate limit."""
        if len(self._sent_at) == FRAMES_PER_WINDOW:
            wait = self._sent_at[0] + WINDOW_SECONDS - time.monotonic()
            if wait > 0:
                time.sleep(wait)
        self._sent_at.append(time.monotonic())
        self.socket.write(encode_frame(message))

    def receive(self):
        """Return the next verified message, or ``b""`` if none arrives in time.

        Returns
        -------
        bytes
            One Data Export message, without framing.

        """
        deadline = None if self.timeout is None else time.monotonic() + self.timeout
        while not self._pending:
            if deadline is not None and time.monotonic() >= deadline:
                return b""
            chunk = self.socket.read(max(1, self.socket.in_waiting))
            if chunk:
                self._pending.extend(self.deframer.feed(chunk))
        return self._pending.popleft()

    def close(self):
        """Closes the serial port. Safe to call more than once."""
        port = getattr(self, "socket", None)
        if port is not None and port.is_open:
            port.close()

    def __del__(self):
        """Deletes socket"""
        self.close()


if __name__ == "__main__":
    pass
