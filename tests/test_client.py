"""IntellivueClient behaviour, driven through a fake socket.

Monitor messages are the real payloads in ``tests/data/enumeration_replies.hex``
(see ``conftest.load_payloads``); the client's outgoing messages are recorded
and decoded back to check what it sent.
"""

from functools import lru_cache

import pytest
from conftest import load_payloads

from intellipy.client import MAX_MTU, IntellivueClient
from intellipy.IntellivueDataFiles.IntellivueData import IntellivueData


@lru_cache(maxsize=None)
def shared_codec():
    """One codec for the module: building one re-reads the nomenclature."""
    return IntellivueData()


class FakeSocket:
    """Serves queued messages to the client and records what it sends."""

    def __init__(self, incoming=()):
        self.incoming = list(incoming)
        self.sent = []
        self.closed = False

    def bind(self):
        pass

    def send(self, message):
        self.sent.append(bytes(message))

    def receive(self):
        if self.incoming:
            return self.incoming.pop(0)
        raise TimeoutError

    def close(self):
        self.closed = True


@pytest.fixture
def replies():
    return load_payloads("enumeration_replies.hex")


def make_client(incoming=(), transport="udp"):
    client = IntellivueClient.__new__(IntellivueClient)
    client.transport = transport
    client.timeout = 0.2
    client.request_enumerations = True
    client.codec = shared_codec()
    client.socket = FakeSocket(incoming)
    client.associated = False
    client.keep_alive_time = 0.0
    client.initial_time = None
    client.relative_initial_time = 0
    client.granted_poll_options = set()
    client.monitor = None
    client.rejected_waves = []
    client._reset_decoder_state()
    return client


def sent_types(client):
    return [client.codec.getMessageType(m) for m in client.socket.sent]


def acknowledgement(client, create_event):
    """The exact confirmation the client owes for `create_event`.

    Compared byte for byte, because ``getMessageType`` classifies a create
    event and its confirmation alike.
    """
    _, parameters = client.codec.readData(create_event)
    return bytes(client.codec.writeData("MDSCreateEventResult", parameters))


@pytest.mark.parametrize("transport", ["udp", "rs232"])
def test_association_request_uses_transport_mtu(transport):
    """MTU stays within the guide's limit: 1364 on LAN, 1000 on RS232 (p. 71)."""
    client = make_client(transport=transport)
    # Only the request matters here: skip discovery and the reply handshake.
    client._await_connect_indication = lambda: None
    client._complete_association = lambda: None
    client.associate()
    request = client.socket.sent[0]
    assert client.codec.getMessageType(request) == "AssociationRequest"
    mtu = MAX_MTU[transport].to_bytes(4, "big")
    assert request.count(mtu) == 2


def test_create_event_during_stream_is_acknowledged(replies):
    """A repeated MDS create event mid-stream gets confirmed, not ignored."""
    create_event = replies[0]
    client = make_client([create_event] + replies[1:3])
    list(client.stream(duration=0.3))
    assert acknowledgement(client, create_event) in client.socket.sent


def test_create_event_while_closing_is_acknowledged(replies):
    client = make_client([replies[0]])
    client.associated = True
    client.close()
    assert sent_types(client)[0] == "ReleaseRequest"
    assert acknowledgement(client, replies[0]) in client.socket.sent


def decode_all(client, payloads):
    samples = []
    for payload in payloads:
        samples += client._decode_poll_reply(client.codec.readData(payload))
    return samples


# -- measurement state ------------------------------------------------------


def test_demo_data_is_not_valid(replies):
    """The capture is from a monitor in demo mode: DEMO_DATA (0x0400) is set.

    The codec renders a lone flag by name and any other combination as an
    int; both come out as the same bit field.
    """
    client = make_client()
    numerics = [s for s in decode_all(client, replies[1:]) if s["kind"] == "numeric"]
    assert numerics
    states = {s["measurement_state"] for s in numerics}
    assert states == {0x0400, 0x0401}
    assert not any(s["valid"] for s in numerics)


def test_valid_measurement_state():
    client = make_client()
    sample = client._numeric_sample(
        "HR", 1, 0.0, {"FLOATType": 60, "MeasurementState": 0x0080}
    )
    assert sample["valid"] and sample["measurement_state"] == 0x0080


