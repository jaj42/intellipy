"""A saver-free live client for the IntelliVue Data Export protocol.

:class:`IntellivueClient` drives one monitor session end to end::

    with IntellivueClient("udp") as client:
        client.associate()
        signals = client.enumerate()
        client.set_wave_priority([s for s in signals if s.kind == "wave"])
        for sample in client.stream(duration=60):
            print(sample)

It replaces the older :mod:`~intellipy.ConnectToIntellivueUDP` /
:mod:`~intellipy.ConnectToIntellivueRS232` drivers, which hard-wired a
``SaveProtocol`` and a collection thread. Here the transport is chosen at
construction, decoding is delegated unchanged to
:class:`~intellipy.IntellivueDataFiles.IntellivueData.IntellivueData`, and
:meth:`IntellivueClient.stream` simply *yields* decoded samples, leaving
threading and storage to the caller.

Samples are plain dicts, using the schema the queue-based consumers of the
original project already expect:

=============== =============================================================
kind            keys
=============== =============================================================
``numeric``     ``kind``, ``label``, ``handle``, ``time``, ``value``, ``unit``,
                ``measurement_state``, ``valid``
``wave``        ``kind``, ``label``, ``object_label``, ``handle``, ``time``
                (list), ``wave`` (list), ``unit``, ``sampling_rate``,
                ``measurement_state``, ``valid``, ``markers`` (list)
``alarm``       ``kind``, ``label``, ``handle``, ``time``, ``code``,
                ``source``, ``alarm_type``, ``state``, ``text``
``enumeration`` ``kind``, ``label``, ``handle``, ``time``, ``state``,
                ``physio_id``, ``value``, ``unit``, ``measurement_state``,
                ``valid``
``gap``         ``kind``, ``label`` (the polled object class), ``time``,
                ``expected``, ``received``, ``lost``
=============== =============================================================

Times are seconds elapsed since the association's relative time origin.

``measurement_state`` is the ``MeasurementState`` bit field as an int.
``valid`` is true only when none of its high-byte bits is set (PIPG p. 87),
so values flagged INVALID, QUESTIONABLE, UNAVAILABLE, CALIBRATION_ONGOING,
TEST_DATA or DEMO_DATA are not valid; a numeric that is NaN is not valid either.

``markers`` holds, for each wave sample, a tuple naming the conditions the
monitor flagged on it: ``"invalid"``, ``"pacer"``, ``"defib"``,
``"saturation"``, ``"qrs"``. Most are empty. The marker bits are masked off
the sample before it is scaled.

A ``gap`` sample reports poll results lost in transit, detected from their
sequence numbers; ``lost`` results are missing before the one received.

Only the UDP path can be verified against the reference capture; the RS232
path mirrors it structurally but is untested here (see the docs).
"""

import time
import warnings

from intellipy.IntellivueDataFiles.IntellivueData import IntellivueData
from intellipy.enumerate import (
    CLASS_POLLS,
    Signal,
    _attribute_value,
    _find,
    _iter_observations,
    collect_enumeration,
)

__all__ = ["IntellivueClient", "AssociationError"]

#: The monitor expresses every duration in 1/8000 s ticks.
TICKS_PER_SECOND = 8000

#: Poll replies carrying streamed observations.
POLL_REPLY_TYPES = ("MDSExtendedPollActionResult", "LinkedMDSExtendedPollActionResult")

#: Replies to a single (non-extended) poll, as used for patient demographics.
SINGLE_POLL_REPLY_TYPES = (
    "MDSSinglePollActionResult",
    "LinkedMDSSinglePollActionResult",
)

#: Extended-poll template per object class, in the order `stream` sends them.
STREAM_POLLS = (
    ("NOM_MOC_VMO_METRIC_NU", "MDSExtendedPollActionNUMERIC"),
    ("NOM_MOC_VMO_METRIC_SA_RT", "MDSExtendedPollActionWAVE"),
    ("NOM_MOC_VMO_AL_MON", "MDSExtendedPollActionALARM"),
    ("NOM_MOC_VMO_METRIC_ENUM", "MDSExtendedPollActionENUM"),
)

#: Poll profile extension options requested at association time. The monitor
#: only serves enumeration objects when ``POLL_EXT_ENUM`` is among them.
POLL_PROFILE_WITH_ENUM = "POLL1SECANDWAVEANDENUMANDLISTANDDYN"
POLL_PROFILE_WITHOUT_ENUM = "POLL1SECANDWAVEANDLISTANDDYN"

#: A measurement is valid only if no bit of its state's high byte is set
#: (INVALID, QUESTIONABLE, UNAVAILABLE, CALIBRATION_ONGOING, TEST_DATA,
#: DEMO_DATA). PIPG p. 87.
MEASUREMENT_STATE_INVALID_BITS = 0xFF00

#: ``SaFlags`` bit: samples carry marker bits above their significant bits,
#: which must be masked off before scaling (PIPG p. 83).
SA_EXT_VAL_RANGE = 0x1000

#: ``SaFixedValId`` names, as decoded, and the marker names reported per sample.
WAVE_MARKERS = {
    "SA_FIX_INVALID_MASK": "invalid",
    "SA_FIX_PACER_MASK": "pacer",
    "SA_FIX_DEFIB_MARKER_MASK": "defib",
    "SA_FIX_SATURATION": "saturation",
    "SA_FIX_QRS_MASK": "qrs",
}

#: Poll results carry a 16-bit ``sequence_no`` (PIPG p. 62).
SEQUENCE_MODULUS = 0x10000

#: ``OperatingMode`` bit set while the monitor runs in demonstration mode,
#: generating synthetic signals (PIPG p. 96).
OPERATING_MODE_DEMO = 0x2000

#: Largest MTU negotiable per transport (PIPG p. 71).
MAX_MTU = {"udp": 1364, "rs232": 1000}

#: Keep-alives go out at this fraction of the association timeout, so that
#: one can be lost without the monitor dropping the association.
KEEP_ALIVE_FRACTION = 1 / 3

#: Seconds of periodic results requested per extended poll. RelativeTime is a
#: 32-bit count of 1/8000 s, so a request cannot exceed about 149 hours; an
#: open-ended stream renews its polls instead (PIPG p. 60).
EXTENDED_POLL_PERIOD = 24 * 60 * 60

