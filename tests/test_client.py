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