def test_nan_numeric_is_not_valid():
    client = make_client()
    sample = client._numeric_sample(
        "HR", 1, 0.0, {"FLOATType": "Not a number", "MeasurementState": 0}
    )
    assert not sample["valid"]


# -- lost poll results -------------------------------------------------------


def test_gaps_in_the_capture_are_reported(replies):
    """The fixture is a minimised capture: wave results 5, 9 and 13 remain."""
    client = make_client()
    gaps = [s for s in decode_all(client, replies[1:]) if s["kind"] == "gap"]
    assert [(g["expected"], g["received"], g["lost"]) for g in gaps] == [
        (6, 9, 3),
        (10, 13, 3),
    ]
    assert {g["label"] for g in gaps} == {"NOM_MOC_VMO_METRIC_SA_RT"}


@pytest.mark.parametrize(
    "sequence, lost",
    [
        ([0, 1, 2, 3], []),
        ([0, 1, 1, 1, 2], []),  # linked results share a number
        ([0, 1, 4], [2]),
        ([7, 8, 0, 1], []),  # restart, not a loss
        ([0xFFFE, 0xFFFF, 0, 1], []),
        ([0xFFFE, 1], [2]),  # across the wrap
    ],
)
def test_sequence_tracking(sequence, lost):
    client = make_client()
    gaps = [client._check_sequence("CLASS", n, 0.0) for n in sequence]
    assert [g["lost"] for g in gaps if g] == lost


# -- wave sample markers ---------------------------------------------------------

#: Static context of the capture's "ECG Lead MCL" (handle 686): 14 significant
#: bits, SA_EXT_VAL_RANGE set, and these marker masks.
ECG_INFO = {
    "extended_range": True,
    "value_mask": 0x3FFF,
    "fixed_values": {"saturation": 0x8008, "defib": 0x4001, "pacer": 0x8004},
}


def test_capture_static_context_is_remembered(replies):
    client = make_client()
    decode_all(client, replies[1:])
    info = client._wave_info[686]
    for key, value in ECG_INFO.items():
        assert info[key] == value


def test_markers_are_split_from_values():
    client = make_client()
    values, markers = client._split_samples(
        ECG_INFO, [0x1FF5, 0x8004 | 0x0123, 0x800C, 0x4001, 0x0008]
    )
    assert values == [0x1FF5, 0x0127, 0x000C, 0x0001, 0x0008]
    assert markers == [(), ("pacer",), ("saturation", "pacer"), ("defib",), ()]


def test_no_masking_without_extended_range():
    client = make_client()
    info = {"extended_range": False, "value_mask": 0x0FFF}
    values, markers = client._split_samples(info, [0x1234])
    assert values == [0x1234] and markers == [()]


# -- monitor identity ---------------------------------------------------------


def test_monitor_identity_from_create_event(replies):
    from intellipy.client import _parse_monitor_identity

    client = make_client()
    event, _ = client.codec.readData(replies[0])
    attributes = event["MDSCreateInfo"]["MDSAttributeList"]["AttributeList"]["AVAType"]
    client.monitor = _parse_monitor_identity(client.codec, attributes)

    assert client.monitor == {
        "bed_label": "LeTemple_1",
        "system_id": "00:09:fb:70:d8:0b",
        "manufacturer": "Philips",
        "model": "M8000",
        "operating_mode": 0x2000,
        "application_area": "AREA_OPERATING_ROOM",
    }
    assert client.demo_mode is True


def test_demo_mode_unknown_before_association():
    assert make_client().demo_mode is None


def test_demo_mode_off():
    client = make_client()
    client.monitor = {"operating_mode": 0x0080}
    assert client.demo_mode is False


# -- wave priority list ------------------------------------------------------


def priority_list_reply(codec, wave_codes, numeric_codes=(), command=0x0003):
    """A Get (or, with command 5, Set) Priority List result (PIPG p. 63-64)."""
    import struct

    def text_id_list(codes):
        body = b"".join(codes)
        return struct.pack(">HH", len(codes), len(body)) + body

    def attribute(name, value):
        return codec.DataKeys["OIDType"][name] + struct.pack(">H", len(value)) + value

    attributes = attribute(
        "NOM_ATTR_POLL_RTSA_PRIO_LIST", text_id_list(list(wave_codes))
    ) + attribute("NOM_ATTR_POLL_NU_PRIO_LIST", text_id_list(list(numeric_codes)))
    attribute_list = struct.pack(">HH", 2, len(attributes)) + attributes
    get_result = struct.pack(">HHH", 0x0021, 0, 0) + attribute_list
    rors = struct.pack(">HHH", 1, command, len(get_result)) + get_result
    return b"\xe1\x00\x00\x02" + struct.pack(">HH", 0x0002, len(rors)) + rors


