"""Test various Device apis both from merossclient.device.Device and from meross_lan.helpers.device.Device."""

import gc
from json import dumps as json_dumps, loads as json_loads
import logging

import aiohttp
from homeassistant.core import HomeAssistant
import pytest

from custom_components.meross_lan import const as mlc
from custom_components.meross_lan.merossclient import async_available_timezones
from custom_components.meross_lan.merossclient.client import Transport
from custom_components.meross_lan.merossclient.protocol import (
    const as mc,
    namespaces as mn,
)
from custom_components.meross_lan.merossclient.protocol.message import MerossMessage

from tests import const as tc, helpers


async def test_poll_with_handler_added_while_polling(
    request, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
):
    """
    A namespace handler might be added while the polling loop is awaiting (e.g. when
    an unsolicited PUSH for a not yet managed namespace is received). The polling
    cycle must not be aborted with 'dictionary changed size during iteration'.
    """
    async with helpers.DeviceContext(
        request, hass, mc.TYPE_MSS310, auto_poll=True
    ) as device_context:
        device = device_context.device
        unknown_ns = "Appliance.Test.PushWhilePolling"
        assert unknown_ns not in device.ns_handlers
        polled_nh = next(
            nh
            for nh in device.ns_handlers.values()
            if nh.polling_strategy and not nh.digest
        )
        polling_strategy = polled_nh.polling_strategy
        assert polling_strategy

        async def _polling_strategy_with_push(nh):
            # simulate a PUSH received while the poll is in progress
            device._handle(
                MerossMessage.build(
                    unknown_ns,
                    mc.METHOD_PUSH,
                    {"pushWhilePolling": {"value": 1}},
                    device.key,
                )
            )
            await polling_strategy(nh)

        polled_nh.polling_strategy = _polling_strategy_with_push
        await device_context.async_poll_single()

        assert unknown_ns in device.ns_handlers
        for record in caplog.records:
            if record.levelno >= logging.WARNING:
                assert "dictionary changed size" not in record.getMessage()


async def test_device_timedelta_ignores_zero_timestamp(request, hass: HomeAssistant):
    """
    A received message carrying a 0 (invalid) header timestamp must not be accounted
    in the device timestamp/timedelta tracking (a single one would otherwise add
    ~10% of the current epoch to the device_timedelta average).
    """
    async with helpers.DeviceContext(
        request, hass, mc.TYPE_MSS310, auto_poll=True
    ) as device_context:
        device = device_context.device
        tolerance = device.PARAM_DEVICE_TIMESTAMP_TOLERANCE
        assert abs(device.device_timedelta) < tolerance
        device_timestamp = device.device_timestamp
        assert device_timestamp

        message = MerossMessage.build(
            mn.Appliance_System_Online,
            mc.METHOD_PUSH,
            {mn.Appliance_System_Online.key: {mc.KEY_STATUS: mc.STATUS_ONLINE}},
            device.key,
        )
        message.header[mc.KEY_TIMESTAMP] = 0
        assert device.http
        device.on_rx(message, device.http)

        assert device.device_timestamp == device_timestamp
        assert abs(device.device_timedelta) < tolerance


def _async_connect_warnings(caplog: pytest.LogCaptureFixture):
    return [
        record
        for record in caplog.records
        if record.levelno >= logging.WARNING
        and record.name.startswith("custom_components.meross_lan")
        and "async_connect" in record.getMessage()
    ]


def _ha_mqtt_publish_failure(message: str):
    # Each test uses its own exception message since the logging 'timeout' trap
    # is global and would otherwise mute the same warning across tests.
    async def _async_publish(*args, **kwargs):
        raise Exception(message)

    return _async_publish


async def test_async_connect_no_warning_when_other_transport_succeeds(
    request,
    hass: HomeAssistant,
    hamqtt_mock: helpers.HAMQTTMocker,
    caplog: pytest.LogCaptureFixture,
):
    """
    Device.async_connect tries all of the transports concurrently: a transport failure
    must not be logged as a warning when another transport successfully connects.
    """
    async with (
        helpers.MQTTHubEntryMocker(request, hass),
        helpers.DeviceContext(
            request,
            hass,
            mc.TYPE_MSS310,
            data={mlc.CONF_PROTOCOL: Transport.AUTO.value},
        ) as device_context,
    ):
        hamqtt_mock.async_publish_mock.side_effect = _ha_mqtt_publish_failure(
            "mqtt publish failure (http ok)"
        )
        device = await device_context.async_coldstart()
        assert device.mqtt and device.http
        assert device.http.is_connected
        assert not device.mqtt.is_connected
        assert not _async_connect_warnings(caplog)


