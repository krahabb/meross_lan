"""Tests for the GS559 (smoke alarm) event-based PUSH parsing."""

import pytest

from custom_components.meross_lan.devices.hub.ms import gs559


class _FakeEntity:
    """Minimal stand-in recording the values pushed by gs559.__call__."""

    def __init__(self):
        self.values = []

    def update_boolean_value(self, value):
        self.values.append(value)
        return True

    def update_device_value(self, value):
        self.values.append(value)
        return True

    def log(self, *args, **kwargs):
        pass


def _build_gs559():
    device = object.__new__(gs559)
    # Bare instance: only the state the parser touches is initialized.
    # hass_connected=False makes flush_state() a no-op.
    device.id = "test_gs559"
    device.logtag = "gs559(test_gs559)"
    device.parent = _FakeEntity()
    device.hass_connected = False
    device.ns_value = None
    device.native_value = None
    device.binary_sensor_alarm = _FakeEntity()
    device.binary_sensor_error = _FakeEntity()
    device.binary_sensor_muted = _FakeEntity()
    device.sensor_interConn = _FakeEntity()
    return device


def test_gs559_event_test_payload():
    """Event PUSH without 'status' (trace uuid 29) maps to alarm_test."""
    device = _build_gs559()

    device(
        {
            "event": {"test": {"timestamp": 1771072443, "type": 1}},
            "id": "1800958E1582",
        }
    )

    assert device.native_value == "alarm_test"
    assert device.ns_value == 23
    assert device.binary_sensor_alarm.values == [True]
    assert device.binary_sensor_error.values == [False]
    assert device.binary_sensor_muted.values == [False]


def test_gs559_event_smoke_payload():
    """Smoke event PUSH maps to alarm_smoke."""
    device = _build_gs559()

    device(
        {
            "event": {"smoke": {"timestamp": 1771072443, "type": 1}},
            "id": "1800958E1582",
        }
    )

    assert device.native_value == "alarm_smoke"
    assert device.ns_value == 25
    assert device.binary_sensor_alarm.values == [True]
    assert device.binary_sensor_error.values == [False]


def test_gs559_event_temperature_payload():
    """Temperature event PUSH maps to alarm_temperature_high."""
    device = _build_gs559()

    device(
        {
            "event": {"temperature": {"timestamp": 1771072443, "type": 1}},
            "id": "1800958E1582",
        }
    )

    assert device.native_value == "alarm_temperature_high"
    assert device.ns_value == 24
    assert device.binary_sensor_alarm.values == [True]
    assert device.binary_sensor_error.values == [False]


def test_gs559_status_payload_still_parsed():
    """Regular status payloads keep their existing behaviour."""
    device = _build_gs559()

    device({"status": 170, "lmTime": 1771074102, "interConn": 0, "id": "1800958E1582"})

    assert device.native_value == "ok"
    assert device.ns_value == 170
    assert device.binary_sensor_alarm.values == [False]
    assert device.sensor_interConn.values == [0]


def test_gs559_status_payload_keeps_raw_ns_value():
    """Regular status payloads keep the raw code in ns_value for MUTE_MAP."""
    device = _build_gs559()

    device({"status": 25, "lmTime": 1771074102, "interConn": 0, "id": "1800958E1582"})

    assert device.native_value == "alarm_smoke"
    assert device.ns_value == 25
    assert device.binary_sensor_alarm.values == [True]


def test_gs559_payload_without_status_or_event_raises():
    """Payloads lacking both 'status' and a dict 'event' raise KeyError('status')."""
    device = _build_gs559()

    with pytest.raises(KeyError, match="status"):
        device({"id": "1800958E1582"})

    with pytest.raises(KeyError, match="status"):
        device({"event": "test", "id": "1800958E1582"})

    assert device.native_value is None
    assert device.ns_value is None