PLETH = b"\x00\x02\x4b\xb4"
ABP = b"\x00\x02\x4a\x14"
HR = b"\x00\x02\x41\x82"


def set_result(codec, wave_codes):
    return priority_list_reply(codec, wave_codes, command=0x0005)


def test_rejected_waves_are_reported():
    client = make_client()
    # The Get reply names only Pleth as a wave, and ABP as a *numeric*, which
    # must not count as accepted.
    client.socket.incoming = [
        set_result(client.codec, [PLETH, ABP]),
        priority_list_reply(client.codec, [PLETH], [ABP, HR]),
    ]
    with pytest.warns(UserWarning, match="did not accept 1 of 2"):
        client.set_wave_priority([PLETH, ABP])
    assert client.rejected_waves == [ABP]


def test_accepted_waves_raise_no_warning(recwarn):
    client = make_client()
    client.socket.incoming = [
        set_result(client.codec, [PLETH, ABP]),
        priority_list_reply(client.codec, [PLETH, ABP]),
    ]
    client.set_wave_priority([int.from_bytes(PLETH, "big"), ABP])
    assert client.rejected_waves == []
    assert not [w for w in recwarn if "accept" in str(w.message)]


def test_no_verification_when_disabled():
    client = make_client()
    client.socket.incoming = [set_result(client.codec, [PLETH])]
    assert client.set_wave_priority([PLETH], verify=False) is not None
    assert len(client.socket.sent) == 1  # no Get request


# -- keep-alive and extended poll renewal ---------------------------------------


@pytest.mark.parametrize(
    "period, timeout",
    [(0.039, 10.0), (3.29, 10.0), (3.3, 9.9), (10.0, 30.0), (43.0, 129.0), (60.0, 130.0)],
)
def test_association_timeout_table(period, timeout):
    from intellipy.client import association_timeout

    assert association_timeout(period) == pytest.approx(timeout)


class FakeClock:
    """Stands in for the ``time`` module: each reading advances by `step`."""

    def __init__(self, step):
        self.now = 0.0
        self.step = step

    def monotonic(self):
        self.now += self.step
        return self.now


def extended_poll_periods(client):
    """The active_period, in seconds, of every extended poll request sent."""
    from intellipy.client import TICKS_PER_SECOND

    periods = []
    for message in client.socket.sent:
        if b"\xf1\x3b" in message:  # NOM_ACT_POLL_MDIB_DATA_EXT
            ticks = int.from_bytes(message[-4:], "big")
            periods.append(ticks / TICKS_PER_SECOND)
    return periods


def test_polls_are_renewed_before_expiry(monkeypatch):
    import intellipy.client as module

    monkeypatch.setattr(module, "time", FakeClock(0.01))
    monkeypatch.setattr(module, "EXTENDED_POLL_PERIOD", 0.3)
    monkeypatch.setattr(module, "EXTENDED_POLL_RENEWAL", 0.1)

    client = make_client()
    list(client.stream(duration=1.0, classes=["NOM_MOC_VMO_METRIC_NU"]))
    periods = extended_poll_periods(client)

    assert len(periods) == 5
    assert periods[:4] == pytest.approx([0.3] * 4)
    # The last renewal asks only for what is left of the stream.
    assert periods[-1] < 0.3


def test_short_stream_is_not_renewed(monkeypatch):
    import intellipy.client as module

    monkeypatch.setattr(module, "time", FakeClock(0.01))
    client = make_client()
    list(client.stream(duration=0.5, classes=["NOM_MOC_VMO_METRIC_NU"]))
    assert extended_poll_periods(client) == pytest.approx([0.5])


def test_keep_alives_at_a_third_of_the_timeout(monkeypatch, replies):
    import intellipy.client as module

    monkeypatch.setattr(module, "time", FakeClock(0.1))
    client = make_client(replies[1:2] * 1000)  # the monitor sends all the time
    client.keep_alive_time = 10.0
    list(client.stream(duration=20.0, classes=["NOM_MOC_VMO_METRIC_NU"]))
    keep_alives = [m for m in client.socket.sent if b"\x0c\x16" in m]
    assert len(keep_alives) == 5  # every ~3.4 s over 20 s