async def test_async_connect_warnings_when_all_transports_fail(
    request,
    hass: HomeAssistant,
    hamqtt_mock: helpers.HAMQTTMocker,
    caplog: pytest.LogCaptureFixture,
):
    """
    When no transport is able to connect, every failure is still logged as a warning.
    """
    async with (
        helpers.MQTTHubEntryMocker(request, hass),
        helpers.DeviceContext(
            request,
            hass,
            mc.TYPE_MSS310,
            data={mlc.CONF_PROTOCOL: Transport.AUTO.value},
        ) as device_context,
    ):
        hamqtt_mock.async_publish_mock.side_effect = _ha_mqtt_publish_failure(
            "mqtt publish failure (http failing)"
        )
        aioclient_mock = device_context.aioclient_mock
        aioclient_mock.clear_requests()
        aioclient_mock.post(
            f"http://{device_context.emulator_context.host}/config",
            exc=aiohttp.ClientConnectionError("http failure"),
        )
        await device_context.async_setup()
        device = device_context.device
        await device_context.time_mock.async_tick(mlc.PARAM_COLDSTARTPOLL_DELAY)
        assert not device.is_connected
        warnings = _async_connect_warnings(caplog)
        assert {record.getMessage().split(":", 1)[0] for record in warnings} >= {
            "HTTP",
            "MQTT",
        }, [record.getMessage() for record in warnings]
        for record in warnings:
            caplog.records.remove(record)


async def test_async_configure_timezone(request, hass: HomeAssistant):
    """
    Verify timezone configuration works (useful to cover #687)
    """

    tznames = await async_available_timezones()
    emulator = helpers.build_emulator(mc.TYPE_MSS310, timezone="")

    async with helpers.DeviceContext(
        request, hass, emulator, auto_poll=True
    ) as device_context:

        device = device_context.device

        for tzname in tznames:
            assert device.descriptor.timezone != tzname
            await device.async_configure_timezone(tzname)
            assert device.descriptor.timezone == tzname


def _patch_emulator_reply_from(device_context: helpers.DeviceContext, from_: str):
    """Make the emulator reply once with a forged 'from' header (and no 'uuid')."""
    emulator = device_context.emulator
    _handle = emulator.handle

    def _handle_forged(data):
        emulator.handle = _handle  # one shot
        response = _handle(data)
        assert response
        response = json_loads(response)
        response[mc.KEY_HEADER][mc.KEY_FROM] = from_
        response[mc.KEY_HEADER].pop(mc.KEY_UUID, None)
        return json_dumps(response)

    emulator.handle = _handle_forged


async def test_http_reply_with_empty_uuid_is_transient(
    request, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
):
    """
    Some firmwares (mss310 fw 2.1.16) occasionally reply over HTTP with an empty
    device identity ('from': '/appliance//publish'). This must not be treated as a
    device mismatch and must not take the device offline (#788).
    """
    async with helpers.DeviceContext(
        request,
        hass,
        mc.TYPE_MSS310,
        data={mlc.CONF_PROTOCOL: Transport.HTTP.value},
        auto_poll=True,
    ) as device_context:
        device = device_context.device
        assert device.is_connected
        _patch_emulator_reply_from(device_context, "/appliance//publish")
        await device_context.async_poll_single()
        assert device.is_connected
        assert not [
            record for record in caplog.records if "Wrong device" in record.getMessage()
        ]
        await device_context.async_poll_single()
        assert device.is_connected


async def test_http_uuid_mismatch_recovers(
    request, hass: HomeAssistant, caplog: pytest.LogCaptureFixture
):
    """
    After a reply from a mismatching device over HTTP the device goes offline but
    it must come back online as soon as the right device answers again (#788).
    """
    async with helpers.DeviceContext(
        request,
        hass,
        mc.TYPE_MSS310,
        data={mlc.CONF_PROTOCOL: Transport.HTTP.value},
        auto_poll=True,
    ) as device_context:
        device = device_context.device
        assert device.is_connected
        _patch_emulator_reply_from(
            device_context, "/appliance/0123456789abcdef0123456789abcdef/publish"
        )
        await device_context.async_poll_single()
        assert not device.is_connected
        assert device.http and not device.http.is_connected
        await device_context.time_mock.async_tick(60)
        await device_context.time_mock.async_tick(60)
        assert device.is_connected
        for record in [
            record for record in caplog.records if "Wrong device" in record.getMessage()
        ]:
            caplog.records.remove(record)


@pytest.mark.parametrize(
    "exc, is_connected",
    [
        # a lost reply aborts the polling of the namespaces carried in digest
        (TimeoutError("reply lost"), True),
        # a connection error disconnects the device and aborts the whole cycle
        (aiohttp.ClientConnectionError("connection lost"), False),
    ],
)
async def test_poll_aborted_leaves_no_unawaited_strategy(
    request,
    hass: HomeAssistant,
    recwarn: pytest.WarningsRecorder,
    exc: Exception,
    is_connected: bool,
):
    """
    When a request fails while polling, the namespaces still waiting for their turn
    are skipped: their polling strategies must not be left as never awaited coroutines.
    """
    async with helpers.DeviceContext(
        request,
        hass,
        mc.TYPE_MTS200,
        data={
            mlc.CONF_PROTOCOL: Transport.HTTP.value,
            mlc.CONF_DISABLE_MULTIPLE: True,
        },
        auto_poll=True,
    ) as device_context:
        device = device_context.device
        aioclient_mock = device_context.aioclient_mock
        aioclient_mock.clear_requests()
        aioclient_mock.post(
            f"http://{device_context.emulator_context.host}/config", exc=exc
        )
        await device_context.async_poll_single()
        assert device.is_connected is is_connected

        gc.collect()
        assert not [
            str(warning.message)
            for warning in recwarn
            if "never awaited" in str(warning.message)
        ]
