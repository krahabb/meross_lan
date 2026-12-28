"""Tests for the optional 'stop while opening' feature of garage doors."""

import asyncio
from unittest.mock import patch

from homeassistant.components import cover as haec, switch as haes
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.meross_lan.devices.garagedoor import GarageDoor
from custom_components.meross_lan.merossclient.protocol import const as mc
import emulator

from tests import const as tc, helpers

TRACES = (
    "U01234567890123456789012345678910-Kpippo-msg100.json.txt",
    "U0123456789012345678901234567891C-Kpippo-msg200.json.txt",
)


class _Door:
    """Drives the first garage door through HA services. The entity is always
    looked up since the config entry might be reloaded (disabled msg200 channels)."""

    def __init__(self, ctx: helpers.DeviceContext):
        self.ctx = ctx
        self.hass = ctx.hass

    @property
    def entity(self) -> GarageDoor:
        return next(
            e
            for e in self.ctx.device.entities.values()
            if isinstance(e, GarageDoor) and e.hass_connected
        )

    @property
    def state(self):
        return self.hass.states.get(self.entity.entity_id)

    @property
    def has_stop(self):
        return bool(
            self.state.attributes["supported_features"] & haec.CoverEntityFeature.STOP
        )

    async def async_call(self, service: str):
        await self.hass.services.async_call(
            haec.DOMAIN, service, {"entity_id": self.entity.entity_id}, blocking=True
        )

    async def async_enable_stop(self):
        # msg200: let the reload due to disabled channels settle
        await self.async_warp(60)
        assert not self.has_stop
        await self.hass.services.async_call(
            haes.DOMAIN,
            haes.SERVICE_TURN_ON,
            {"entity_id": self.entity.switch_stop.entity_id},
            blocking=True,
        )

    async def async_warp(self, seconds: int):
        await self.ctx.time_mock.async_warp(seconds, tick=1)


def _build(trace: str):
    device = emulator.build_emulator(
        tc.EMULATOR_TRACES_PATH + trace, key=tc.MOCK_KEY, uuid=tc.MOCK_DEVICE_UUID
    )
    for p_state in device.descriptor.digest[mc.KEY_GARAGEDOOR]:
        p_state[mc.KEY_OPEN] = 0
    return device