def test_a_slow_consumer_does_not_end_the_stream(monkeypatch, replies):
    """Messages wait in the socket meanwhile: the monitor isn't silent."""
    import intellipy.client as module

    clock = FakeClock(0.01)
    monkeypatch.setattr(module, "time", clock)
    client = make_client(replies[1:])
    client.keep_alive_time = 10.0
    handled = 0
    with pytest.warns(UserWarning, match="nothing received"):  # at the end
        for _ in client.stream():
            handled += 1
            clock.now += 20.0
    assert client.socket.incoming == []
    assert handled > 1


def test_a_long_timeout_does_not_delay_keep_alives(monkeypatch):
    """A read which blocks for the whole timeout still leaves time for them."""
    import intellipy.client as module

    clock = FakeClock(0.0)
    monkeypatch.setattr(module, "time", clock)

    class BlockingSocket(FakeSocket):
        timeout = 60.0

        def set_timeout(self, timeout):
            self.timeout = timeout

        def receive(self):
            clock.now += self.timeout + 0.01
            raise TimeoutError

    client = make_client()
    client.socket = BlockingSocket()
    client.timeout = 60.0
    client.keep_alive_time = 9.0
    with pytest.warns(UserWarning, match="nothing received"):
        list(client.stream())
    assert len([m for m in client.socket.sent if b"\x0c\x16" in m]) >= 2
    assert client.socket.timeout == 60.0  # as before


def connect_indication():
    """Enough of a connect indication to be recognised as one."""
    return b"\x00\x00\x01\x00" + bytes(100)


@pytest.mark.parametrize("incoming", [[], [connect_indication()] * 1000])
def test_stream_ends_when_the_monitor_is_gone(monkeypatch, incoming):
    """Silence ends it, and so does a monitor which only announces itself."""
    import intellipy.client as module

    clock = FakeClock(0.1)
    monkeypatch.setattr(module, "time", clock)
    client = make_client(incoming)
    client.keep_alive_time = 10.0
    with pytest.warns(UserWarning, match="nothing received"):
        list(client.stream())
    assert 10.0 < clock.now < 11.0
    assert any(b"\x0c\x16" in m for m in client.socket.sent)  # it was asked first


# -- UDP socket ----------------------------------------------------------------


def test_udp_drops_datagrams_from_other_hosts():
    import socket

    from intellipy.Sockets.UDP import UDP

    receiver = UDP(portAddress="127.0.0.1", portNumber=0, timeout=1.0)
    receiver.socket.bind(("127.0.0.1", 0))
    port = receiver.socket.getsockname()[1]

    other = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        other.bind(("127.0.0.2", 0))
    except OSError:
        pytest.skip("no second loopback address to send from")
    monitor = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        other.sendto(b"stray", ("127.0.0.1", port))
        monitor.sendto(b"data", ("127.0.0.1", port))
        assert receiver.receive() == b"data"
        assert receiver.dropped == 1
    finally:
        other.close()
        monitor.close()
        receiver.close()


def test_udp_accepts_anyone_before_the_monitor_is_known():
    import socket

    from intellipy.Sockets.UDP import UDP

    receiver = UDP(portAddress="0.0.0.0", portNumber=0, timeout=1.0)
    receiver.socket.bind(("127.0.0.1", 0))
    port = receiver.socket.getsockname()[1]
    sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sender.sendto(b"hello", ("127.0.0.1", port))
        assert receiver.receive() == b"hello"
    finally:
        sender.close()
        receiver.close()


def test_unsupported_absolute_time_decodes_as_none(replies):
    """Poll results fill AbsoluteTime with 0xff (PIPG p. 62), not a date."""
    from intellipy.enumerate import _find

    client = make_client()
    reply = _find(client.codec.readData(replies[1]), "PollMdibDataReplyExt")
    assert set(reply["AbsoluteTime"].values()) == {None}

    event, _ = client.codec.readData(replies[0])
    clock = event["MDSCreateInfo"]["MDSAttributeList"]["AttributeList"]["AVAType"][
        "NOM_ATTR_TIME_ABS"
    ]["AttributeValue"]["AbsoluteTime"]
    assert (clock["century"], clock["year"], clock["month"], clock["day"]) == (20, 17, 11, 4)
