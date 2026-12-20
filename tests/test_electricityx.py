"""Test ElectricityX (em06) sensors."""

from typing import TYPE_CHECKING

from custom_components.meross_lan.devices.mss import ElectricityXSensor
import emulator as emulator_module

from tests import const as tc, helpers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

EM06_TRACE = "U01234567890123456789012345678921-Kpippo-em06.json.txt"


async def test_mconsume_ignores_zero_after_power_loss(request, hass: "HomeAssistant"):
    """#777: after a power loss the em06 reports mConsume = 0 for a while
    before the real total comes back. The 0 must not reach the
    total_increasing sensor or HA statistics count the whole total twice."""
    emulator = emulator_module.build_emulator(
        tc.EMULATOR_TRACES_PATH + EM06_TRACE,
        key=tc.MOCK_KEY,
        uuid=tc.MOCK_DEVICE_UUID,
    )
    async with helpers.DeviceContext(
        request, hass, emulator, auto_poll=True
    ) as device_context:
        mconsume = next(
            entity
            for entity in device_context.device.entities.values()
            if isinstance(entity, ElectricityXSensor.MConsumeSensor)
        )
        mconsume.update_device_value(101509)
        assert mconsume.native_value == 101509
        mconsume.update_device_value(0)
        assert mconsume.native_value == 101509
        mconsume.update_device_value(101517)
        assert mconsume.native_value == 101517


async def test_mconsume_ignores_zero_after_unavailable(
    request, hass: "HomeAssistant"
):
    """#777: the device usually goes offline during the power loss, so the
    sequence is unavailable -> 0 -> real total. set_unavailable clears
    native_value, so the guard must not rely on it."""
    emulator = emulator_module.build_emulator(
        tc.EMULATOR_TRACES_PATH + EM06_TRACE,
        key=tc.MOCK_KEY,
        uuid=tc.MOCK_DEVICE_UUID,
    )
    async with helpers.DeviceContext(
        request, hass, emulator, auto_poll=True
    ) as device_context:
        mconsume = next(
            entity
            for entity in device_context.device.entities.values()
            if isinstance(entity, ElectricityXSensor.MConsumeSensor)
        )
        mconsume.update_device_value(101509)
        assert mconsume.native_value == 101509
        mconsume.set_unavailable()
        mconsume.update_device_value(0)
        assert mconsume.native_value is None
        mconsume.update_device_value(101517)
        assert mconsume.native_value == 101517
