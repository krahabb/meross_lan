"""Regression tests for garage door state tracking."""

from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.components.cover import CoverState
import pytest

from custom_components.meross_lan.devices.garagedoor import GarageDoor
from custom_components.meross_lan.merossclient.exceptions import MerossProtocolError
from custom_components.meross_lan.merossclient.protocol import const as mc
import emulator

from tests import const as tc, helpers

TRACE = "U01234567890123456789012345678910-Kpippo-msg100.json.txt"


@pytest.mark.parametrize("opening", [False, True])
async def test_failed_request_during_transition(request, hass, opening):
    """A rejected follow-up command must not stop tracking the first movement."""
    device = emulator.build_emulator(
        tc.EMULATOR_TRACES_PATH + TRACE, key=tc.MOCK_KEY, uuid=tc.MOCK_DEVICE_UUID
    )
    device.descriptor.digest[mc.KEY_GARAGEDOOR][0][mc.KEY_OPEN] = int(not opening)
    async with helpers.DeviceContext(request, hass, device, auto_poll=True) as ctx:
        door = next(
            e for e in ctx.device.entities.values() if isinstance(e, GarageDoor)
        )
        # The controller accepts the first request but the contact never moves.
        ack = SimpleNamespace(
            payload={mc.KEY_STATE: {mc.KEY_OPEN: int(not opening), mc.KEY_EXECUTE: 1}}
        )
        with patch.object(GarageDoor, "async_request_payload", return_value=ack):
            await door.async_request_position(int(opening))
        moving = CoverState.OPENING if opening else CoverState.CLOSING
        assert hass.states.get(door.entity_id).state == moving

        with (
            patch.object(
                GarageDoor, "async_request_payload", side_effect=MerossProtocolError({})
            ),
            pytest.raises(MerossProtocolError),
        ):
            await door.async_request_position(int(not opening))

        await ctx.time_mock.async_warp(65, tick=1)
        expected = CoverState.CLOSED if opening else CoverState.OPEN
        assert hass.states.get(door.entity_id).state == expected
        assert door.binary_sensor_timeout.is_on