@pytest.mark.parametrize("trace", TRACES)
async def test_stop_while_opening(request, hass, trace):
    """The door stops midway, reports 'open' with no problem and can be closed."""
    async with helpers.DeviceContext(
        request, hass, _build(trace), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        assert door.entity.switch_stop.name == "Stop while opening"
        await door.async_enable_stop()
        assert door.has_stop

        await door.async_call(haec.SERVICE_OPEN_COVER)
        await door.async_warp(12)
        assert door.state.state == haec.CoverState.OPENING

        await door.async_call(haec.SERVICE_STOP_COVER)
        assert door.state.state == haec.CoverState.OPEN

        # the device ignores 'close' for a while: don't send it and tell the user
        with patch.object(GarageDoor, "async_request_payload") as mock_request:
            with pytest.raises(HomeAssistantError, match="can be closed in"):
                await door.async_call(haec.SERVICE_CLOSE_COVER)
            mock_request.assert_not_called()
        assert door.state.state == haec.CoverState.OPEN

        await door.async_warp(65)
        assert door.state.state == haec.CoverState.OPEN
        assert not door.entity.binary_sensor_timeout.is_on

        # the shorter run must not affect the estimated full transition duration
        transition_duration = door.entity._transition_duration
        await door.async_call(haec.SERVICE_CLOSE_COVER)
        assert door.state.state == haec.CoverState.CLOSING
        await door.async_warp(40)
        assert door.state.state == haec.CoverState.CLOSED
        assert not door.entity.binary_sensor_timeout.is_on
        assert door.entity._transition_duration == transition_duration

        # ...while a full run is sampled again
        await door.async_call(haec.SERVICE_OPEN_COVER)
        await door.async_warp(65)
        await door.async_call(haec.SERVICE_CLOSE_COVER)
        await door.async_warp(40)
        assert door.state.state == haec.CoverState.CLOSED
        assert door.entity._transition_duration < transition_duration


async def test_stop_survives_reload(request, hass):
    """The opt-in is kept even when the config entry is reloaded while offline."""
    async with helpers.DeviceContext(
        request, hass, _build(TRACES[0]), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()
        old_entity = door.entity
        for entity in tuple(ctx.device.entities.values()):
            entity.set_unavailable()
        assert door.state.state == "unavailable"
        assert await hass.config_entries.async_reload(ctx.config_entry_id)
        await hass.async_block_till_done()
        await door.async_warp(5)
        assert door.entity is not old_entity
        assert door.entity.switch_stop.is_on
        assert door.has_stop


async def test_stop_refused(request, hass):
    """Stop sends nothing unless opening, and a refused stop keeps tracking."""
    async with helpers.DeviceContext(
        request, hass, _build(TRACES[0]), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()

        with patch.object(GarageDoor, "async_request_payload") as mock_request:
            with pytest.raises(HomeAssistantError):
                await door.async_call(haec.SERVICE_STOP_COVER)
            mock_request.assert_not_called()

        # the contact still reads 'closed' right after the start
        await door.async_call(haec.SERVICE_OPEN_COVER)
        with pytest.raises(HomeAssistantError):
            await door.async_call(haec.SERVICE_STOP_COVER)
        assert door.state.state == haec.CoverState.OPENING
        await door.async_warp(65)
        assert door.state.state == haec.CoverState.OPEN
        assert not door.entity.binary_sensor_timeout.is_on

        await door.async_call(haec.SERVICE_CLOSE_COVER)
        with patch.object(GarageDoor, "async_request_payload") as mock_request:
            with pytest.raises(HomeAssistantError):
                await door.async_call(haec.SERVICE_STOP_COVER)
            mock_request.assert_not_called()
        await door.async_warp(40)
        assert door.state.state == haec.CoverState.CLOSED


@pytest.mark.parametrize("stop_after,ready_after", ((3, 10), (12, 12)))
async def test_close_after_stop(request, hass, stop_after, ready_after):
    """Close is refused until the device has completed its (virtual) closing, which
    starts when it executes the stop: this is delayed for a stop right after opening."""
    async with helpers.DeviceContext(
        request, hass, _build(TRACES[0]), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()
        await door.async_call(haec.SERVICE_OPEN_COVER)
        await door.async_warp(stop_after)
        await door.async_call(haec.SERVICE_STOP_COVER)
        ready = ready_after + door.entity.doorCloseDuration.native_value - stop_after
        await door.async_warp(int(ready) - 1)
        with pytest.raises(HomeAssistantError, match="can be closed in"):
            await door.async_call(haec.SERVICE_CLOSE_COVER)
        await door.async_warp(4)
        await door.async_call(haec.SERVICE_CLOSE_COVER)
        assert door.state.state == haec.CoverState.CLOSING
        await door.async_warp(40)
        assert door.state.state == haec.CoverState.CLOSED


async def test_stop_state_survives_reload(request, hass):
    """A reload after a stop keeps the door partially open and the wait before close."""
    async with helpers.DeviceContext(
        request, hass, _build(TRACES[0]), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()
        await door.async_call(haec.SERVICE_OPEN_COVER)
        await door.async_warp(12)
        await door.async_call(haec.SERVICE_STOP_COVER)
        transition_duration = door.entity._transition_duration

        old_entity = door.entity
        assert await hass.config_entries.async_reload(ctx.config_entry_id)
        await hass.async_block_till_done()
        await door.async_warp(5)
        assert door.entity is not old_entity
        assert door.state.state == haec.CoverState.OPEN

        with pytest.raises(HomeAssistantError, match="can be closed in"):
            await door.async_call(haec.SERVICE_CLOSE_COVER)

        await door.async_warp(65)
        await door.async_call(haec.SERVICE_CLOSE_COVER)
        await door.async_warp(40)
        assert door.state.state == haec.CoverState.CLOSED
        assert door.entity._transition_duration == transition_duration


async def test_overlapping_stops(request, hass):
    """Two stops sent together must not shorten the wait before closing."""
    async with helpers.DeviceContext(
        request, hass, _build(TRACES[0]), auto_poll=True
    ) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()
        await door.async_call(haec.SERVICE_OPEN_COVER)
        await door.async_warp(3)
        entity = door.entity
        close_ready = (
            entity._transition_start
            + entity.PARAM_STOP_HOLDOFF
            + entity.doorCloseDuration.native_value
        )
        ack = await entity.async_request_payload({mc.KEY_OPEN: 0})
        both_sent = asyncio.Event()
        sent = []

        async def _async_request_payload(payload):
            sent.append(payload)
            if len(sent) == 2:
                both_sent.set()
            await both_sent.wait()
            return ack

        with patch.object(
            GarageDoor, "async_request_payload", side_effect=_async_request_payload
        ):
            await asyncio.gather(entity.async_stop_cover(), entity.async_stop_cover())
        assert len(sent) == 2
        assert entity._close_ready >= close_ready
        assert door.state.state == haec.CoverState.OPEN


async def test_stop_clears_problem(request, hass):
    """An accepted stop proves the door opened: clear a previous opening timeout."""
    device = _build(TRACES[0])
    async with helpers.DeviceContext(request, hass, device, auto_poll=True) as ctx:
        door = _Door(ctx)
        await door.async_enable_stop()
        problem = door.entity.binary_sensor_timeout
        problem.update_timeout(False)
        assert problem.is_on
        await door.async_call(haec.SERVICE_OPEN_COVER)
        # the contact opens but the stop reply is the first to tell
        device.descriptor.digest[mc.KEY_GARAGEDOOR][0][mc.KEY_OPEN] = 1
        await door.async_call(haec.SERVICE_STOP_COVER)
        await door.async_warp(65)
        assert door.state.state == haec.CoverState.OPEN
        assert not problem.is_on
        assert problem.ATTR_TRANSITION_TARGET not in problem.extra_state_attributes
