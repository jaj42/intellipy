"""IntellivueClient behaviour, driven through a fake socket.

Monitor messages are the real payloads in ``tests/data/enumeration_replies.hex``
(see ``conftest.load_payloads``); the client's outgoing messages are recorded
and decoded back to check what it sent.
"""

import pytest
from conftest import load_payloads

from intellipy.client import MAX_MTU, IntellivueClient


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
    from intellipy.IntellivueDataFiles.IntellivueData import IntellivueData

    client.codec = IntellivueData()
    client.socket = FakeSocket(incoming)
    client.associated = False
    client.keep_alive_time = 0.0
    client.initial_time = None
    client.relative_initial_time = 0
    client.granted_poll_options = set()
    client._wave_info = {}
    client._numeric_labels = {}
    client._enum_labels = {}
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
