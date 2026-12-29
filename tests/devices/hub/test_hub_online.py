"""
Test the entities of an hub subdevice follow the subdevice online state
"""

from typing import TYPE_CHECKING

from custom_components.meross_lan.button import Button
from custom_components.meross_lan.merossclient.protocol import const as mc
from custom_components.meross_lan.merossclient.protocol.namespaces import hub as mn_h

from tests import helpers

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant

    from emulator import Emulator


def _set_online(emulator: "Emulator", subdevice_id: str, status: int):
    ns = mn_h.Appliance_Hub_Mts100_All
    for p_subdevice in (
        *emulator.descriptor.digest[mc.KEY_HUB][mc.KEY_SUBDEVICE],
        *(p[mc.KEY_ONLINE] for p in emulator.namespaces[ns][ns.key]),
    ):
        if p_subdevice[mc.KEY_ID] == subdevice_id:
            p_subdevice[mc.KEY_STATUS] = status


async def test_subdevice_online(request, hass: "HomeAssistant"):
    async with helpers.DeviceContext(request, hass, mc.TYPE_MSH300) as context:
        emulator = context.emulator
        hub = await context.async_coldstart()
        valve, other = (
            subdevice
            for subdevice in hub.subdevices.values()
            if subdevice.descriptor.type == mc.TYPE_MTS100
        )

        def _available(subdevice):
            (available,) = {
                entity.available
                for entity in subdevice.entities_iterable
                if not entity._attr_available
            }
            return available

        # not linked to any device (as the firmware update entities, now disabled)
        update = Button(valve.id, hub, device_info=None, name="update", press=print)
        assert _available(valve) and _available(other)
        _set_online(emulator, valve.id, mc.STATUS_OFFLINE)
        await context.async_poll_timeout(120)
        assert not _available(valve) and _available(other)
        # the hub reconnects: the offline valve stays unavailable
        hub.http.on_disconnect()
        assert not hub.is_connected
        assert not (_available(valve) or _available(other))
        await context.async_poll_timeout(120)
        assert hub.is_connected
        assert not _available(valve) and _available(other)
        assert update.available
        _set_online(emulator, valve.id, mc.STATUS_ONLINE)
        await context.async_poll_timeout(120)
        assert _available(valve)