#: Seconds before an extended poll expires that it is renewed.
EXTENDED_POLL_RENEWAL = 60.0


def association_timeout(min_poll_period):
    """Silence, in seconds, after which the monitor aborts the association.

    It follows from the negotiated ``min_poll_period`` (PIPG p. 70): 10 s below
    3.3 s, three periods up to 43 s, and 130 s beyond.

    Parameters
    ----------
    min_poll_period: float
        Negotiated minimum poll period, in seconds.

    Returns
    -------
    float
    """
    if min_poll_period < 3.3:
        return 10.0
    if min_poll_period <= 43.0:
        return 3.0 * min_poll_period
    return 130.0


class AssociationError(RuntimeError):
    """Raised when the association handshake cannot be completed."""


def _is_leaf(value):
    """True for the dict entries that are real children, not `count`/`length`."""
    return isinstance(value, dict)


def _flag_bits(codec, key, value):
    """A 16-bit flag field as an int, however the codec rendered it.

    The codec names a value that matches exactly one known flag (``"DEMO_DATA"``)
    and leaves any other combination as a plain int.
    """
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        raw = codec.DataKeys.get(key, {}).get(value)
        if isinstance(raw, bytes):
            return int.from_bytes(raw, "big")
    return 0


def _measurement_state(codec, value):
    """``(bits, valid)`` for a decoded ``MeasurementState``."""
    bits = _flag_bits(codec, "MeasurementState", value)
    return bits, not bits & MEASUREMENT_STATE_INVALID_BITS


def _is_number(value):
    """False for the codec's string stand-ins for NaN, infinities and NRes."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _fixed_values(spec):
    """``{marker name: value}`` from a decoded ``SaFixedValSpec16``."""
    markers = {}
    for entry in spec.values():
        if not _is_leaf(entry):
            continue
        entry = entry.get("SaFixedValSpecEntry16", {})
        name = WAVE_MARKERS.get(entry.get("SaFixedValId"))
        value = entry.get("sa_fixed_val")
        if name and isinstance(value, int):
            markers[name] = value
    return markers


def _scale_factors(scale_range_spec):
    """Linear conversion ``y = a * x + b`` from a ``ScaleRangeSpec16``.

    Waveform samples arrive as scaled integers; this recovers the physiological
    value. Monitors that report an unset (string) bound get the identity.

    Parameters
    ----------
    scale_range_spec: dict
        ``NOM_ATTR_SCALE_SPECN_I16`` attribute value.

    Returns
    -------
    (a, b): tuple of float

    """
    upper = scale_range_spec["upper_absolute_value"]["FLOATType"]
    lower = scale_range_spec["lower_absolute_value"]["FLOATType"]
    if isinstance(upper, str) or isinstance(lower, str):
        return 1.0, 0.0

    x_range = (
        scale_range_spec["upper_scaled_value"] - scale_range_spec["lower_scaled_value"]
    )
    if not x_range:
        return 1.0, 0.0

    a = (upper - lower) / x_range
    b = lower - a * scale_range_spec["lower_scaled_value"]
    return a, b


#: ``PollProfileExtOptions`` bit values, per the Data Export spec.
POLL_PROFILE_EXT_BITS = {
    "POLL_EXT_PERIOD_NU_1SEC": 0x80000000,
    "POLL_EXT_PERIOD_NU_AVG_12SEC": 0x40000000,
    "POLL_EXT_PERIOD_NU_AVG_60SEC": 0x20000000,
    "POLL_EXT_PERIOD_NU_AVG_300SEC": 0x10000000,
    "POLL_EXT_PERIOD_RTSA": 0x08000000,
    "POLL_EXT_ENUM": 0x04000000,
    "POLL_EXT_NU_PRIO_LIST": 0x02000000,
    "POLL_EXT_DYN_MODALITIES": 0x01000000,
}


def _granted_poll_options(poll_profile_support):
    """Names of the poll profile extension options the monitor accepted.

    The monitor echoes a bit field, not the combination that was asked for, so
    the request and the grant have to be compared bit by bit. A monitor that
    offers no extension package at all grants nothing.

    Parameters
    ----------
    poll_profile_support: dict
        The ``PollProfileSupport`` value from the association response.

    Returns
    -------
    set of str

    """
    packages = poll_profile_support.get(
        "PollProfileSupport_optional_packages", {}
    ).get("AttributeList", {})
    extension = _attribute_value(packages, "NOM_ATTR_POLL_PROFILE_EXT").get(
        "PollProfileExt", {}
    )
    if not isinstance(extension, dict):
        return set()

    options = extension.get("PollProfileExtOptions", 0)
    if not isinstance(options, int):
        return set()

    return {name for name, bit in POLL_PROFILE_EXT_BITS.items() if options & bit}


def _wave_label(label):
    """Normalise one entry of a priority list to what the codec should send.

    A :class:`~intellipy.enumerate.Signal` is reduced to its raw label code;
    codes and names are passed through for the codec to handle.
    """
    code = getattr(label, "label_code", None)
    if code is not None:
        return code

    if isinstance(label, Signal):
        raise ValueError(
            f"{label!r} has no label code -- the monitor did not name this "
            "object, so it cannot be put on the priority list"
        )
    return label


def _label_code(codec, label):
    """The 4-byte TextId code for a priority list entry, or None if unknown."""
    label = _wave_label(label)
    if isinstance(label, (bytes, bytearray)):
        return bytes(label)
    if isinstance(label, int):
        return label.to_bytes(4, "big")
    code = codec.DataKeys["TextId"].get(label)
    return code if isinstance(code, bytes) else None


def _text_id_codes(decoded):
    """Every raw ``TextId_code`` in a decoded message, in order."""
    codes = []
    if isinstance(decoded, dict):
        if isinstance(decoded.get("TextId_code"), bytes):
            codes.append(decoded["TextId_code"])
        for value in decoded.values():
            codes += _text_id_codes(value)
    elif isinstance(decoded, (list, tuple)):
        for value in decoded:
            codes += _text_id_codes(value)
    return codes


def _demog_string(attributes, name):
    """A demographics String attribute, or None when blank.

    The monitor pads unset text fields to a lone NUL terminator rather than
    omitting them.
    """
    value = _attribute_value(attributes, name).get("String", {})
    if not isinstance(value, dict):
        return None
    text = str(value.get("value", "")).rstrip("\x00").strip()
    return text or None


def _demog_measure(attributes, name):
    """A ``PatMeasure`` as ``(value, unit)``; value is None when unset.

    Unset measurements carry the IEEE-1073 NaN code, which the codec surfaces
    as the string ``"Not a number"``, but still name their unit.
    """
    value = _attribute_value(attributes, name).get("PatMeasure", {})
    if not isinstance(value, dict):
        return None, None

    number = value.get("FLOATType")
    unit = value.get("UNITType")
    if isinstance(number, str):
        number = None
    return number, unit


def _demog_date(attributes, name):
    """A date of birth as ``YYYY-MM-DD``, or None when unset.

    ``AbsoluteTime`` is BCD; an all-zero record means "no date".
    """
    value = _attribute_value(attributes, name).get("AbsoluteTime", {})
    if not isinstance(value, dict):
        return None

    century = value.get("century", 0)
    year = value.get("year", 0)
    month = value.get("month", 0)
    day = value.get("day", 0)
    if None in (century, year, month, day):
        return None  # 0xff, not BCD: unset
    if not (century or year or month or day):
        return None
    return f"{century:02d}{year:02d}-{month:02d}-{day:02d}"


def _label_text(value):
    """Text of a decoded ``VariableLabel``, without its NUL padding."""
    if not isinstance(value, dict):
        return None
    raw = value.get("VariableLabel", {}).get("value")
    if not isinstance(raw, list):
        return None
    text = bytes(raw).split(b"\x00", 1)[0].decode("latin-1").strip()
    return text or None


def _parse_monitor_identity(codec, attributes):
    """Who the monitor says it is, from its MDS create event attributes.

    Parameters
    ----------
    codec: IntellivueData
        Needed to turn a named operating mode back into bits.

    attributes: dict
        The create event's ``AVAType`` mapping.

    Returns
    -------
    dict
        ``bed_label``, ``system_id`` (the monitor's MAC address, as
        ``aa:bb:cc:dd:ee:ff``), ``manufacturer``, ``model``, ``operating_mode``
        (int bit field) and ``application_area``. Missing fields are None.

    """

    def value(name):
        entry = attributes.get(name, {})
        found = entry.get("AttributeValue", {}) if isinstance(entry, dict) else {}
        return found if isinstance(found, dict) else {}

    system_id = value("NOM_ATTR_SYS_ID").get("VariableLabel", {}).get("value")
    if isinstance(system_id, list) and system_id:
        system_id = ":".join(f"{byte:02x}" for byte in system_id)
    else:
        system_id = None

    bed_label = value("NOM_ATTR_ID_BED_LABEL").get("String", {})
    bed_label = (
        str(bed_label.get("value", "")).rstrip("\x00").strip() or None
        if isinstance(bed_label, dict)
        else None
    )

    model = value("NOM_ATTR_ID_MODEL").get("SystemModel", {})
    mode = value("NOM_ATTR_MODE_OP").get("OperatingMode")

    return {
        "bed_label": bed_label,
        "system_id": system_id,
        "manufacturer": _label_text(model.get("manufacturer")),
        "model": _label_text(model.get("model_number")),
        "operating_mode": _flag_bits(codec, "OperatingMode", mode)
        if mode is not None
        else None,
        "application_area": value("NOM_ATTR_AREA_APPL").get("ApplicationArea"),
    }


def _parse_demographics(observation):
    """Flatten a ``NOM_MOC_PT_DEMOG`` ``ObservationPoll`` into a plain dict."""
    attributes = observation.get("AttributeList", {})

    return {
        "handle": observation.get("Handle"),
        "state": _attribute_value(attributes, "NOM_ATTR_PT_DEMOG_ST").get(
            "PatDemoState"
        ),
        "patient_id": _demog_string(attributes, "NOM_ATTR_PT_ID"),
        "name_given": _demog_string(attributes, "NOM_ATTR_PT_NAME_GIVEN"),
        "name_middle": _demog_string(attributes, "NOM_ATTR_PT_NAME_MIDDLE"),
        "name_family": _demog_string(attributes, "NOM_ATTR_PT_NAME_FAMILY"),
        "notes1": _demog_string(attributes, "NOM_ATTR_PT_NOTES1"),
        "notes2": _demog_string(attributes, "NOM_ATTR_PT_NOTES2"),
        "dob": _demog_date(attributes, "NOM_ATTR_PT_DOB"),
        "sex": _attribute_value(attributes, "NOM_ATTR_PT_SEX").get("PatientSex"),
        "patient_type": _attribute_value(attributes, "NOM_ATTR_PT_TYPE").get(
            "PatientType"
        ),
        "paced_mode": _attribute_value(attributes, "NOM_ATTR_PT_PACED_MODE").get(
            "PatPacedMode"
        ),
        "age": _demog_measure(attributes, "NOM_ATTR_PT_AGE"),
        "height": _demog_measure(attributes, "NOM_ATTR_PT_HEIGHT"),
        "weight": _demog_measure(attributes, "NOM_ATTR_PT_WEIGHT"),
        "bsa": _demog_measure(attributes, "NOM_ATTR_PT_BSA"),
        "bsa_formula": _attribute_value(attributes, "NOM_ATTR_PT_BSA_FORMULA").get(
            "PatBsaFormula"
        ),
        "attributes": attributes,
    }


class IntellivueClient:
    """A live connection to one IntelliVue monitor.

    Parameters
    ----------
    transport: str
        ``"udp"`` or ``"rs232"``.

    portAddress: str
        Monitor address for UDP (default ``0.0.0.0``, i.e. listen on every
        interface for the monitor's connect indication), or the serial device
        node for RS232.

    portNumber: int
        UDP port to bind; the monitor announces its data port in the connect
        indication and the socket is retargeted there. Unused for RS232.

    timeout: float
        Seconds any single `receive` may block. Bounds the enumeration and
        streaming loops so they cannot hang on a silent monitor.

    request_enumerations: bool
        Ask for the ``POLL_EXT_ENUM`` option at association time, without which
        the monitor serves no enumeration objects (ECG rhythm and ectopic
        status). Harmless on monitors that do not support them: they simply
        clear the bit in their association response. Enumeration objects need
        software revision E.0 or later.

    Attributes
    ----------
    keep_alive_time: float
        Longest silence the monitor tolerates, in seconds: the association
        timeout that follows from the ``min_poll_period`` negotiated in the
        association response (see :func:`association_timeout`).

    rejected_waves: list
        Entries of the last :meth:`set_wave_priority` call that the monitor
        left off its priority list.

    granted_poll_options: set of str
        Poll profile extension options the monitor accepted, as ``POLL_EXT_*``
        names. ``"POLL_EXT_ENUM"`` in this set means enumeration objects can be
        polled.

    initial_time: dict
        Absolute wall-clock time reported by the monitor at association.

    monitor: dict or None
        The monitor's identity, from its MDS create event: ``bed_label``,
        ``system_id`` (MAC address), ``manufacturer``, ``model``,
        ``operating_mode`` and ``application_area``. Check :attr:`demo_mode`
        before recording.

    relative_initial_time: int
        Monitor tick count at association; the origin all sample times are
        measured from.

    """

    def __init__(
        self,
        transport="udp",
        portAddress=None,
        portNumber=24005,
        timeout=5.0,
        device=None,
        request_enumerations=True,
    ):
        self.transport = transport
        self.timeout = timeout
        self.request_enumerations = request_enumerations
        self.codec = IntellivueData()

        if transport == "udp":
            from intellipy.Sockets.UDP import UDP

            self.socket = UDP(
                portAddress="0.0.0.0" if portAddress is None else portAddress,
                portNumber=portNumber,
                timeout=timeout,
            )
        elif transport == "rs232":
            from intellipy.Sockets.RS232 import RS232

            self.socket = RS232(device or portAddress, timeout=timeout)
        else:
            raise ValueError(f"unknown transport {transport!r}; use 'udp' or 'rs232'")

        self.associated = False
        self.keep_alive_time = 0.0
        self.initial_time = None
        self.relative_initial_time = 0
        self.granted_poll_options = set()
        self.monitor = None
        self.rejected_waves = []

        self._reset_decoder_state()

    def _reset_decoder_state(self):
        """Forget what earlier poll results taught about the monitor's objects."""
        # Object metadata (label, and for waves the sampling rate and scaling)
        # arrives once, in the first poll cycle; later cycles carry bare values.
        # Cache it by handle so those can still be decoded and labelled.
        self._wave_info = {}
        self._numeric_labels = {}
        self._enum_labels = {}
        # Last poll result sequence number seen, per polled object class.
        self._sequence = {}

    # -- connection lifecycle ------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()
        return False

    def associate(self):
        """Perform the association handshake.

        Over UDP the monitor speaks first: it broadcasts a connect indication
        naming its data port, which the socket is then retargeted to. Over
        RS232 there is no discovery step, so the request goes out immediately.
        Both paths then expect an association response followed by an MDS
        create event, which must be acknowledged.

        The monitor answers with the subset of the requested poll profile
        options it will actually honour; see :attr:`granted_poll_options`.

        Returns
        -------
        bool
            True once associated.

        Raises
        ------
        AssociationError
            If the monitor refuses, releases, or never answers.

        """
        if self.transport == "udp":
            self._await_connect_indication()

        mtu = MAX_MTU[self.transport]
        self.socket.send(
            self.codec.writeData(
                "AssociationRequest",
                {
                    "PollProfileExtOptions": POLL_PROFILE_WITH_ENUM
                    if self.request_enumerations
                    else POLL_PROFILE_WITHOUT_ENUM,
                    "max_mtu_rx": mtu,
                    "max_mtu_tx": mtu,
                },
            )
        )
        self._complete_association()
        self.associated = True
        return True

    def _await_connect_indication(self):
        """Listen on the broadcast port until a monitor announces itself."""
        self.socket.bind()

        deadline = time.monotonic() + max(self.timeout, 1.0) * 4
        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue

            message_type = self.codec.getMessageType(message)
            if message_type == "ConnectIndicationEvent":
                _, portNumber, portAddress = self.codec.readData(message)
                self.socket.portAddress = portAddress
                self.socket.portNumber = portNumber
                return
            if message_type in ("ReleaseRequest", "AssociationAbort"):
                raise AssociationError(f"monitor sent {message_type} before associating")

        raise AssociationError("no ConnectIndicationEvent received from any monitor")

    def _complete_association(self):
        """Read the association response + MDS create event, acknowledge them."""
        response = None
        deadline = time.monotonic() + max(self.timeout, 1.0) * 4

        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue

            message_type = self.codec.getMessageType(message)

            if message_type == "AssociationResponse":
                response = self.codec.readData(message)
                profile = response["AssocRespUserData"]["MDSEUserInfoStd"][
                    "supported_aprofiles"
                ]["AttributeList"]["AVAType"]["NOM_POLL_PROFILE_SUPPORT"][
                    "AttributeValue"
                ]["PollProfileSupport"]
                self.keep_alive_time = association_timeout(
                    profile["min_poll_period"]["RelativeTime"] / TICKS_PER_SECOND
                )
                self.granted_poll_options = _granted_poll_options(profile)

            elif message_type == "MDSCreateEvent":
                create_event = self._acknowledge_create_event(message)
                attributes = create_event["MDSCreateInfo"]["MDSAttributeList"][
                    "AttributeList"
                ]["AVAType"]
                self.initial_time = attributes["NOM_ATTR_TIME_ABS"]["AttributeValue"][
                    "AbsoluteTime"
                ]
                self.relative_initial_time = attributes["NOM_ATTR_TIME_REL"][
                    "AttributeValue"
                ]["RelativeTime"]
                self.monitor = _parse_monitor_identity(self.codec, attributes)
                if response is not None:
                    return

            elif message_type in ("AssociationRefuse", "AssociationAbort"):
                raise AssociationError(f"monitor sent {message_type}")

        raise AssociationError("association was not completed before timeout")

    @property
    def demo_mode(self):
        """True if the monitor is in demonstration mode.

        A monitor in demo mode generates synthetic signals: nothing it sends
        comes from a patient. Its measurements also carry the DEMO_DATA state,
        so their ``valid`` flag is false. None before association.
        """
        if not self.monitor or self.monitor.get("operating_mode") is None:
            return None
        return bool(self.monitor["operating_mode"] & OPERATING_MODE_DEMO)

    def _acknowledge_create_event(self, message):
        """Confirm an MDS create event and return it decoded.

        Every create event must be confirmed, including repeats that arrive
        after the association is up: unconfirmed, the monitor re-sends it a
        few times and then aborts, about 10 s later. It also will not honour a
        release request while a create event is pending.
        """
        create_event, parameters = self.codec.readData(message)
        self.socket.send(self.codec.writeData("MDSCreateEventResult", parameters))
        return create_event

    def close(self):
        """Release the association and close the socket.

        Safe to call more than once, and safe to call on a client that never
        associated.

        """
        if self.associated:
            try:
                self.socket.send(self.codec.writeData("ReleaseRequest"))
                self._drain_until(("ReleaseResponse", "AssociationAbort"))
            except OSError:
                pass
            self.associated = False

        try:
            self.socket.close()
        except OSError:
            pass

    def _drain_until(self, message_types, timeout=None):
        """Read and discard messages until one of `message_types` shows up."""
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue
            message_type = self.codec.getMessageType(message)
            if message_type in message_types:
                return True
            if message_type == "MDSCreateEvent":
                self._acknowledge_create_event(message)
        return False

    # -- discovery and subscription -----------------------------------------

    def enumerate(self, classes=None, timeout=None):
        """Ask the monitor which signals it exposes.

        Runs the same :func:`~intellipy.enumerate.collect_enumeration` routine
        the offline pcap decoder uses, over this client's socket.

        Parameters
        ----------
        classes: sequence of str, optional
            Object classes to poll; defaults to numerics, waveforms and alarms.

        timeout: float, optional
            Wall-clock budget for the reply loop. Defaults to the client's
            timeout.

        Returns
        -------
        list of Signal
            Every object the monitor reported, ordered by class then handle.

        """
        budget = self.timeout if timeout is None else timeout
        inventory = collect_enumeration(
            self.socket.send,
            self.socket.receive,
            self.codec,
            classes=classes,
            timeout=budget,
        )
        return sorted(
            inventory.values(),
            key=lambda signal: (str(signal.oid_class), signal.handle or 0),
        )

    def set_wave_priority(self, labels, verify=True):
        """Subscribe to a set of waveforms.

        The monitor streams only the waveforms on its real-time priority list,
        which starts out empty -- so without this call :meth:`stream` yields
        numerics and alarms but no waves.

        Parameters
        ----------
        labels: sequence
            The waveforms to subscribe to, each given as a
            :class:`~intellipy.enumerate.Signal` from :meth:`enumerate`, a raw
            32-bit label code, or a name from ``PhysioLabels.txt``.

            Passing the ``Signal`` (or its ``label_code``) is the reliable form,
            since it needs no name lookup::

                waves = [s for s in client.enumerate() if s.kind == "wave"]
                client.set_wave_priority(waves)

            Passing a name works for names that came out of the nomenclature
            table (``"Pleth"``, ``"ECG Lead MCL"``) but **not** for a monitor's
            own display string: those are localised, and are either missing from
            the table (raising ``KeyError``) or, worse, present as some unrelated
            signal's name.

        verify: bool
            Read the list back and compare. The monitor silently drops entries
            whose label does not exist or whose object is unavailable, and
            anything past three ECG waves (or the compound ECG wave) plus eight
            non-ECG waves (PIPG p. 286-287). Dropped entries are stored in
            :attr:`rejected_waves` and reported with a warning.

        Returns
        -------
        dict or None
            The decoded ``MDSSetPriorityListResult``, or None if the monitor
            did not confirm within the timeout.

        Raises
        ------
        ValueError
            If a :class:`~intellipy.enumerate.Signal` carries no label code,
            which means the monitor never named that object.

        """
        labels = list(labels)
        self.socket.send(
            self.codec.writeData(
                "MDSSetPriorityListWAVE",
                {"TextIdLabel": [_wave_label(label) for label in labels]},
            )
        )

        result = None
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue
            if self.codec.getMessageType(message) == "MDSSetPriorityListResult":
                result = self.codec.readData(message)
                break

        if verify:
            self._check_wave_priority(labels)
        return result

    def _check_wave_priority(self, labels):
        """Compare the monitor's wave priority list with what was asked for."""
        current = self.get_priority_list()
        if current is None:
            warnings.warn(
                "could not read back the wave priority list; the monitor may "
                "have dropped some of the requested waves",
                stacklevel=3,
            )
            return

        # The request names no attribute, so the reply may hold the numeric
        # list too; compare against the wave list only.
        wave_list = _find(current, "NOM_ATTR_POLL_RTSA_PRIO_LIST")
        accepted = set(_text_id_codes(current if wave_list is None else wave_list))
        self.rejected_waves = [
            label for label in labels if _label_code(self.codec, label) not in accepted
        ]
        if self.rejected_waves:
            warnings.warn(
                f"the monitor did not accept {len(self.rejected_waves)} of "
                f"{len(labels)} waves: {self.rejected_waves!r}. Labels that do not "
                "exist or whose object is unavailable are dropped, as is anything "
                "past 3 ECG and 8 non-ECG waves.",
                stacklevel=3,
            )

    def get_priority_list(self):
        """Read back the monitor's current real-time priority list."""
        self.socket.send(self.codec.writeData("MDSGetPriorityList"))

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue
            if self.codec.getMessageType(message) == "MDSGetPriorityListResult":
                return self.codec.readData(message)
        return None

    # -- patient demographics -------------------------------------------------

    def get_patient_demographics(self):
        """Ask the monitor who the current patient is.

        Sends a single poll against the ``NOM_MOC_PT_DEMOG`` object and decodes
        its Patient Demographics attribute group. Unset fields come back as
        ``None`` rather than as the protocol's blank strings and NaNs, so an
        unadmitted bed yields a dict of mostly ``None``.

        The returned values are patient identifiers -- name, medical record
        number, date of birth. Handle and store them accordingly.

        Returns
        -------
        dict or None
            Demographics, or None if the monitor did not answer within the
            timeout. Keys: ``state``, ``patient_id``, ``name_given``,
            ``name_middle``, ``name_family``, ``dob``, ``sex``, ``patient_type``,
            ``paced_mode``, ``age``, ``height``, ``weight``, ``bsa``,
            ``bsa_formula``, ``notes1``, ``notes2``, ``handle``. Each of
            ``age``/``height``/``weight``/``bsa`` is a ``(value, unit)`` pair.
            ``attributes`` holds the raw decoded attribute list.

        """
        self.socket.send(self.codec.writeData("MDSPatientDemographicsPoll"))

        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            try:
                message = self.socket.receive()
            except TimeoutError:
                continue
            if not message:
                continue
            if self.codec.getMessageType(message) not in SINGLE_POLL_REPLY_TYPES:
                continue

            decoded = self.codec.readData(message)
            reply = _find(decoded, "PollMdibDataReply")
            if not isinstance(reply, dict):
                continue
            if reply.get("Type", {}).get("OIDType") != "NOM_MOC_PT_DEMOG":
                continue

            for _, observation in _iter_observations(decoded):
                return _parse_demographics(observation)
        return None

    # -- streaming -----------------------------------------------------------

    def stream(self, duration=None, classes=None):
        """Yield decoded samples for as long as the monitor keeps sending them.

        Sends one extended poll per object class, then decodes replies as they
        arrive, emitting one dict per numeric value, waveform block or alarm
        entry. Keep-alive polls are injected automatically so the association
        survives quiet periods.

        The stream also ends, with a `UserWarning`, when nothing has arrived
        from the monitor for :attr:`keep_alive_time`: it answers each
        keep-alive, so it was switched off or can't be reached any more.

        Parameters
        ----------
        duration: float, optional
            Seconds to stream for. None (the default) streams until the
            monitor aborts or is gone, or the caller stops consuming the
            generator.

        classes: sequence of str, optional
            Object classes to poll; defaults to numerics, waveforms and alarms.

        Yields
        ------
        dict
            A sample; see the module docstring for the per-kind schema.

        """
        wanted = set(CLASS_POLLS if classes is None else classes)

        def request_polls(seconds):
            ticks = int(seconds * TICKS_PER_SECOND)
            for poll_number, (oid_class, message_type) in enumerate(
                STREAM_POLLS, start=1
            ):
                if oid_class in wanted:
                    self.socket.send(
                        self.codec.writeData(
                            message_type,
                            {"RelativeTime": ticks, "poll_number": poll_number},
                        )
                    )

        started = time.monotonic()
        ends = None if duration is None else started + duration
        # Each request covers at most EXTENDED_POLL_PERIOD; longer streams
        # renew shortly before it runs out. A renewed poll restarts its
        # sequence numbers at 0, which gap detection treats as a restart.
        active = EXTENDED_POLL_PERIOD if ends is None else min(duration, EXTENDED_POLL_PERIOD)
        request_polls(active)
        polls_expire = started + active
        last_sent = last_heard = started
        # A keep-alive is due well before the association times out.
        keep_alive_period = max(self.keep_alive_time * KEEP_ALIVE_FRACTION, 1.0)

        while ends is None or time.monotonic() < ends:
            try:
                message = self._receive_within(keep_alive_period)
            except TimeoutError:
                message = None
            except OSError:
                break

            if message:
                message_type = self.codec.getMessageType(message)

                if message_type == "AssociationAbort":
                    break
                if message_type == "MDSCreateEvent":
                    self._acknowledge_create_event(message)
                elif message_type in POLL_REPLY_TYPES:
                    yield from self._decode_poll_reply(self.codec.readData(message))

                # After the yield, so that a slow consumer doesn't look like a
                # silent monitor. One which was switched off and on announces
                # itself, but no longer knows this association.
                if message_type != "ConnectIndicationEvent":
                    last_heard = time.monotonic()

            now = time.monotonic()
            if self.keep_alive_time and now - last_heard > self.keep_alive_time:
                warnings.warn(
                    f"nothing received from the monitor for {now - last_heard:.0f} s; "
                    "the stream ends",
                    stacklevel=2,
                )
                break

            if now > polls_expire - EXTENDED_POLL_RENEWAL and (
                ends is None or ends > polls_expire
            ):
                active = (
                    EXTENDED_POLL_PERIOD
                    if ends is None
                    else min(ends - now, EXTENDED_POLL_PERIOD)
                )
                request_polls(active)
                polls_expire = now + active
                last_sent = now

            if self.keep_alive_time and now - last_sent > keep_alive_period:
                self.socket.send(self.codec.writeData("MDSSinglePollAction"))
                last_sent = now

    def _receive_within(self, seconds):
        """Receive a message, waiting at most `seconds` if `timeout` is longer.

        Keep-alives are sent between reads, so a read must not outlast the time
        until the next one.
        """
        if not self.keep_alive_time or self.timeout <= seconds:
            return self.socket.receive()
        self.socket.set_timeout(seconds)
        try:
            return self.socket.receive()
        finally:
            self.socket.set_timeout(self.timeout)

    def stream_to_queues(self, numeric_queue=None, wave_queue=None, alarm_queue=None,
                         duration=None, enum_queue=None):
        """Run :meth:`stream` and fan samples out into queues by kind.

        Blocks until the stream ends. Run it in a thread to feed the
        queue/generator pipelines the original project is built around; each
        queue gets a final ``None`` sentinel so consumers written as
        ``iter(queue.get, None)`` terminate cleanly.

        Parameters
        ----------
        numeric_queue, wave_queue, alarm_queue, enum_queue: queue.Queue, optional
            Destinations per sample kind. Samples whose queue is None are
            dropped.

        duration: float, optional
            Passed through to :meth:`stream`.

        """
        queues = {
            "numeric": numeric_queue,
            "wave": wave_queue,
            "alarm": alarm_queue,
            "enumeration": enum_queue,
        }
        try:
            for sample in self.stream(duration=duration):
                queue = queues.get(sample["kind"])
                if queue is not None:
                    queue.put(sample)
        finally:
            for queue in queues.values():
                if queue is not None:
                    queue.put(None)

    # -- decoding ------------------------------------------------------------

    def _relative_seconds(self, ticks):
        """Monitor ticks -> seconds since the association's time origin."""
        return (ticks - self.relative_initial_time) / TICKS_PER_SECOND

    def _decode_poll_reply(self, message):
        """Dispatch one decoded poll reply to the parser for its object class."""
        reply = _find(message, "PollMdibDataReplyExt")
        if not isinstance(reply, dict):
            return

        oid_class = reply.get("Type", {}).get("OIDType")
        timestamp = self._relative_seconds(reply.get("RelativeTime", 0))

        parsers = {
            "NOM_MOC_VMO_METRIC_NU": self._parse_numerics,
            "NOM_MOC_VMO_METRIC_SA_RT": self._parse_waves,
            "NOM_MOC_VMO_AL_MON": self._parse_alarms,
            "NOM_MOC_VMO_METRIC_ENUM": self._parse_enumerations,
        }
        parser = parsers.get(oid_class)
        if parser is None:
            return

        gap = self._check_sequence(oid_class, reply.get("sequence_no"), timestamp)
        if gap is not None:
            yield gap

        for _, observation in _iter_observations(message):
            yield from parser(observation, timestamp)

    def _check_sequence(self, oid_class, sequence_no, timestamp):
        """Spot lost poll results; return a ``gap`` sample, or None.

        Each extended poll result carries a ``sequence_no``: 0 when the monitor
        accepts the request, then one more per periodic result, modulo 2**16
        (PIPG p. 62). The messages of one linked (multi-part) result share a
        number. A jump means results were lost on the way. A return to 0 means
        the poll was restarted, which is not a loss.
        """
        if not isinstance(sequence_no, int):
            return None

        last = self._sequence.get(oid_class)
        if sequence_no == last:
            return None
        self._sequence[oid_class] = sequence_no
        if last is None or sequence_no == 0:
            return None

        expected = (last + 1) % SEQUENCE_MODULUS
        lost = (sequence_no - expected) % SEQUENCE_MODULUS
        if not lost:
            return None
        return {
            "kind": "gap",
            "label": str(oid_class),
            "time": timestamp,
            "expected": expected,
            "received": sequence_no,
            "lost": lost,
        }

    def _parse_numerics(self, observation, timestamp):
        """Yield numeric samples from one ``ObservationPoll``.

        A numeric object holds either a single value or a compound one (blood
        pressure, say, reporting systolic/diastolic/mean together). Compound
        members share the object's label, so the SCADA type is appended to keep
        each series distinct -- matching the labels downstream consumers use.
        """
        attributes = observation.get("AttributeList", {})
        handle = observation.get("Handle")

        # Only the first poll cycle names the object; remember it for the rest.
        label = _attribute_value(attributes, "NOM_ATTR_ID_LABEL").get("TextId")
        if label:
            self._numeric_labels[handle] = label
        else:
            label = self._numeric_labels.get(handle)

        single = _attribute_value(attributes, "NOM_ATTR_NU_VAL_OBS").get("NuObsValue")
        if isinstance(single, dict):
            yield self._numeric_sample(str(label), handle, timestamp, single)

        compound = _attribute_value(attributes, "NOM_ATTR_NU_CMPD_VAL_OBS").get(
            "NuObsValCmp", {}
        )
        if isinstance(compound, dict):
            for entry in compound.values():
                if not _is_leaf(entry):
                    continue
                value = entry.get("NuObsValue", {})
                scada_type = value.get("SCADAType", "")
                yield self._numeric_sample(
                    f"{label}_{str(scada_type).split('_')[-1]}", handle, timestamp, value
                )

    def _numeric_sample(self, label, handle, timestamp, value):
        """Build one numeric sample from a decoded ``NuObsValue``."""
        number = value.get("FLOATType")
        state, valid = _measurement_state(self.codec, value.get("MeasurementState"))
        return {
            "kind": "numeric",
            "label": label,
            "handle": handle,
            "time": timestamp,
            "value": number,
            "unit": value.get("UNITType"),
            "measurement_state": state,
            "valid": valid and _is_number(number),
        }

    def _remember_wave_info(self, observation):
        """Cache scaling/sampling metadata for a waveform object.

        Only the first poll cycle carries these attributes, so they are stored
        per handle and reused for every later sample block from that handle.
        """
        attributes = observation.get("AttributeList", {})
        handle = observation.get("Handle")
        info = self._wave_info.setdefault(handle, {})

        # Each attribute is only recorded when actually present, so a later,
        # metadata-free cycle never blanks what an earlier one established.
        scale_spec = _attribute_value(attributes, "NOM_ATTR_SCALE_SPECN_I16").get(
            "ScaleRangeSpec16"
        )
        if isinstance(scale_spec, dict):
            info["conversion"] = _scale_factors(scale_spec)

        label = _attribute_value(attributes, "NOM_ATTR_ID_LABEL").get("TextId")
        if label:
            info["label"] = label

        unit = _attribute_value(attributes, "NOM_ATTR_UNIT_CODE").get("UNITType")
        if unit:
            info["unit"] = unit

        sample_period = _attribute_value(attributes, "NOM_ATTR_TIME_PD_SAMP").get(
            "RelativeTime"
        )
        if sample_period:
            info["sampling_rate"] = TICKS_PER_SECOND / sample_period

        spec = _attribute_value(attributes, "NOM_ATTR_SA_SPECN").get("SaSpec")
        if isinstance(spec, dict):
            flags = _flag_bits(self.codec, "SaFlags", spec.get("SaFlags"))
            info["extended_range"] = bool(flags & SA_EXT_VAL_RANGE)
            bits = spec.get("SampleType", {}).get("significant_bits")
            if isinstance(bits, int) and 0 < bits <= 16:
                info["value_mask"] = (1 << bits) - 1

        fixed = _attribute_value(attributes, "NOM_ATTR_SA_FIXED_VAL_SPECN").get(
            "SaFixedValSpec16"
        )
        if isinstance(fixed, dict):
            info["fixed_values"] = _fixed_values(fixed)

    def _split_samples(self, info, values):
        """Separate marker bits from sample values.

        ``SaFixedValSpec16`` gives one bit mask per marker (invalid sample,
        pacer spike, defibrillation, saturation, QRS trigger); a sample carries
        a marker when every bit of its mask is set. With ``SA_EXT_VAL_RANGE``,
        the bits above the significant ones are masked off the value
        (PIPG p. 83-84).

        Returns
        -------
        (values, markers): list of int, list of tuple of str
            ``markers`` holds the marker names set on each sample, an empty
            tuple for most.
        """
        fixed = info.get("fixed_values", {})
        markers = [
            tuple(name for name, mask in fixed.items() if value & mask == mask)
            for value in values
        ]

        mask = info.get("value_mask")
        if mask is not None and info.get("extended_range"):
            values = [value & mask for value in values]
        return values, markers

    def _wave_sample(self, handle, label, values, timestamp, state=None):
        """Build one wave sample, scaling values and timestamping each point."""
        info = self._wave_info.get(handle, {})
        a, b = info.get("conversion", (1.0, 0.0))
        values, markers = self._split_samples(info, values)
        state, valid = _measurement_state(self.codec, state)
        sampling_rate = info.get("sampling_rate")

        if sampling_rate:
            step = 1.0 / sampling_rate
            times = [timestamp + i * step for i in range(len(values))]
        else:
            # No sampling period seen yet: stamp the whole block at its arrival.
            times = [timestamp] * len(values)

        return {
            "kind": "wave",
            "label": label,
            # The object's own label, kept alongside `label` because a compound
            # wave labels each series by SCADA type instead (see `_parse_waves`).
            "object_label": info.get("label"),
            "handle": handle,
            "time": times,
            "wave": [a * value + b for value in values],
            "unit": info.get("unit"),
            "sampling_rate": sampling_rate,
            "measurement_state": state,
            "valid": valid,
            "markers": markers,
        }

    def _parse_waves(self, observation, timestamp):
        """Yield waveform sample blocks from one ``ObservationPoll``."""
        self._remember_wave_info(observation)

        attributes = observation.get("AttributeList", {})
        handle = observation.get("Handle")
        info = self._wave_info.get(handle, {})

        single = _attribute_value(attributes, "NOM_ATTR_SA_VAL_OBS").get("SaObsValue")
        if isinstance(single, dict):
            values = single.get("PhysioValue", {}).get("VariableData", {}).get("value")
            if values is not None:
                label = info.get("label") or single.get("SCADAType")
                yield self._wave_sample(
                    handle,
                    str(label),
                    list(values),
                    timestamp,
                    single.get("MeasurementState"),
                )

        compound = _attribute_value(attributes, "NOM_ATTR_SA_CMPD_VAL_OBS").get(
            "SaObsValueCmp", {}
        )
        if isinstance(compound, dict):
            for entry in compound.values():
                if not _is_leaf(entry):
                    continue
                value = entry.get("SaObsValue", {})
                values = (
                    value.get("PhysioValue", {}).get("VariableData", {}).get("value")
                )
                if values is None:
                    continue
                # Compound waves are identified by SCADA type, not by the
                # object label, which they share.
                yield self._wave_sample(
                    handle,
                    str(value.get("SCADAType")),
                    list(values),
                    timestamp,
                    value.get("MeasurementState"),
                )

    def _parse_enumerations(self, observation, timestamp):
        """Yield the state of one enumeration object.

        Enumeration objects report a code rather than a number -- the ECG
        rhythm and ectopic status the monitor is currently showing. The value
        is a union: usually just the state's nomenclature code, but it may come
        with a measured number and unit, which are passed through as `value`
        and `unit` so the sample stays comparable with a numeric one.
        """
        attributes = observation.get("AttributeList", {})
        handle = observation.get("Handle")

        # As for numerics, only the first poll cycle names the object.
        label = _attribute_value(attributes, "NOM_ATTR_ID_LABEL").get("TextId")
        if label:
            self._enum_labels[handle] = label
        else:
            label = self._enum_labels.get(handle)

        enum_value = _attribute_value(attributes, "NOM_ATTR_VAL_ENUM_OBS").get(
            "EnumObsVal"
        )
        if not isinstance(enum_value, dict):
            return

        union = enum_value.get("EnumVal", {})
        measured = union.get("EnumObjIdVal", {})
        state = union.get("enum_obj_id", measured.get("enum_obj_id"))
        measurement_state, valid = _measurement_state(
            self.codec, enum_value.get("MeasurementState")
        )

        yield {
            "kind": "enumeration",
            "label": str(label),
            "handle": handle,
            "time": timestamp,
            # The state the enumeration is in, e.g. NOM_ECG_SINUS_RHY.
            "state": state,
            "physio_id": enum_value.get("physio_id"),
            "value": measured.get("FLOATType"),
            "unit": measured.get("UNITType"),
            "measurement_state": measurement_state,
            "valid": valid,
        }

    def _parse_alarms(self, observation, timestamp):
        """Yield one sample per active alarm in an alarm-monitor object."""
        attributes = observation.get("AttributeList", {})
        handle = observation.get("Handle")

        lists = (
            ("NOM_ATTR_AL_MON_P_AL_LIST", "patient"),
            ("NOM_ATTR_AL_MON_T_AL_LIST", "technical"),
        )
        for attribute_name, alarm_kind in lists:
            alarm_list = _attribute_value(attributes, attribute_name).get(
                "DevAlarmList", {}
            )
            if not isinstance(alarm_list, dict):
                continue

            for index, entry in enumerate(
                value for value in alarm_list.values() if _is_leaf(value)
            ):
                alarm = entry.get("DevAlarmEntry", {})
                text = alarm.get("StrAlMonInfo", {}).get("String", {})
                yield {
                    "kind": "alarm",
                    "label": f"{alarm_kind}_{index}",
                    "handle": handle,
                    "time": timestamp,
                    "code": alarm.get("al_code"),
                    "source": alarm.get("al_source"),
                    "alarm_type": alarm.get("AlertType"),
                    "state": alarm.get("AlertState"),
                    "text": text.get("value") if isinstance(text, dict) else None,
                }


if __name__ == "__main__":
    pass
